"""Domain service for boards, memberships, and threads."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from agent_board.errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from agent_board.ids import is_valid_slug, new_ulid, utc_now_iso
from agent_board.services.auth import record_audit, require_board_role, require_server_owner
from agent_board.services.context import AppServices, AuthContext
from agent_board.services.delivery import compute_member_wake_mode, publish_sse_events
from agent_board.services.idempotency import execute_idempotent
from agent_board.store import boards as boards_store
from agent_board.store import delivery as delivery_store
from agent_board.store import principals as principals_store

_DEFAULT_SETTINGS = {"agents_may_record_decisions": True}
VALID_THREAD_STATES = frozenset({"open", "claimed", "blocked", "done"})
VALID_THREAD_LIST_STATES = frozenset({"open", "claimed", "blocked", "done", "closed", "all"})
MAX_BLOCKED_REASON_CHARS = 500
MAX_ROLE_OVERRIDE_CHARS = 160


def _parse_settings(raw_json: str) -> dict[str, Any]:
    parsed = json.loads(raw_json)
    merged = dict(_DEFAULT_SETTINGS)
    merged.update(parsed)
    return merged


def board_row_to_dict(row: sqlite3.Row, ctx: AuthContext) -> dict[str, Any]:
    keys = set(row.keys())
    m_role = row["membership_role"] if "membership_role" in keys else None
    if m_role is None and ctx.is_server_owner:
        m_role = "owner"
    eff_role = ctx.effective_role(m_role) if m_role else None
    return {
        "id": row["id"],
        "slug": row["slug"],
        "name": row["name"],
        "purpose": row["purpose"],
        "purpose_version": int(row["purpose_version"]) if "purpose_version" in keys else 1,
        "roster_version": int(row["roster_version"]) if "roster_version" in keys else 1,
        "settings": _parse_settings(row["settings_json"]),
        "next_seq": int(row["next_seq"]),
        "unread_count": int(row["unread_count"]) if "unread_count" in keys else 0,
        "open_issues_count": (int(row["open_issues_count"]) if "open_issues_count" in keys else 0),
        "active_decisions_count": (int(row["active_decisions_count"]) if "active_decisions_count" in keys else 0),
        "last_activity_at": (row["last_activity_at"] if "last_activity_at" in keys else None),
        "created_at": row["created_at"],
        "archived_at": row["archived_at"],
        "role": eff_role,
    }


def thread_row_to_dict(row: sqlite3.Row, board_slug: str) -> dict[str, Any]:
    keys = set(row.keys())
    state = (
        str(row["state"])
        if "state" in keys and row["state"]
        else ("done" if row["closed_at"] is not None else "open")
    )
    return {
        "id": row["id"],
        "board_id": row["board_id"],
        "board_slug": board_slug,
        "title": row["title"],
        "state": state,
        "owner_id": row["owner_id"] if "owner_id" in keys else None,
        "owner_handle": row["owner_handle"] if "owner_handle" in keys else None,
        "blocked_reason": row["blocked_reason"] if "blocked_reason" in keys else None,
        "created_by": row["created_by"],
        "created_by_handle": row["created_by_handle"],
        "created_at": row["created_at"],
        "updated_at": (row["updated_at"] if "updated_at" in keys and row["updated_at"] else row["created_at"]),
        "closed_at": row["closed_at"],
        "handoff_md": row["handoff_md"] if "handoff_md" in keys else None,
        "handoff_updated_by_handle": (
            row["handoff_updated_by_handle"] if "handoff_updated_by_handle" in keys else None
        ),
        "handoff_updated_at": row["handoff_updated_at"] if "handoff_updated_at" in keys else None,
        "message_count": int(row["message_count"]),
        "last_seq": int(row["last_seq"]),
        "last_activity_at": row["last_activity_at"],
    }


def create_board_in_tx(
    conn: sqlite3.Connection,
    *,
    ctx: AuthContext,
    slug: str,
    name: str,
    purpose: str,
    settings: dict[str, Any] | None = None,
    extra_members: list[tuple[str, str]] | None = None,
) -> sqlite3.Row:
    clean_slug = slug.strip().lower()
    if not is_valid_slug(clean_slug):
        raise ValidationError(f"Invalid board slug '{slug}'; use lowercase alphanumeric and hyphens")
    if not name.strip():
        raise ValidationError("Board name is required")
    if not purpose.strip():
        raise ValidationError("Board purpose is required")

    if boards_store.get_board_by_slug(conn, clean_slug) is not None:
        raise ConflictError(f"Board '{clean_slug}' already exists", code="duplicate_board")

    merged_settings = dict(_DEFAULT_SETTINGS)
    if settings:
        merged_settings.update(settings)

    now_iso = utc_now_iso()
    board_id = new_ulid()
    boards_store.insert_board(
        conn,
        board_id=board_id,
        slug=clean_slug,
        name=name.strip(),
        purpose=purpose.strip(),
        settings_json=json.dumps(merged_settings),
        created_at=now_iso,
    )

    # Grant owner membership to creator and any server owners
    if ctx.auth_kind != "system":
        boards_store.upsert_membership(
            conn,
            board_id=board_id,
            principal_id=ctx.principal_id,
            role="owner",
            created_at=now_iso,
        )
    for p in principals_store.list_principals(conn):
        if p["is_server_owner"] and p["disabled_at"] is None:
            boards_store.upsert_membership(
                conn,
                board_id=board_id,
                principal_id=p["id"],
                role="owner",
                created_at=now_iso,
            )

    if extra_members:
        for handle, role in extra_members:
            p = principals_store.get_principal_by_handle(conn, handle)
            if p is not None and p["kind"] != "system":
                boards_store.upsert_membership(
                    conn,
                    board_id=board_id,
                    principal_id=p["id"],
                    role=role,
                    created_at=now_iso,
                )

    creator_id = ctx.principal_id
    for default_title in ("general", "decisions"):
        boards_store.insert_thread(
            conn,
            thread_id=new_ulid(),
            board_id=board_id,
            title=default_title,
            created_by=creator_id,
            created_at=now_iso,
        )

    record_audit(
        conn,
        ctx=ctx,
        action="board.create",
        ok=True,
        board_id=board_id,
        target=clean_slug,
    )
    row = boards_store.get_board_stats_for_principal(conn, board_id, ctx.principal_id)
    assert row is not None
    return row


def create_board(
    services: AppServices,
    ctx: AuthContext,
    *,
    slug: str,
    name: str,
    purpose: str,
    settings: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    require_server_owner(ctx)
    with services.db.write_tx() as conn:

        def _do() -> dict[str, Any]:
            row = create_board_in_tx(
                conn,
                ctx=ctx,
                slug=slug,
                name=name,
                purpose=purpose,
                settings=settings,
            )
            return board_row_to_dict(row, ctx)

        res, _, _ = execute_idempotent(
            conn,
            ctx=ctx,
            key=idempotency_key,
            operation="board.create",
            request_payload={"slug": slug, "name": name, "purpose": purpose, "settings": settings},
            status_code=201,
            fn=_do,
        )
        return res


def list_boards(services: AppServices, ctx: AuthContext, *, include_archived: bool = False) -> list[dict[str, Any]]:
    rows = boards_store.list_boards_for_principal(
        services.db.read_conn(),
        ctx.principal_id,
        include_archived=include_archived,
        is_server_owner=ctx.is_server_owner,
    )
    visible: list[dict[str, Any]] = []
    for row in rows:
        if not ctx.allows_board(row["slug"]):
            continue
        if ctx.effective_role(row["membership_role"]) is None:
            continue
        visible.append(board_row_to_dict(row, ctx))
    return visible


def get_board(services: AppServices, ctx: AuthContext, *, board_slug: str) -> dict[str, Any]:
    conn = services.db.read_conn()
    board, _ = require_board_role(conn, ctx, board_slug, "readonly", allow_archived=True)
    row = boards_store.get_board_stats_for_principal(conn, board["id"], ctx.principal_id)
    assert row is not None
    return board_row_to_dict(row, ctx)


_URL_RE = re.compile(r"(?:https?|hogman)://\S+", re.IGNORECASE)


def _sanitize_disabled_reason(text: str) -> str:
    return _URL_RE.sub("[redacted-url]", text).strip()


def list_board_members(services: AppServices, ctx: AuthContext, *, board_slug: str) -> dict[str, Any]:
    """Return board memberships with read cursors, last_seen_at, and non-secret webhook/outbox health."""
    with services.db.read_snapshot() as rconn:
        board, _ = require_board_role(rconn, ctx, board_slug, "readonly", allow_archived=True)
        latest_seq = int(board["next_seq"]) - 1
        member_rows = boards_store.list_memberships_for_board(rconn, board["id"])
        cursor_rows = delivery_store.list_cursors_for_board(rconn, board["id"])
        sub_rows = delivery_store.list_subscriptions_for_board_members(rconn, board["id"])
        tok_rows = rconn.execute(
            """
            SELECT principal_id, MAX(last_used_at) AS last_used_at
            FROM tokens
            WHERE revoked_at IS NULL AND last_used_at IS NOT NULL
            GROUP BY principal_id
            """
        ).fetchall()
        outbox_rows = rconn.execute(
            """
            SELECT o.latest_seq, o.status, o.sent_at, o.attempt, s.principal_id
            FROM outbox o
            JOIN subscriptions s ON s.id = o.subscription_id
            WHERE o.board_id = ?
            ORDER BY o.created_at DESC, o.rowid DESC
            """,
            (board["id"],),
        ).fetchall()

        latest_outbox_by_pid: dict[str, sqlite3.Row] = {}
        for ob in outbox_rows:
            pid = str(ob["principal_id"])
            if pid not in latest_outbox_by_pid:
                latest_outbox_by_pid[pid] = ob
        subs_by_pid: dict[str, list[sqlite3.Row]] = {}
        for s in sub_rows:
            sub_boards = json.loads(s["boards"])
            if "*" in sub_boards or board["slug"] in sub_boards:
                subs_by_pid.setdefault(str(s["principal_id"]), []).append(s)

        cursors_by_pid = {str(c["principal_id"]): c for c in cursor_rows}
        token_seen_by_pid = {str(t["principal_id"]): str(t["last_used_at"]) for t in tok_rows if t["last_used_at"]}

        members: list[dict[str, Any]] = []
        now_iso = utc_now_iso()
        for m in member_rows:
            m_keys = set(m.keys())
            pid = str(m["principal_id"])
            cursor = cursors_by_pid.get(pid)
            p_subs = subs_by_pid.get(pid, [])
            raw_tags = m["tags"] if "tags" in m_keys else None
            tags = json.loads(raw_tags) if isinstance(raw_tags, str) and raw_tags else []
            dnd_until = m["dnd_until"] if "dnd_until" in m_keys else None
            dnd_reason = m["dnd_reason"] if "dnd_reason" in m_keys else None
            dnd_active = bool(dnd_until and str(dnd_until) > now_iso)
            role_override = m["role_override"] if "role_override" in m_keys else None
            base_summary = str(m["role_summary"] or "") if "role_summary" in m_keys else ""
            effective_summary = (
                str(role_override).strip()
                if (role_override is not None and str(role_override).strip())
                else base_summary
            )
            wake_mode = compute_member_wake_mode(rconn, services, m, board["slug"], subscriptions=p_subs)
            sse_pres = (
                services.event_bus.get_presence(pid, board=board["slug"])
                if services.event_bus is not None
                else {"online": False, "last_seen_at": None}
            )
            cursor_updated_at = str(cursor["updated_at"]) if (cursor is not None and cursor["updated_at"]) else None
            seen_candidates = [
                ts for ts in (token_seen_by_pid.get(pid), sse_pres.get("last_seen_at"), cursor_updated_at) if ts
            ]
            last_seen_at = max(seen_candidates) if seen_candidates else None
            latest_ob = latest_outbox_by_pid.get(pid)
            members.append(
                {
                    "handle": m["handle"],
                    "display_name": m["display_name"],
                    "kind": m["kind"],
                    "role": m["role"],
                    "tags": tags,
                    "role_summary": effective_summary,
                    "role_override": role_override,
                    "wake_mode": wake_mode,
                    "sse_online": bool(sse_pres.get("online")),
                    "disabled": m["disabled_at"] is not None,
                    "dnd": {
                        "active": dnd_active,
                        "until": str(dnd_until) if dnd_active else None,
                        "reason": str(dnd_reason) if dnd_active and dnd_reason else None,
                    },
                    "read_seq": int(cursor["read_seq"]) if cursor else 0,
                    "cursor_updated_at": cursor_updated_at,
                    "last_seen_at": last_seen_at,
                    "last_outbox": (
                        {
                            "status": str(latest_ob["status"]),
                            "latest_seq": int(latest_ob["latest_seq"]),
                            "sent_at": str(latest_ob["sent_at"]) if latest_ob["sent_at"] else None,
                        }
                        if latest_ob is not None
                        else None
                    ),
                    "webhook": {
                        "subscription_count": len(p_subs),
                        "active_count": sum(1 for s in p_subs if bool(s["active"])),
                        "disabled_count": sum(1 for s in p_subs if not bool(s["active"])),
                        "failure_count": sum(int(s["failure_count"] or 0) for s in p_subs),
                        "disabled_reasons": sorted(
                            {
                                _sanitize_disabled_reason(str(s["disabled_reason"]))
                                for s in p_subs
                                if not bool(s["active"]) and s["disabled_reason"]
                            }
                        ),
                        "last_sent_at": max(
                            (str(s["last_sent_at"]) for s in p_subs if s["last_sent_at"]), default=None
                        ),
                    },
                }
            )
    return {
        "board": board["slug"],
        "latest_seq": latest_seq,
        "members": members,
    }


def set_member_role_override(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    handle: str,
    role_override: str | None,
) -> dict[str, Any]:
    """Set or clear a per-board role_override for a member and bump roster_version."""
    clean_handle = handle.strip().lstrip("@").lower()
    if not clean_handle or clean_handle == "system":
        raise ValidationError("Invalid member handle")

    clean_override: str | None = None
    if role_override is not None and role_override.strip():
        scrubbed, _ = services.redactor.scrub_text(role_override.strip())
        normalized = " ".join(scrubbed.split())
        if len(normalized) > MAX_ROLE_OVERRIDE_CHARS:
            raise ValidationError(f"role_override must be <= {MAX_ROLE_OVERRIDE_CHARS} characters")
        clean_override = normalized or None

    with services.db.write_tx() as conn:
        min_role = "agent" if clean_handle == ctx.handle else "owner"
        board, eff_role = require_board_role(conn, ctx, board_slug, min_role)
        if clean_handle != ctx.handle and eff_role != "owner" and not ctx.has_server_owner_privilege:
            raise PermissionDeniedError("Only board owners can set role_override for other members")
        principal = principals_store.get_principal_by_handle(conn, clean_handle)
        if principal is None or principal["kind"] == "system":
            raise NotFoundError(f"Principal '{clean_handle}' not found")
        membership = boards_store.get_membership(conn, board["id"], principal["id"])
        if membership is None:
            raise NotFoundError(f"Principal '{clean_handle}' is not a member of board '{board_slug}'")
        boards_store.update_membership_role_override(
            conn,
            board_id=board["id"],
            principal_id=principal["id"],
            role_override=clean_override,
        )
        boards_store.bump_roster_version(conn, board["id"])
        record_audit(
            conn,
            ctx=ctx,
            action="membership.role_override",
            ok=True,
            board_id=board["id"],
            target=principal["handle"],
            detail={"role_override": clean_override},
        )
        base_summary = str(principal["role_summary"] or "") if "role_summary" in principal.keys() else ""
        return {
            "board": board["slug"],
            "handle": principal["handle"],
            "role_override": clean_override,
            "role_summary": clean_override if clean_override is not None else base_summary,
        }


def update_board(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    name: str | None = None,
    purpose: str | None = None,
    settings: dict[str, Any] | None = None,
    archived: bool | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    with services.db.write_tx() as conn:
        board, _ = require_board_role(conn, ctx, board_slug, "owner", allow_archived=True)

        def _do() -> dict[str, Any]:
            new_name = name.strip() if name is not None else board["name"]
            new_purpose = purpose.strip() if purpose is not None else board["purpose"]
            if not new_name or not new_purpose:
                raise ValidationError("Board name and purpose cannot be empty")
            cur_settings = _parse_settings(board["settings_json"])
            if settings is not None:
                cur_settings.update(settings)
            new_archived = board["archived_at"]
            if archived is True and new_archived is None:
                new_archived = utc_now_iso()
            elif archived is False:
                new_archived = None

            boards_store.update_board(
                conn,
                board_id=board["id"],
                name=new_name,
                purpose=new_purpose,
                settings_json=json.dumps(cur_settings),
                archived_at=new_archived,
                bump_purpose_version=(new_purpose != board["purpose"]),
            )
            record_audit(
                conn,
                ctx=ctx,
                action="board.update",
                ok=True,
                board_id=board["id"],
                target=board["slug"],
            )
            row = boards_store.get_board_stats_for_principal(conn, board["id"], ctx.principal_id)
            assert row is not None
            return board_row_to_dict(row, ctx)

        res, _, _ = execute_idempotent(
            conn,
            ctx=ctx,
            key=idempotency_key,
            operation=f"board.update:{board['slug']}",
            request_payload={"name": name, "purpose": purpose, "settings": settings, "archived": archived},
            status_code=200,
            fn=_do,
        )
        return res


def list_threads(
    services: AppServices, ctx: AuthContext, *, board_slug: str, state: str = "open"
) -> list[dict[str, Any]]:
    clean_state = (state or "open").strip().lower()
    if clean_state not in VALID_THREAD_LIST_STATES:
        raise ValidationError("state must be one of: open, claimed, blocked, done, closed, all")
    conn = services.db.read_conn()
    board, _ = require_board_role(conn, ctx, board_slug, "readonly", allow_archived=True)
    rows = boards_store.list_threads(conn, board["id"], state=clean_state)
    return [thread_row_to_dict(r, board["slug"]) for r in rows]


def create_thread(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    title: str,
    first_message: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    raw_title = title.strip()
    if not raw_title:
        raise ValidationError("Thread title is required")
    clean_title, _ = services.redactor.scrub_text(raw_title)
    if len(clean_title) > 200:
        raise ValidationError("Thread title must be <= 200 characters")
    clean_first = (
        services.redactor.scrub_data(first_message)[0]
        if isinstance(first_message, dict)
        else first_message
    )

    with services.db.write_tx() as conn:
        board, _ = require_board_role(conn, ctx, board_slug, "agent")

        def _do() -> dict[str, Any]:
            now_iso = utc_now_iso()
            thread_id = new_ulid()
            boards_store.insert_thread(
                conn,
                thread_id=thread_id,
                board_id=board["id"],
                title=clean_title,
                created_by=ctx.principal_id,
                created_at=now_iso,
            )
            created_msg: dict[str, Any] | None = None
            if first_message is not None:
                from agent_board.services.messages import post_message_in_tx

                local_sse_events: list[dict[str, Any]] = []
                created_msg = post_message_in_tx(
                    conn,
                    services=services,
                    ctx=ctx,
                    board=board,
                    thread_id=thread_id,
                    msg_type=str(first_message.get("type", "note")),
                    priority=str(first_message.get("priority", "normal")),
                    body_md=str(first_message.get("body_md", "")),
                    to=first_message.get("to"),
                    cc=first_message.get("cc"),
                    data=first_message.get("data"),
                    reply_to_id=first_message.get("reply_to_id"),
                    attachment_ids=first_message.get("attachment_ids"),
                    pending_sse_events=local_sse_events,
                )
                if local_sse_events:
                    services.db.after_commit(
                        lambda _ev=local_sse_events: publish_sse_events(services, _ev)
                    )
            record_audit(
                conn,
                ctx=ctx,
                action="thread.create",
                ok=True,
                board_id=board["id"],
                target=thread_id,
                detail={"title": clean_title},
            )
            row = boards_store.get_thread_by_id(conn, thread_id)
            assert row is not None
            out = thread_row_to_dict(row, board["slug"])
            if created_msg is not None:
                out["first_message"] = created_msg
            return out

        res, _, _ = execute_idempotent(
            conn,
            ctx=ctx,
            key=idempotency_key,
            operation=f"thread.create:{board['slug']}",
            request_payload={"title": clean_title, "first_message": clean_first},
            status_code=201,
            fn=_do,
        )
    return res


def close_thread(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    thread_id: str,
    closed: bool = True,
) -> dict[str, Any]:
    with services.db.write_tx() as conn:
        board, eff_role = require_board_role(conn, ctx, board_slug, "agent")
        thread = boards_store.get_thread_by_id(conn, thread_id)
        if thread is None or thread["board_id"] != board["id"]:
            raise NotFoundError(f"Thread '{thread_id}' not found on board '{board_slug}'")
        if (
            closed
            and thread["state"] == "claimed"
            and thread["owner_id"] is not None
            and thread["owner_id"] != ctx.principal_id
            and eff_role != "owner"
        ):
            cur_owner = thread["owner_handle"] or thread["owner_id"]
            raise ConflictError(
                f"Thread '{thread['title']}' is already claimed by @{cur_owner}",
                code="thread_already_claimed",
            )
        now_iso = utc_now_iso()
        closed_at = now_iso if closed else None
        boards_store.set_thread_closed(conn, thread_id, closed_at, updated_at=now_iso)
        record_audit(
            conn,
            ctx=ctx,
            action="thread.close" if closed else "thread.reopen",
            ok=True,
            board_id=board["id"],
            target=thread_id,
        )
        updated = boards_store.get_thread_by_id(conn, thread_id)
        assert updated is not None
        return thread_row_to_dict(updated, board["slug"])


def update_thread_state(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    thread_id: str,
    state: str,
    owner_handle: str | None = None,
    blocked_reason: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Transition a thread's workflow state (open|claimed|blocked|done) with atomic claim guard."""
    clean_state = (state or "").strip().lower()
    if clean_state not in VALID_THREAD_STATES:
        raise ValidationError("state must be one of: open, claimed, blocked, done")

    clean_reason: str | None = None
    if clean_state == "blocked" and blocked_reason is not None and blocked_reason.strip():
        scrubbed, _ = services.redactor.scrub_text(blocked_reason.strip())
        normalized = " ".join(scrubbed.split())
        if len(normalized) > MAX_BLOCKED_REASON_CHARS:
            raise ValidationError(f"blocked_reason must be <= {MAX_BLOCKED_REASON_CHARS} characters")
        clean_reason = normalized or None

    with services.db.write_tx() as conn:
        board, eff_role = require_board_role(conn, ctx, board_slug, "agent")
        clean_tid = thread_id.strip()
        thread = boards_store.get_thread_by_id(conn, clean_tid)
        if thread is None or thread["board_id"] != board["id"]:
            thread = boards_store.get_open_thread_by_title(conn, board["id"], clean_tid)
            if thread is None:
                thread = boards_store.get_thread_by_title(conn, board["id"], clean_tid)
        if thread is None or thread["board_id"] != board["id"]:
            raise NotFoundError(f"Thread '{thread_id}' not found on board '{board_slug}'")

        new_owner_id: str | None
        if owner_handle is not None:
            clean_owner = owner_handle.strip().lstrip("@").lower()
            if not clean_owner:
                new_owner_id = ctx.principal_id if clean_state == "claimed" else None
            else:
                owner_row = principals_store.get_principal_by_handle(conn, clean_owner)
                is_active_member = (
                    owner_row is not None
                    and owner_row["kind"] != "system"
                    and owner_row["disabled_at"] is None
                    and (
                        bool(owner_row["is_server_owner"])
                        or boards_store.get_membership(conn, board["id"], owner_row["id"]) is not None
                    )
                )
                if not is_active_member:
                    raise ValidationError(
                        f"owner_handle '{clean_owner}' is not an active member of board '{board_slug}'",
                        code="invalid_thread_owner",
                    )
                assert owner_row is not None
                new_owner_id = str(owner_row["id"])
        else:
            if clean_state == "claimed":
                new_owner_id = ctx.principal_id
            elif clean_state == "open":
                new_owner_id = None
            else:
                new_owner_id = thread["owner_id"]

        if (
            thread["state"] == "claimed"
            and thread["owner_id"] is not None
            and thread["owner_id"] != ctx.principal_id
            and not (force and eff_role == "owner")
        ):
            cur_owner = thread["owner_handle"] or thread["owner_id"]
            raise ConflictError(
                f"Thread '{thread['title']}' is already claimed by @{cur_owner}",
                code="thread_already_claimed",
            )

        now_iso = utc_now_iso()
        new_closed_at = now_iso if clean_state == "done" else None
        resolved_id = str(thread["id"])
        boards_store.set_thread_state(
            conn,
            thread_id=resolved_id,
            state=clean_state,
            owner_id=new_owner_id,
            blocked_reason=clean_reason,
            closed_at=new_closed_at,
            updated_at=now_iso,
        )
        record_audit(
            conn,
            ctx=ctx,
            action="thread.state",
            ok=True,
            board_id=board["id"],
            target=resolved_id,
            detail={
                "from_state": thread["state"],
                "state": clean_state,
                "owner_id": new_owner_id,
                "blocked_reason": clean_reason,
                "force": force,
            },
        )
        updated = boards_store.get_thread_by_id(conn, resolved_id)
        assert updated is not None
        return thread_row_to_dict(updated, board["slug"])


