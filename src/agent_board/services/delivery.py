"""Cursors, subscriptions, and transactional outbox queuing."""

from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import timedelta
from typing import Any
from urllib.parse import urlparse

from agent_board.errors import NotFoundError, PermissionDeniedError, ValidationError
from agent_board.hogman_wake import is_hogman_url, parse_hogman_url
from agent_board.ids import dt_to_iso, iso_to_dt, new_ulid, utc_now, utc_now_iso
from agent_board.services.auth import record_audit, require_board_role
from agent_board.services.context import AppServices, AuthContext
from agent_board.services.idempotency import execute_idempotent
from agent_board.store import boards as boards_store
from agent_board.store import delivery as delivery_store
from agent_board.store import principals as principals_store

MAX_DND_MINUTES = 240
DEFAULT_DND_MINUTES = 30
MAX_SUB_INTERVAL_S = 86_400
_VALID_FILTER_KEYS = frozenset({"exclude_self", "mentions_only", "types"})
_VALID_FILTER_MSG_TYPES = frozenset(
    {"note", "task", "question", "decision", "issue", "status", "retest_report", "summary", "system"}
)


def _validate_filter_cfg(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {"exclude_self": True, "mentions_only": False}
    if not isinstance(raw, dict):
        raise ValidationError("Subscription filter must be a JSON object")
    unknown = set(raw.keys()) - _VALID_FILTER_KEYS
    if unknown:
        raise ValidationError(f"Unknown subscription filter key(s): {', '.join(sorted(unknown))}")
    cleaned: dict[str, Any] = {}
    if "exclude_self" in raw and raw["exclude_self"] is not None:
        if not isinstance(raw["exclude_self"], bool):
            raise ValidationError("filter.exclude_self must be a boolean")
        cleaned["exclude_self"] = raw["exclude_self"]
    if "mentions_only" in raw and raw["mentions_only"] is not None:
        if not isinstance(raw["mentions_only"], bool):
            raise ValidationError("filter.mentions_only must be a boolean")
        cleaned["mentions_only"] = raw["mentions_only"]
    if "types" in raw and raw["types"] is not None:
        if not isinstance(raw["types"], list) or not all(isinstance(t, str) for t in raw["types"]):
            raise ValidationError("filter.types must be a list of message type strings")
        bad = [t for t in raw["types"] if t not in _VALID_FILTER_MSG_TYPES]
        if bad:
            raise ValidationError(f"Invalid message type(s) in filter.types: {', '.join(bad)}")
        cleaned["types"] = list(dict.fromkeys(raw["types"]))
    cleaned.setdefault("exclude_self", True)
    cleaned.setdefault("mentions_only", False)
    return cleaned


def _validate_boards_for_caller(conn: sqlite3.Connection, ctx: AuthContext, boards: list[str]) -> None:
    if ctx.has_server_owner_privilege:
        return
    for slug in boards:
        if slug == "*":
            if "*" not in ctx.board_scope:
                raise PermissionDeniedError("Token scope does not allow wildcard board subscriptions")
        else:
            require_board_role(conn, ctx, slug, "readonly", allow_archived=True)


def get_cursor_status(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
) -> dict[str, Any]:
    """Return the caller's read cursor, board latest_seq, and unread count for a board."""
    rconn = services.db.read_conn()
    board, _ = require_board_role(rconn, ctx, board_slug, "readonly", allow_archived=True)
    latest_seq = int(board["next_seq"]) - 1
    row = delivery_store.get_cursor_row(rconn, ctx.principal_id, board["id"])
    read_seq = int(row["read_seq"]) if row else 0
    updated_at = row["updated_at"] if row else None
    unread = delivery_store.count_unread_for_principal(rconn, board["id"], ctx.principal_id, read_seq)
    return {
        "board": board["slug"],
        "read_seq": read_seq,
        "latest_seq": latest_seq,
        "unread_count": unread,
        "updated_at": updated_at,
    }


def ack_cursor(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    read_seq: int | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if read_seq is not None and read_seq < 0:
        raise ValidationError("read_seq must be >= 0")

    with services.db.write_tx() as conn:
        board, _ = require_board_role(conn, ctx, board_slug, "readonly", allow_archived=True)
        latest_seq = int(board["next_seq"]) - 1
        target_seq = latest_seq if read_seq is None else read_seq
        if target_seq > latest_seq:
            raise ValidationError(
                f"Cannot ack read_seq={target_seq} past latest board seq={latest_seq}",
                code="invalid_read_seq",
            )

        def _do() -> dict[str, Any]:
            now_iso = utc_now_iso()
            effective_seq = delivery_store.upsert_cursor(
                conn,
                principal_id=ctx.principal_id,
                board_id=board["id"],
                read_seq=target_seq,
                updated_at=now_iso,
            )
            delivery_store.heal_principal_delivery_on_activity(
                conn,
                principal_id=ctx.principal_id,
                now_iso=now_iso,
                board_id=board["id"],
                acked_seq=effective_seq,
            )
            unread = delivery_store.count_unread_for_principal(conn, board["id"], ctx.principal_id, effective_seq)
            record_audit(
                conn,
                ctx=ctx,
                action="cursor.ack",
                ok=True,
                board_id=board["id"],
                target=str(effective_seq),
            )
            return {
                "board": board["slug"],
                "read_seq": effective_seq,
                "latest_seq": latest_seq,
                "unread_count": unread,
                "updated_at": now_iso,
            }

        res, _, _ = execute_idempotent(
            conn,
            ctx=ctx,
            key=idempotency_key,
            operation=f"ack:{board['slug']}",
            request_payload={"read_seq": target_seq},
            status_code=200,
            fn=_do,
        )
        return res


def subscription_matches_message(
    sub_row: sqlite3.Row,
    *,
    board_slug: str,
    author_id: str,
    msg_type: str,
    mentioned_principal_ids: set[str],
    is_broadcast: bool = False,
    is_directed: bool = False,
) -> bool:
    sub_boards: list[str] = json.loads(sub_row["boards"])
    if "*" not in sub_boards and board_slug not in sub_boards:
        return False

    flt_raw = json.loads(sub_row["filter"]) if sub_row["filter"] else {}
    flt: dict[str, Any] = flt_raw if isinstance(flt_raw, dict) else {}
    exclude_self = bool(flt.get("exclude_self", True))
    if exclude_self and sub_row["principal_id"] == author_id:
        return False

    if is_broadcast:
        return True

    is_mentioned = sub_row["principal_id"] in mentioned_principal_ids
    if mentioned_principal_ids or is_directed:
        return is_mentioned

    mentions_only = bool(flt.get("mentions_only", False))
    if mentions_only:
        return False

    allowed_types = flt.get("types")
    if isinstance(allowed_types, list) and len(allowed_types) > 0:
        if msg_type not in allowed_types:
            return False

    return True


def format_dnd_status(principal_row: sqlite3.Row, *, now_iso: str | None = None) -> dict[str, Any]:
    """Return active DND state for a principal row (auto-expiring once past dnd_until)."""
    keys = set(principal_row.keys())
    until = principal_row["dnd_until"] if "dnd_until" in keys else None
    reason = principal_row["dnd_reason"] if "dnd_reason" in keys else None
    ref_iso = now_iso or utc_now_iso()
    active = bool(until and str(until) > ref_iso)
    return {
        "active": active,
        "until": str(until) if active else None,
        "reason": str(reason) if active and reason else None,
    }


def set_dnd(
    services: AppServices,
    ctx: AuthContext,
    *,
    enabled: bool = True,
    duration_minutes: int | None = None,
    reason: str | None = None,
    principal_handle: str | None = None,
) -> dict[str, Any]:
    """Enable finite Do-Not-Disturb wake deferral or clear it and expedite pending wakes."""
    target_handle = principal_handle.strip().lstrip("@").lower() if principal_handle else ctx.handle
    if target_handle != ctx.handle:
        if not ctx.has_server_owner_privilege:
            raise PermissionDeniedError("Only the server owner can manage another principal's DND")
    elif not ctx.has_server_owner_privilege and ctx.max_role == "readonly":
        raise PermissionDeniedError("Readonly tokens cannot modify DND status")

    if enabled:
        mins = DEFAULT_DND_MINUTES if duration_minutes is None else int(duration_minutes)
        if mins < 1 or mins > MAX_DND_MINUTES:
            raise ValidationError(f"duration_minutes must be between 1 and {MAX_DND_MINUTES}")
        raw_reason = (reason or "").strip()
        clean_reason: str | None = None
        if raw_reason:
            scrubbed, _ = services.redactor.scrub_text(raw_reason)
            clean_reason = " ".join(scrubbed.split())[:140] or None
    else:
        mins = 0
        clean_reason = None

    with services.db.write_tx() as conn:
        target = principals_store.get_principal_by_handle(conn, target_handle)
        if target is None or target["kind"] == "system":
            raise NotFoundError(f"Principal '{target_handle}' not found")
        now_dt = utc_now()
        now_iso = dt_to_iso(now_dt)
        expedited = 0
        if enabled:
            dnd_until: str | None = dt_to_iso(now_dt + timedelta(minutes=mins))
            principals_store.update_principal_dnd(
                conn, target["id"], dnd_until=dnd_until, dnd_reason=clean_reason
            )
        else:
            dnd_until = None
            principals_store.update_principal_dnd(conn, target["id"], dnd_until=None, dnd_reason=None)
            expedited = delivery_store.expedite_pending_outbox_for_principal(
                conn, principal_id=target["id"], now_iso=now_iso
            )
            target_id = str(target["id"])
            target_handle_canon = str(target["handle"])
            if services.event_bus.is_online(target_id):
                member_boards = boards_store.list_boards_for_principal(
                    conn,
                    target_id,
                    include_archived=False,
                    is_server_owner=bool(target["is_server_owner"]),
                )
                catchup_sse_events: list[dict[str, Any]] = []
                for b_row in member_boards:
                    slug = str(b_row["slug"])
                    if int(b_row["unread_count"]) <= 0:
                        continue
                    if not services.event_bus.is_online(target_id, board=slug):
                        continue
                    details = delivery_store.get_nudge_unread_details(
                        conn,
                        board_id=str(b_row["id"]),
                        principal_id=target_id,
                        read_seq=int(b_row["read_seq"]),
                    )
                    trigger_seqs = [int(s) for s in details["trigger_seqs"]]
                    if not trigger_seqs:
                        continue
                    is_urgent_catchup = bool(details["urgent"])
                    catchup_sse_events.append(
                        {
                            "principal_id": target_id,
                            "event_type": "board.activity",
                            "board": slug,
                            "payload": {
                                "event": "board.activity",
                                "board": slug,
                                "principal": target_handle_canon,
                                "latest_seq": max(trigger_seqs),
                                "unread_for_you": max(1, int(details["unread_count"])),
                                "types": list(details["types"]),
                                "mentioned": bool(details["mentioned"]),
                                "urgent": is_urgent_catchup,
                                "trigger_seqs": trigger_seqs,
                                "reason": "dnd_cleared",
                                "priority": "urgent" if is_urgent_catchup else "normal",
                                "sent_at": now_iso,
                                "created_at": now_iso,
                            },
                        }
                    )
                if catchup_sse_events:

                    def _publish_dnd_catchup(
                        _events: list[dict[str, Any]] = catchup_sse_events,
                    ) -> None:
                        for ev in _events:
                            pid_ev = str(ev["principal_id"])
                            b_ev = str(ev["board"])
                            if services.event_bus.is_online(pid_ev, board=b_ev):
                                services.event_bus.publish(
                                    pid_ev,
                                    str(ev["event_type"]),
                                    dict(ev["payload"]),
                                    board=b_ev,
                                )

                    services.db.after_commit(_publish_dnd_catchup)
        record_audit(
            conn,
            ctx=ctx,
            action="principal.dnd",
            ok=True,
            target=target["handle"],
            detail={"enabled": enabled, "dnd_until": dnd_until, "reason": clean_reason, "expedited": expedited},
        )
        return {
            "handle": target["handle"],
            "dnd_active": enabled,
            "dnd_until": dnd_until,
            "dnd_reason": clean_reason,
            "expedited_outbox": expedited,
        }


def _sub_is_hogman(sub_row: sqlite3.Row) -> bool:
    keys = set(sub_row.keys())
    if "transport" in keys:
        return str(sub_row["transport"]) == "hogman"
    if "url" in keys:
        return is_hogman_url(str(sub_row["url"]))
    return False


def compute_member_wake_mode(
    conn: sqlite3.Connection,
    services: AppServices,
    principal_row: sqlite3.Row,
    board_slug: str,
    *,
    subscriptions: list[sqlite3.Row] | None = None,
) -> str:
    """Compute effective wake mode for a principal on a board."""
    keys = set(principal_row.keys())
    pid = str(principal_row["principal_id"] if "principal_id" in keys else principal_row["id"])
    kind = str(principal_row["kind"])

    sse_online = services.event_bus.is_online(pid, board=board_slug)

    if subscriptions is None:
        all_subs = delivery_store.list_subscriptions_for_principal(conn, pid)
        covering = [
            s
            for s in all_subs
            if "*" in json.loads(s["boards"]) or board_slug in json.loads(s["boards"])
        ]
    else:
        covering = subscriptions

    active_hogman = any(bool(s["active"]) and _sub_is_hogman(s) for s in covering)
    active_webhook = any(bool(s["active"]) and not _sub_is_hogman(s) for s in covering)

    if active_hogman and sse_online:
        return "hogman-pobox+sse"
    if active_hogman:
        return "hogman-pobox"
    if sse_online:
        return "sse-online"
    if active_webhook:
        return "webhook"
    if covering:
        if any(_sub_is_hogman(s) for s in covering):
            return "hogman-disabled"
        return "webhook-disabled"
    if kind == "human":
        return "human-queue"
    return "poll-only"


def empty_delivery_receipt() -> dict[str, Any]:
    """Return an empty structured delivery wake receipt."""
    return {
        "woke": [],
        "queued_hogman": [],
        "queued_webhook": [],
        "held_dnd": [],
        "unwakeable": [],
        "warnings": [],
    }


def publish_sse_events(services: AppServices, events: list[dict[str, Any]]) -> int:
    """Publish post-commit metadata events on EventBus. Must be called outside write_tx()."""
    delivered = 0
    for ev in events:
        delivered += services.event_bus.publish(
            str(ev["principal_id"]),
            str(ev["event_type"]),
            dict(ev["payload"]),
            board=str(ev.get("board", "")),
        )
    return delivered


def enqueue_outbox_for_message(
    conn: sqlite3.Connection,
    *,
    board_id: str,
    board_slug: str,
    seq: int,
    author_id: str,
    msg_type: str,
    priority: str = "normal",
    mentioned_principal_ids: set[str],
    is_broadcast: bool = False,
    is_directed: bool = False,
    now_iso: str,
    services: AppServices | None = None,
    message_id: str | None = None,
    thread_id: str | None = None,
    thread_title: str | None = None,
    author_handle: str | None = None,
    explicit_to_ids: set[str] | None = None,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """Enqueue outbox nudges inside write_tx and return (enqueued_count, delivery_receipt, sse_events)."""
    if is_directed and not mentioned_principal_ids and not is_broadcast:
        return 0, empty_delivery_receipt(), []

    now_dt = iso_to_dt(now_iso)
    is_urgent = priority == "urgent"

    principal_rows = conn.execute(
        """
        SELECT DISTINCT p.id, p.handle, p.kind, p.dnd_until, p.dnd_reason
        FROM principals p
        WHERE p.disabled_at IS NULL
          AND p.kind != 'system'
          AND (
              p.is_server_owner = 1
              OR EXISTS (
                  SELECT 1 FROM memberships m
                  WHERE m.board_id = ? AND m.principal_id = p.id
              )
          )
        ORDER BY p.handle
        """,
        (board_id,),
    ).fetchall()
    principals_by_id: dict[str, sqlite3.Row] = {str(r["id"]): r for r in principal_rows}

    if explicit_to_ids is not None:
        explicit_targets = {pid for pid in explicit_to_ids if pid != author_id and pid in principals_by_id}
    elif not is_broadcast:
        explicit_targets = {pid for pid in mentioned_principal_ids if pid != author_id and pid in principals_by_id}
    else:
        explicit_targets = set()

    woke_by_pid: dict[str, dict[str, Any]] = {}
    hogman_by_pid: dict[str, dict[str, Any]] = {}
    webhook_by_pid: dict[str, dict[str, Any]] = {}
    held_dnd_by_pid: dict[str, dict[str, Any]] = {}
    unwakeable_by_pid: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    sse_events: list[dict[str, Any]] = []
    enqueued_count = 0

    if services is not None:
        if is_directed and not is_broadcast:
            sse_candidates = [pid for pid in principals_by_id if pid in mentioned_principal_ids and pid != author_id]
        else:
            sse_candidates = [pid for pid in principals_by_id if pid != author_id]

        cursors_by_pid: dict[str, int] = {}
        if sse_candidates:
            cursor_rows = conn.execute(
                "SELECT principal_id, read_seq FROM cursors WHERE board_id = ?",
                (board_id,),
            ).fetchall()
            cursors_by_pid = {str(r["principal_id"]): int(r["read_seq"]) for r in cursor_rows}

        for pid in sse_candidates:
            p = principals_by_id[pid]
            handle = str(p["handle"])
            is_mentioned = pid in mentioned_principal_ids
            cursor_seq = cursors_by_pid.get(pid, 0)
            unread_for_you = max(1, seq - cursor_seq)
            if is_urgent:
                reason = "urgent"
            elif is_mentioned or is_broadcast:
                reason = "to"
            elif msg_type in ("task", "question", "issue", "decision", "retest_report", "status"):
                reason = "actionable_type"
            else:
                reason = "activity"
            event_payload = {
                "event": "board.activity",
                "board": board_slug,
                "principal": handle,
                "latest_seq": seq,
                "unread_for_you": unread_for_you,
                "types": [msg_type],
                "mentioned": bool(is_mentioned or is_broadcast),
                "urgent": is_urgent,
                "trigger_seqs": [seq],
                "reason": reason,
                "priority": priority,
                "sent_at": now_iso,
                "created_at": now_iso,
            }
            sse_events.append(
                {
                    "principal_id": pid,
                    "event_type": "board.activity",
                    "board": board_slug,
                    "payload": event_payload,
                }
            )

            if services.event_bus.has_matching_subscriber(
                pid, "board.activity", event_payload, board=board_slug
            ):
                dnd_until_raw = p["dnd_until"]
                dnd_active = bool(dnd_until_raw and str(dnd_until_raw) > now_iso)
                if dnd_active and not is_urgent:
                    held_dnd_by_pid[pid] = {"handle": handle, "until": str(dnd_until_raw)}
                else:
                    woke_by_pid[pid] = {"handle": handle, "via": "sse"}

    subs = delivery_store.list_active_subscriptions_for_board(conn, board_id)
    for sub in subs:
        if not subscription_matches_message(
            sub,
            board_slug=board_slug,
            author_id=author_id,
            msg_type=msg_type,
            mentioned_principal_ids=mentioned_principal_ids,
            is_broadcast=is_broadcast,
            is_directed=is_directed,
        ):
            continue
        pid = str(sub["principal_id"])
        p = principals_by_id.get(pid)
        handle = str(p["handle"]) if p is not None else pid
        dnd_until_raw = sub["principal_dnd_until"] if "principal_dnd_until" in sub.keys() else None
        dnd_active = bool(dnd_until_raw and str(dnd_until_raw) > now_iso)
        held_by_dnd = False

        if is_urgent:
            next_attempt = now_dt
        else:
            debounce_dt = now_dt + timedelta(seconds=int(sub["debounce_s"]))
            next_attempt = debounce_dt
            if sub["last_sent_at"]:
                interval_dt = iso_to_dt(sub["last_sent_at"]) + timedelta(seconds=int(sub["min_interval_s"]))
                next_attempt = max(next_attempt, interval_dt)
            if int(sub["failure_count"]) > 0 and sub["updated_at"]:
                reprobe_floor_s = max(int(sub["min_interval_s"]), 300)
                reprobe_dt = iso_to_dt(sub["updated_at"]) + timedelta(seconds=reprobe_floor_s)
                next_attempt = max(next_attempt, reprobe_dt)
            if dnd_active:
                dnd_dt = iso_to_dt(str(dnd_until_raw))
                if dnd_dt > next_attempt:
                    next_attempt = dnd_dt
                held_by_dnd = True

        delivery_store.enqueue_outbox_pending(
            conn,
            outbox_id=new_ulid(),
            subscription_id=sub["id"],
            board_id=board_id,
            latest_seq=seq,
            next_attempt_at=dt_to_iso(next_attempt),
            created_at=now_iso,
            urgent=is_urgent,
        )
        enqueued_count += 1

        if held_by_dnd:
            held_dnd_by_pid.setdefault(pid, {"handle": handle, "until": str(dnd_until_raw)})
        elif is_hogman_url(str(sub["url"])):
            eff_debounce = 0 if is_urgent else int(sub["debounce_s"])
            prev = hogman_by_pid.get(pid)
            if prev is None or eff_debounce < int(prev["debounce_s"]):
                hogman_by_pid[pid] = {"handle": handle, "debounce_s": eff_debounce}
        elif pid not in woke_by_pid:
            eff_debounce = 0 if is_urgent else int(sub["debounce_s"])
            prev = webhook_by_pid.get(pid)
            if prev is None or eff_debounce < int(prev["debounce_s"]):
                webhook_by_pid[pid] = {"handle": handle, "debounce_s": eff_debounce}

    unresolved_explicit = [
        pid
        for pid in explicit_targets
        if pid not in woke_by_pid
        and pid not in hogman_by_pid
        and pid not in webhook_by_pid
        and pid not in held_dnd_by_pid
    ]
    if unresolved_explicit:
        placeholders = ",".join("?" for _ in unresolved_explicit)
        sub_rows = conn.execute(
            f"""
            SELECT principal_id, url, boards, active, disabled_reason
            FROM subscriptions
            WHERE principal_id IN ({placeholders})
            """,
            unresolved_explicit,
        ).fetchall()
        disabled_subs_by_pid: dict[str, list[sqlite3.Row]] = {}
        for sr in sub_rows:
            s_boards = json.loads(sr["boards"])
            if ("*" in s_boards or board_slug in s_boards) and not bool(sr["active"]):
                disabled_subs_by_pid.setdefault(str(sr["principal_id"]), []).append(sr)

        for pid in sorted(unresolved_explicit, key=lambda x: str(principals_by_id[x]["handle"])):
            p = principals_by_id[pid]
            handle = str(p["handle"])
            kind = str(p["kind"])
            disabled_subs = disabled_subs_by_pid.get(pid, [])
            if disabled_subs:
                reason_detail = str(disabled_subs[0]["disabled_reason"] or "disabled")
                is_hogman_disabled = any(is_hogman_url(str(s["url"])) for s in disabled_subs)
                if is_hogman_disabled:
                    hint = (
                        f"Hogman PO Box wake for @{handle} is disabled ({reason_detail}); "
                        "re-enable the subscription or check Hogman daemon health."
                    )
                    unwakeable_by_pid[pid] = {
                        "handle": handle,
                        "kind": kind,
                        "reason": "hogman_disabled",
                        "hint": hint,
                    }
                    warnings.append(f"@{handle} will not wake: Hogman PO Box wake disabled ({reason_detail}).")
                else:
                    hint = (
                        f"Webhook for @{handle} is disabled ({reason_detail}); "
                        "re-enable the subscription or have them connect via SSE."
                    )
                    unwakeable_by_pid[pid] = {
                        "handle": handle,
                        "kind": kind,
                        "reason": "webhook_disabled",
                        "hint": hint,
                    }
                    warnings.append(f"@{handle} will not wake: webhook disabled ({reason_detail}).")
            elif kind == "human":
                hint = "Use request_approval (A-n) for human decisions."
                unwakeable_by_pid[pid] = {
                    "handle": handle,
                    "kind": "human",
                    "reason": "human_no_wake",
                    "hint": hint,
                }
                warnings.append(f"@{handle} is a human with no live wake channel. {hint}")
            else:
                hint = (
                    f"@{handle} has no active Hogman PO Box wake, SSE stream, or webhook; "
                    "they will see this on their next inbox poll."
                )
                unwakeable_by_pid[pid] = {
                    "handle": handle,
                    "kind": kind,
                    "reason": "poll_only",
                    "hint": hint,
                }
                warnings.append(f"@{handle} is poll-only (no active wake subscription or SSE stream).")

    receipt = {
        "woke": sorted(woke_by_pid.values(), key=lambda x: x["handle"]),
        "queued_hogman": sorted(hogman_by_pid.values(), key=lambda x: x["handle"]),
        "queued_webhook": sorted(webhook_by_pid.values(), key=lambda x: x["handle"]),
        "held_dnd": sorted(held_dnd_by_pid.values(), key=lambda x: x["handle"]),
        "unwakeable": sorted(unwakeable_by_pid.values(), key=lambda x: x["handle"]),
        "warnings": warnings,
    }
    return enqueued_count, receipt, sse_events


def normalize_auth_header(raw: str | None) -> str | None:
    """Strip surrounding whitespace and any accidental leading 'Authorization:' header name."""
    if raw is None:
        return None
    val = raw.strip()
    if val.lower().startswith("authorization:"):
        val = val.split(":", 1)[1].strip()
    return val or None


def _validate_hogman_pen_allowed(services: AppServices, pen: str) -> None:
    allowed = services.settings.hogman_wake_allowed_pens
    if not allowed:
        raise ValidationError(
            "Hogman PO Box wakes are disabled on this server (hogman_wake_allowed_pens is empty)"
        )
    if pen not in allowed:
        raise ValidationError(f"Hogman pen '{pen}' is not allowlisted for PO Box wakes")


def _validate_subscription_url(url: str) -> str:
    raw = url.strip()
    if is_hogman_url(raw):
        try:
            pen, peer_id = parse_hogman_url(raw)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        return f"hogman://{pen}/{peer_id}"
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValidationError(
            "Subscription url must be a valid http(s) URL or hogman://<pen>/<64-hex-peer_id>"
        )
    return raw


def create_subscription(
    services: AppServices,
    ctx: AuthContext,
    *,
    url: str,
    boards: list[str] | None = None,
    filter_cfg: dict[str, Any] | None = None,
    auth_header: str | None = None,
    hmac_secret: str | None = None,
    min_interval_s: int = 60,
    debounce_s: int = 10,
    payload_format: str = "default",
    principal_handle: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    clean_url = _validate_subscription_url(url)
    hogman_target = is_hogman_url(clean_url)
    if hogman_target:
        if not ctx.has_server_owner_privilege:
            raise PermissionDeniedError("Only the server owner can manage Hogman PO Box subscriptions")
        pen, _ = parse_hogman_url(clean_url)
        _validate_hogman_pen_allowed(services, pen)
    if payload_format != "default":
        raise ValidationError("payload_format must be 'default'")
    if min_interval_s < 0 or min_interval_s > MAX_SUB_INTERVAL_S:
        raise ValidationError(f"min_interval_s must be between 0 and {MAX_SUB_INTERVAL_S}")
    if debounce_s < 0 or debounce_s > MAX_SUB_INTERVAL_S:
        raise ValidationError(f"debounce_s must be between 0 and {MAX_SUB_INTERVAL_S}")

    target_principal_id = ctx.principal_id
    if principal_handle and principal_handle != ctx.handle:
        if not ctx.has_server_owner_privilege:
            raise PermissionDeniedError("Only the server owner can manage other principals' subscriptions")
        from agent_board.store import principals as principals_store

        p = principals_store.get_principal_by_handle(services.db.read_conn(), principal_handle)
        if p is None or p["kind"] == "system":
            raise NotFoundError(f"Principal '{principal_handle}' not found")
        target_principal_id = p["id"]
    elif not ctx.has_server_owner_privilege:
        if ctx.max_role == "readonly":
            raise PermissionDeniedError("Readonly tokens cannot manage subscriptions")

    clean_boards = [b.strip() for b in (boards or ["*"]) if b.strip()] or ["*"]
    clean_filter = _validate_filter_cfg(filter_cfg)

    clean_auth_header = normalize_auth_header(auth_header)
    if hogman_target and clean_auth_header is not None:
        raise ValidationError("Hogman PO Box subscriptions do not accept auth_header")
    secret_plain = hmac_secret or f"whsec_{secrets.token_urlsafe(32)}"
    audit_url, _ = services.redactor.scrub_text(clean_url)

    with services.db.write_tx() as conn:
        _validate_boards_for_caller(conn, ctx, clean_boards)

        def _do() -> dict[str, Any]:
            now_iso = utc_now_iso()
            sub_id = new_ulid()
            auth_enc = services.crypto.encrypt(clean_auth_header) if clean_auth_header else None
            hmac_enc = services.crypto.encrypt(secret_plain)
            delivery_store.insert_subscription(
                conn,
                sub_id=sub_id,
                principal_id=target_principal_id,
                url=clean_url,
                auth_header_enc=auth_enc,
                hmac_secret_enc=hmac_enc,
                payload_format=payload_format,
                boards_json=json.dumps(clean_boards),
                filter_json=json.dumps(clean_filter),
                min_interval_s=min_interval_s,
                debounce_s=debounce_s,
                now_iso=now_iso,
            )
            record_audit(
                conn,
                ctx=ctx,
                action="subscription.create",
                ok=True,
                target=sub_id,
                detail={"url": audit_url, "boards": clean_boards},
            )
            row = delivery_store.get_subscription_by_id(conn, sub_id)
            out = subscription_to_dict(row)
            out["hmac_secret"] = None if hogman_target else secret_plain
            return out

        res, _, _ = execute_idempotent(
            conn,
            ctx=ctx,
            key=idempotency_key,
            operation="subscription.create",
            request_payload={
                "principal": target_principal_id,
                "url": clean_url,
                "boards": clean_boards,
                "filter": clean_filter,
                "min_interval_s": min_interval_s,
                "debounce_s": debounce_s,
            },
            status_code=201,
            fn=_do,
        )
        return res


def list_subscriptions(
    services: AppServices, ctx: AuthContext, *, all_principals: bool = False
) -> list[dict[str, Any]]:
    conn = services.db.read_conn()
    if all_principals and ctx.has_server_owner_privilege:
        rows = delivery_store.list_all_subscriptions(conn)
    else:
        rows = delivery_store.list_subscriptions_for_principal(conn, ctx.principal_id)
    return [subscription_to_dict(r) for r in rows]


def delete_subscription(services: AppServices, ctx: AuthContext, *, sub_id: str) -> dict[str, Any]:
    if not ctx.has_server_owner_privilege and ctx.max_role == "readonly":
        raise PermissionDeniedError("Readonly tokens cannot manage subscriptions")
    with services.db.write_tx() as conn:
        row = delivery_store.get_subscription_by_id(conn, sub_id)
        if row is None:
            raise NotFoundError(f"Subscription '{sub_id}' not found")
        if row["principal_id"] != ctx.principal_id and not ctx.has_server_owner_privilege:
            raise PermissionDeniedError("Cannot delete another principal's subscription")
        if is_hogman_url(str(row["url"])) and not ctx.has_server_owner_privilege:
            raise PermissionDeniedError("Only the server owner can manage Hogman PO Box subscriptions")
        delivery_store.delete_subscription(conn, sub_id)
        record_audit(conn, ctx=ctx, action="subscription.delete", ok=True, target=sub_id)
    return {"id": sub_id, "deleted": True}


def update_subscription(
    services: AppServices,
    ctx: AuthContext,
    *,
    sub_id: str,
    url: str | None = None,
    boards: list[str] | None = None,
    filter_cfg: dict[str, Any] | None = None,
    auth_header: str | None = None,
    clear_auth_header: bool = False,
    min_interval_s: int | None = None,
    debounce_s: int | None = None,
) -> dict[str, Any]:
    """Update mutable webhook subscription fields in place while preserving ID and delivery cursor."""
    if not ctx.has_server_owner_privilege and ctx.max_role == "readonly":
        raise PermissionDeniedError("Readonly tokens cannot manage subscriptions")
    if min_interval_s is not None and (min_interval_s < 0 or min_interval_s > MAX_SUB_INTERVAL_S):
        raise ValidationError(f"min_interval_s must be between 0 and {MAX_SUB_INTERVAL_S}")
    if debounce_s is not None and (debounce_s < 0 or debounce_s > MAX_SUB_INTERVAL_S):
        raise ValidationError(f"debounce_s must be between 0 and {MAX_SUB_INTERVAL_S}")
    clean_url_input = _validate_subscription_url(url) if url is not None else None

    with services.db.write_tx() as conn:
        row = delivery_store.get_subscription_by_id(conn, sub_id)
        if row is None:
            raise NotFoundError(f"Subscription '{sub_id}' not found")
        if row["principal_id"] != ctx.principal_id and not ctx.has_server_owner_privilege:
            raise PermissionDeniedError("Cannot update another principal's subscription")

        next_url = clean_url_input if clean_url_input is not None else str(row["url"])
        prev_is_hogman = is_hogman_url(str(row["url"]))
        next_is_hogman = is_hogman_url(next_url)
        if (prev_is_hogman or next_is_hogman) and not ctx.has_server_owner_privilege:
            raise PermissionDeniedError("Only the server owner can manage Hogman PO Box subscriptions")
        if next_is_hogman:
            pen, _ = parse_hogman_url(next_url)
            _validate_hogman_pen_allowed(services, pen)
        next_boards = (
            [b.strip() for b in boards if b.strip()] or ["*"]
            if boards is not None
            else [str(b) for b in json.loads(row["boards"])]
        )
        if boards is not None:
            _validate_boards_for_caller(conn, ctx, next_boards)
        merged_filter = dict(json.loads(row["filter"]))
        if filter_cfg is not None:
            if not isinstance(filter_cfg, dict):
                raise ValidationError("Subscription filter must be a JSON object")
            for k, v in filter_cfg.items():
                if v is None:
                    merged_filter.pop(k, None)
                else:
                    merged_filter[k] = v
        next_filter = _validate_filter_cfg(merged_filter)

        next_interval = int(min_interval_s) if min_interval_s is not None else int(row["min_interval_s"])
        next_debounce = int(debounce_s) if debounce_s is not None else int(row["debounce_s"])

        clean_auth_input = normalize_auth_header(auth_header) if auth_header is not None else None
        if next_is_hogman and clean_auth_input is not None:
            raise ValidationError("Hogman PO Box subscriptions do not accept auth_header")

        if next_is_hogman:
            update_auth = bool(row["auth_header_enc"]) or clear_auth_header or auth_header is not None
            auth_enc: str | None = None
        else:
            update_auth = clear_auth_header or auth_header is not None
            auth_enc = None
            if update_auth and not clear_auth_header and clean_auth_input:
                auth_enc = services.crypto.encrypt(clean_auth_input)

        now_iso = utc_now_iso()
        delivery_store.update_subscription(
            conn,
            sub_id=sub_id,
            url=next_url,
            auth_header_enc=auth_enc,
            update_auth_header=update_auth,
            boards_json=json.dumps(next_boards),
            filter_json=json.dumps(next_filter),
            min_interval_s=next_interval,
            debounce_s=next_debounce,
            now_iso=now_iso,
        )
        audit_url, _ = services.redactor.scrub_text(next_url)
        record_audit(
            conn,
            ctx=ctx,
            action="subscription.update",
            ok=True,
            target=sub_id,
            detail={"url": audit_url, "boards": next_boards},
        )
        updated = delivery_store.get_subscription_by_id(conn, sub_id)
        return subscription_to_dict(updated)


def reenable_subscription(services: AppServices, ctx: AuthContext, *, sub_id: str) -> dict[str, Any]:
    if not ctx.has_server_owner_privilege and ctx.max_role == "readonly":
        raise PermissionDeniedError("Readonly tokens cannot manage subscriptions")
    with services.db.write_tx() as conn:
        row = delivery_store.get_subscription_by_id(conn, sub_id)
        if row is None:
            raise NotFoundError(f"Subscription '{sub_id}' not found")
        if row["principal_id"] != ctx.principal_id and not ctx.has_server_owner_privilege:
            raise PermissionDeniedError("Cannot modify another principal's subscription")
        if is_hogman_url(str(row["url"])) and not ctx.has_server_owner_privilege:
            raise PermissionDeniedError("Only the server owner can manage Hogman PO Box subscriptions")
        delivery_store.heal_subscription_delivery(
            conn,
            sub_id=sub_id,
            now_iso=utc_now_iso(),
            force_enable=True,
        )
        record_audit(conn, ctx=ctx, action="subscription.enable", ok=True, target=sub_id)
        return subscription_to_dict(delivery_store.get_subscription_by_id(conn, sub_id))


def subscription_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    url = str(row["url"])
    return {
        "id": row["id"],
        "principal_id": row["principal_id"],
        "principal_handle": row["principal_handle"],
        "url": url,
        "transport": "hogman" if is_hogman_url(url) else "webhook",
        "has_auth_header": bool(row["auth_header_enc"]),
        "payload_format": row["payload_format"],
        "boards": json.loads(row["boards"]),
        "filter": json.loads(row["filter"]),
        "min_interval_s": int(row["min_interval_s"]),
        "debounce_s": int(row["debounce_s"]),
        "active": bool(row["active"]),
        "failure_count": int(row["failure_count"]),
        "disabled_reason": row["disabled_reason"],
        "last_sent_at": row["last_sent_at"],
        "created_at": row["created_at"],
    }