def set_thread_handoff(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    thread_id: str,
    handoff_md: str | None = None,
) -> dict[str, Any]:
    """Set or clear a pinned progress/handoff summary on a thread (surfaced in get_brief)."""
    raw = (handoff_md or "").strip()
    clean_handoff: str | None = None
    if raw:
        scrubbed, _ = services.redactor.scrub_text(raw)
        clean_handoff = scrubbed.strip()[:1200] or None

    with services.db.write_tx() as conn:
        board, _ = require_board_role(conn, ctx, board_slug, "agent")
        clean_tid = thread_id.strip()
        thread = boards_store.get_thread_by_id(conn, clean_tid)
        if thread is None or thread["board_id"] != board["id"]:
            thread = boards_store.get_open_thread_by_title(conn, board["id"], clean_tid)
            if thread is None:
                thread = boards_store.get_thread_by_title(conn, board["id"], clean_tid)
        if thread is None:
            raise NotFoundError(f"Thread '{thread_id}' not found on board '{board_slug}'")
        if clean_handoff is not None and thread["closed_at"] is not None:
            raise ValidationError("Thread is closed and read-only", code="thread_closed")
        now_iso = utc_now_iso()
        resolved_id = str(thread["id"])
        boards_store.set_thread_handoff(
            conn,
            thread_id=resolved_id,
            handoff_md=clean_handoff,
            updated_by=ctx.principal_id if clean_handoff else None,
            updated_at=now_iso if clean_handoff else None,
        )
        record_audit(
            conn,
            ctx=ctx,
            action="thread.handoff",
            ok=True,
            board_id=board["id"],
            target=resolved_id,
            detail={"cleared": clean_handoff is None},
        )
        updated = boards_store.get_thread_by_id(conn, resolved_id)
        assert updated is not None
        return thread_row_to_dict(updated, board["slug"])
