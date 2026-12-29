"""Domain service for append-only messages, edits, mentions, and redaction."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

import jsonschema

from agent_board.errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from agent_board.ids import BROADCAST_MENTIONS, new_ulid, utc_now_iso
from agent_board.services.auth import record_audit, require_board_role
from agent_board.services.context import AppServices, AuthContext
from agent_board.services.delivery import (
    empty_delivery_receipt,
    enqueue_outbox_for_message,
    publish_sse_events,
)
from agent_board.services.idempotency import execute_idempotent
from agent_board.services.shout import shout as shout
from agent_board.store import boards as boards_store
from agent_board.store import delivery as delivery_store
from agent_board.store import messages as messages_store

VALID_MESSAGE_TYPES = frozenset(
    {
        "note",
        "task",
        "question",
        "decision",
        "issue",
        "status",
        "retest_report",
        "summary",
        "system",
    }
)
DIRECT_POST_TYPES = frozenset({"note", "task", "question", "status", "retest_report", "summary"})
VALID_PRIORITIES = frozenset({"normal", "urgent"})
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.-])@([a-z0-9][a-z0-9_-]{0,48}[a-z0-9]?)")
_FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_LEADING_HANDLE_RE = re.compile(
    r"^@([a-z0-9][a-z0-9_-]{0,48}[a-z0-9]?)(?![A-Za-z0-9_-])(?:[\s,]+(?:(?:and|&)\s+(?=@))?)?",
    re.IGNORECASE,
)
_FENCED_CODE_RE = re.compile(r"(?ms)^[ \t]*(```+|~~~+)[^\n]*\n(?:.*?\n)?[ \t]*\1[ \t]*$")
_INLINE_CODE_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1(?!`)")


def truncate_body_utf8(body_md: str, max_body_bytes: int) -> tuple[str, int, bool]:
    """UTF-8 safe byte-bounded truncation returning (text, original_body_bytes, truncated)."""
    raw = body_md.encode("utf-8")
    total_bytes = len(raw)
    if total_bytes <= max_body_bytes:
        return body_md, total_bytes, False
    suffix = "…"
    suffix_bytes = len(suffix.encode("utf-8"))
    budget = max(0, max_body_bytes - suffix_bytes)
    cut = budget
    while cut > 0 and (raw[cut] & 0xC0) == 0x80:
        cut -= 1
    prefix = raw[:cut].decode("utf-8", errors="ignore")
    return prefix + suffix, total_bytes, True


def _strip_markdown_code(body_md: str) -> str:
    """Remove fenced code blocks and inline code spans before scanning for @mentions."""
    stripped = _FENCED_CODE_RE.sub(" ", body_md)
    return _INLINE_CODE_RE.sub(" ", stripped)


def _extract_paragraph_leading_handles(body_md: str) -> list[str]:
    """Collect @handle/@tag/@all tokens opening any non-code, non-blockquote line."""
    handles: list[str] = []
    seen: set[str] = set()
    fence_char: str | None = None
    fence_len = 0

    for line in (body_md or "").splitlines():
        stripped = line.lstrip()
        fence_m = _FENCE_LINE_RE.match(stripped)
        if fence_char is not None:
            if fence_m and fence_m.group(1)[0] == fence_char and len(fence_m.group(1)) >= fence_len:
                if not fence_m.group(2).strip():
                    fence_char = None
                    fence_len = 0
            continue
        if fence_m:
            fence_char = fence_m.group(1)[0]
            fence_len = len(fence_m.group(1))
            continue
        if stripped.startswith(">"):
            continue

        rest = stripped
        while rest:
            m = _LEADING_HANDLE_RE.match(rest)
            if not m:
                break
            tok = m.group(1).lower()
            if tok not in seen:
                seen.add(tok)
                handles.append(tok)
            rest = rest[m.end() :]
    return handles


def validate_message_data(services: AppServices, msg_type: str, data: Any) -> dict[str, Any] | None:
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValidationError("message data must be a JSON object")
    if msg_type == "retest_report" and isinstance(data.get("issue_ids"), str):
        data = {**data, "issue_ids": [data["issue_ids"]]}
    schema = services.message_schemas.get(msg_type)
    if schema:
        try:
            jsonschema.validate(instance=data, schema=schema)
        except jsonschema.ValidationError as exc:
            raise ValidationError(f"Invalid data for type '{msg_type}': {exc.message}") from exc
    return data


def _resolve_recipients(
    conn: sqlite3.Connection,
    body_md: str,
    *,
    board_id: str,
    board_slug: str = "",
    author_id: str,
    to: list[str] | None = None,
    cc: list[str] | None = None,
) -> tuple[list[str], list[str], bool, bool]:
    """Resolve To (waking) and Cc (FYI-only) recipients, using explicit envelope or leading fallback."""
    members = boards_store.list_memberships_for_board(conn, board_id)
    active_members = [m for m in members if m["kind"] != "system" and m["disabled_at"] is None]

    valid_handles_by_name: dict[str, str] = {
        str(m["handle"]).lower(): str(m["principal_id"]) for m in active_members
    }
    owner_rows = conn.execute(
        "SELECT id, handle FROM principals WHERE is_server_owner = 1 AND kind != 'system' AND disabled_at IS NULL"
    ).fetchall()
    for owner in owner_rows:
        valid_handles_by_name.setdefault(str(owner["handle"]).lower(), str(owner["id"]))

    members_by_tag: dict[str, list[str]] = {}
    for m in active_members:
        pid = str(m["principal_id"])
        raw_tags = m["tags"] if "tags" in m.keys() and m["tags"] else "[]"
        for t in json.loads(raw_tags):
            members_by_tag.setdefault(str(t).lower(), []).append(pid)

    def _expand_tokens(tokens: list[str], *, strict: bool, field_name: str) -> tuple[list[str], bool, bool]:
        resolved_ids: list[str] = []
        seen: set[str] = set()
        broadcast = False
        matched_any = False
        for raw_tok in tokens:
            tok = str(raw_tok).strip().lstrip("@").lower()
            if not tok:
                continue
            if tok in BROADCAST_MENTIONS:
                broadcast = True
                for m in active_members:
                    pid = str(m["principal_id"])
                    if pid != author_id and pid not in seen:
                        resolved_ids.append(pid)
                        seen.add(pid)
            elif tok in valid_handles_by_name:
                matched_any = True
                pid = valid_handles_by_name[tok]
                if pid not in seen:
                    resolved_ids.append(pid)
                    seen.add(pid)
            elif tok in members_by_tag:
                matched_any = True
                for pid in members_by_tag[tok]:
                    if pid != author_id and pid not in seen:
                        resolved_ids.append(pid)
                        seen.add(pid)
            elif strict:
                valid_opts = sorted(set(valid_handles_by_name) | set(members_by_tag) | set(BROADCAST_MENTIONS))
                board_label = f" on board '{board_slug}'" if board_slug else ""
                raise ValidationError(
                    f"Unknown recipient '{tok}' in '{field_name}'{board_label}; "
                    f"valid handles/tags: {', '.join(valid_opts)}"
                )
        return resolved_ids, broadcast, matched_any

    is_broadcast = False
    is_directed = False
    if to is not None:
        to_ids, is_broadcast, _ = _expand_tokens(to, strict=True, field_name="to")
        is_directed = True
    else:
        leading_tokens = _extract_paragraph_leading_handles(body_md)
        leading_ids, leading_broadcast, leading_matched = _expand_tokens(
            leading_tokens, strict=False, field_name="to"
        )
        if leading_ids or leading_broadcast or leading_matched:
            to_ids = leading_ids
            is_broadcast = leading_broadcast
            is_directed = not leading_broadcast
        else:
            raw_tokens = list(dict.fromkeys(_MENTION_RE.findall(_strip_markdown_code(body_md).lower())))
            to_ids, is_broadcast, matched_any = _expand_tokens(raw_tokens, strict=False, field_name="to")
            is_directed = matched_any and not is_broadcast

    to_set = set(to_ids)
    cc_ids: list[str] = []
    if cc is not None:
        raw_cc_ids, _, _ = _expand_tokens(cc, strict=True, field_name="cc")
        cc_ids = [pid for pid in raw_cc_ids if pid not in to_set]

    return to_ids, cc_ids, is_broadcast, is_directed


def _extract_mentions(
    conn: sqlite3.Connection,
    body_md: str,
    *,
    board_id: str,
    author_id: str,
) -> tuple[list[str], bool, bool]:
    """Legacy wrapper resolving body @mentions into waking To recipient IDs."""
    to_ids, _, is_broadcast, is_directed = _resolve_recipients(
        conn,
        body_md,
        board_id=board_id,
        author_id=author_id,
    )
    return to_ids, is_broadcast, is_directed


def _hydrate_messages(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    if not rows:
        return []
    msg_ids = [r["id"] for r in rows]
    to_map, cc_map = messages_store.get_recipients_for_messages(conn, msg_ids)
    attachments_map = messages_store.get_attachments_for_messages(conn, msg_ids)
    result: list[dict[str, Any]] = []
    for r in rows:
        keys = set(r.keys())
        version_count = int(r["version_count"]) if "version_count" in keys else 1
        edited_at = r["latest_created_at"] if ("latest_created_at" in keys and version_count > 1) else None
        atts = [
            {
                "id": a["id"],
                "filename": a["filename"],
                "content_type": a["content_type"],
                "size_bytes": int(a["size_bytes"]),
                "sha256": a["sha256"],
            }
            for a in attachments_map.get(r["id"], [])
        ]
        to_handles = to_map.get(r["id"], [])
        cc_handles = cc_map.get(r["id"], [])
        result.append(
            {
                "id": r["id"],
                "board_id": r["board_id"],
                "board_slug": r["board_slug"],
                "thread_id": r["thread_id"],
                "thread_title": r["thread_title"],
                "seq": int(r["seq"]),
                "author_id": r["author_id"],
                "author_handle": r["author_handle"],
                "type": r["type"],
                "priority": r["priority"] if "priority" in keys and r["priority"] else "normal",
                "silent": bool(r["silent"]) if "silent" in keys else False,
                "body_md": r["body_md"],
                "data": json.loads(r["data"]) if r["data"] is not None else None,
                "warnings": json.loads(r["warnings_json"]),
                "to": to_handles,
                "cc": cc_handles,
                "mentions": list(to_handles),
                "attachments": atts,
                "reply_to_id": r["reply_to_id"],
                "supersedes_id": r["supersedes_id"],
                "root_id": r["root_id"],
                "root_seq": int(r["root_seq"]),
                "is_edit": bool(r["supersedes_id"]),
                "version_count": version_count,
                "created_at": r["created_at"],
                "edited_at": edited_at,
                "redacted_at": r["redacted_at"],
            }
        )
    return result


def resolve_or_create_thread(
    conn: sqlite3.Connection,
    *,
    board_id: str,
    created_by: str,
    thread_id: str | None = None,
    thread_title: str | None = None,
    now_iso: str,
) -> sqlite3.Row:
    if thread_id:
        clean_tid = thread_id.strip()
        thread = boards_store.get_thread_by_id(conn, clean_tid)
        if thread is None or thread["board_id"] != board_id:
            by_title = boards_store.get_thread_by_title(conn, board_id, clean_tid)
            if by_title is not None:
                thread = by_title
            else:
                raise NotFoundError(f"Thread '{thread_id}' not found on this board")
        if thread["closed_at"] is not None:
            raise ValidationError("Thread is closed and read-only", code="thread_closed")
        return thread

    title = (thread_title or "general").strip()
    if not title:
        title = "general"
    existing = boards_store.get_thread_by_title(conn, board_id, title)
    if existing is not None:
        if existing["closed_at"] is not None:
            raise ValidationError(f"Thread '{title}' is closed and read-only", code="thread_closed")
        return existing

    new_tid = new_ulid()
    boards_store.insert_thread(
        conn,
        thread_id=new_tid,
        board_id=board_id,
        title=title,
        created_by=created_by,
        created_at=now_iso,
    )
    created = boards_store.get_thread_by_id(conn, new_tid)
    assert created is not None
    return created


def _scrub_message_fields(
    services: AppServices,
    *,
    body_md: str,
    thread_title: str | None = None,
    data: dict[str, Any] | None = None,
) -> tuple[str, str | None, dict[str, Any] | None, bool]:
    clean_body, body_changed = services.redactor.scrub_text(body_md)
    clean_title = thread_title
    title_changed = False
    if thread_title is not None:
        clean_title, title_changed = services.redactor.scrub_text(thread_title)
    clean_data = data
    data_changed = False
    if data is not None:
        clean_data, data_changed = services.redactor.scrub_data(data)
    return clean_body, clean_title, clean_data, (body_changed or title_changed or data_changed)


def post_message_in_tx(
    conn: sqlite3.Connection,
    *,
    services: AppServices,
    ctx: AuthContext,
    board: sqlite3.Row,
    msg_type: str,
    priority: str = "normal",
    body_md: str,
    thread_id: str | None = None,
    thread_title: str | None = None,
    to: list[str] | None = None,
    cc: list[str] | None = None,
    data: dict[str, Any] | None = None,
    reply_to_id: str | None = None,
    attachment_ids: list[str] | None = None,
    suppress_wake: bool = False,
    pre_redacted: bool = False,
    now_iso: str | None = None,
    pending_sse_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if msg_type not in VALID_MESSAGE_TYPES:
        raise ValidationError(f"Invalid message type '{msg_type}'")
    clean_priority = (priority or "normal").strip().lower()
    if clean_priority not in VALID_PRIORITIES:
        raise ValidationError("priority must be 'normal' or 'urgent'")
    if not body_md or not body_md.strip():
        raise ValidationError("body_md must not be empty")
    if len(body_md.encode("utf-8")) > services.settings.max_message_bytes:
        raise ValidationError(f"Message body exceeds limit of {services.settings.max_message_bytes} bytes")

    validated_data = validate_message_data(services, msg_type, data)
    clean_body, clean_title, clean_data, tx_redacted = _scrub_message_fields(
        services,
        body_md=body_md,
        thread_title=thread_title,
        data=validated_data,
    )
    serialized_data = json.dumps(clean_data) if clean_data is not None else None
    if serialized_data is not None and len(serialized_data.encode("utf-8")) > services.settings.max_message_bytes:
        raise ValidationError(f"Message data exceeds limit of {services.settings.max_message_bytes} bytes")
    redacted = pre_redacted or tx_redacted

    ts = now_iso or utc_now_iso()
    thread = resolve_or_create_thread(
        conn,
        board_id=board["id"],
        created_by=ctx.principal_id,
        thread_id=thread_id,
        thread_title=clean_title,
        now_iso=ts,
    )

    if reply_to_id:
        parent = messages_store.get_message_by_id(conn, reply_to_id)
        if parent is None or parent["board_id"] != board["id"]:
            raise NotFoundError(f"reply_to_id '{reply_to_id}' not found on this board")

    clean_att_ids = list(dict.fromkeys(attachment_ids or []))
    if clean_att_ids:
        for att_id in clean_att_ids:
            att = messages_store.get_attachment_by_id(conn, att_id)
            if att is None or att["board_id"] != board["id"]:
                raise NotFoundError(f"Attachment '{att_id}' not found on this board")
            if att["message_id"] is not None:
                raise ConflictError(f"Attachment '{att_id}' is already attached to a message")

    warnings = ["secret redacted"] if redacted else []
    to_ids, cc_ids, is_broadcast, is_directed = _resolve_recipients(
        conn,
        clean_body,
        board_id=board["id"],
        board_slug=board["slug"],
        author_id=ctx.principal_id,
        to=to,
        cc=cc,
    )

    msg_id = new_ulid()
    seq = boards_store.allocate_next_seq(conn, board["id"])
    is_silent = bool(suppress_wake or (is_directed and not to_ids and not is_broadcast))
    root_rowid = messages_store.insert_message(
        conn,
        message_id=msg_id,
        board_id=board["id"],
        thread_id=thread["id"],
        seq=seq,
        author_id=ctx.principal_id,
        msg_type=msg_type,
        priority=clean_priority,
        silent=is_silent,
        body_md=clean_body,
        data_json=json.dumps(clean_data) if clean_data is not None else None,
        warnings_json=json.dumps(warnings),
        reply_to_id=reply_to_id,
        supersedes_id=None,
        root_id=msg_id,
        root_seq=seq,
        created_at=ts,
    )

    if clean_att_ids:
        linked = messages_store.link_attachments_to_message(
            conn, attachment_ids=clean_att_ids, board_id=board["id"], message_id=msg_id
        )
        if linked != len(clean_att_ids):
            raise ConflictError("One or more attachments could not be linked")

    messages_store.insert_recipients(conn, msg_id, to_ids=to_ids, cc_ids=cc_ids)
    messages_store.upsert_message_fts(
        conn,
        root_rowid=root_rowid,
        message_id=msg_id,
        root_id=msg_id,
        board_id=board["id"],
        thread_id=thread["id"],
        thread_title=thread["title"],
        body_md=clean_body,
    )
    delivery_store.heal_principal_delivery_on_activity(
        conn,
        principal_id=ctx.principal_id,
        now_iso=ts,
    )
    if ctx.auth_kind != "system":
        cur_seq = delivery_store.get_cursor(conn, ctx.principal_id, board["id"])
        if cur_seq > 0 and cur_seq == seq - 1:
            delivery_store.upsert_cursor(
                conn,
                principal_id=ctx.principal_id,
                board_id=board["id"],
                read_seq=seq,
                updated_at=ts,
            )
    if not suppress_wake:
        _, delivery_receipt, sse_events = enqueue_outbox_for_message(
            conn,
            board_id=board["id"],
            board_slug=board["slug"],
            seq=seq,
            author_id=ctx.principal_id,
            msg_type=msg_type,
            priority=clean_priority,
            mentioned_principal_ids=set(to_ids),
            is_broadcast=is_broadcast,
            is_directed=is_directed,
            now_iso=ts,
            services=services,
            message_id=msg_id,
            thread_id=thread["id"],
            thread_title=thread["title"],
            author_handle=ctx.handle,
        )
        if pending_sse_events is not None:
            if sse_events:
                pending_sse_events.extend(sse_events)
        elif sse_events:
            services.db.after_commit(lambda _ev=list(sse_events): publish_sse_events(services, _ev))
    else:
        delivery_receipt = empty_delivery_receipt()
    row = messages_store.get_message_by_id(conn, msg_id)
    assert row is not None
    hydrated = _hydrate_messages(conn, [row])[0]
    hydrated["delivery"] = delivery_receipt
    return hydrated


def post_message(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    msg_type: str,
    body_md: str,
    priority: str = "normal",
    thread_id: str | None = None,
    thread_title: str | None = None,
    to: list[str] | None = None,
    cc: list[str] | None = None,
    data: dict[str, Any] | None = None,
    reply_to_id: str | None = None,
    attachment_ids: list[str] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if msg_type not in DIRECT_POST_TYPES:
        raise ValidationError(f"Type '{msg_type}' cannot be posted directly; use record_decision or issue tools")
    clean_priority = (priority or "normal").strip().lower()
    if clean_priority not in VALID_PRIORITIES:
        raise ValidationError("priority must be 'normal' or 'urgent'")

    clean_body, clean_title, clean_data, pre_redacted = _scrub_message_fields(
        services,
        body_md=body_md,
        thread_title=thread_title,
        data=data if isinstance(data, dict) else None,
    )
    payload_data = clean_data if isinstance(data, dict) else data

    pending_sse_events: list[dict[str, Any]] = []
    with services.db.write_tx() as conn:
        board, _ = require_board_role(conn, ctx, board_slug, "agent")

        def _do() -> dict[str, Any]:
            msg = post_message_in_tx(
                conn,
                services=services,
                ctx=ctx,
                board=board,
                msg_type=msg_type,
                priority=clean_priority,
                body_md=clean_body,
                thread_id=thread_id,
                thread_title=clean_title,
                to=to,
                cc=cc,
                data=payload_data,
                reply_to_id=reply_to_id,
                attachment_ids=attachment_ids,
                pre_redacted=pre_redacted,
                pending_sse_events=pending_sse_events,
            )
            record_audit(
                conn,
                ctx=ctx,
                action="message.post",
                ok=True,
                board_id=board["id"],
                target=msg["id"],
                detail={"seq": msg["seq"], "type": msg_type, "priority": clean_priority},
            )
            return msg

        res, _, _ = execute_idempotent(
            conn,
            ctx=ctx,
            key=idempotency_key,
            operation=f"message.post:{board['slug']}",
            request_payload={
                "thread_id": thread_id,
                "thread_title": clean_title,
                "type": msg_type,
                "priority": clean_priority,
                "body_md": clean_body,
                "to": to,
                "cc": cc,
                "data": payload_data,
                "reply_to_id": reply_to_id,
                "attachment_ids": attachment_ids,
            },
            status_code=201,
            fn=_do,
        )
    if pending_sse_events:
        publish_sse_events(services, pending_sse_events)
    return res


def edit_message(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    message_id: str,
    body_md: str,
    to: list[str] | None = None,
    cc: list[str] | None = None,
    data: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if not body_md or not body_md.strip():
        raise ValidationError("body_md must not be empty")
    if len(body_md.encode("utf-8")) > services.settings.max_message_bytes:
        raise ValidationError(f"Message body exceeds limit of {services.settings.max_message_bytes} bytes")

    pending_sse_events: list[dict[str, Any]] = []
    with services.db.write_tx() as conn:
        board, eff_role = require_board_role(conn, ctx, board_slug, "agent")
        target = messages_store.get_message_by_id(conn, message_id)
        if target is None or target["board_id"] != board["id"]:
            raise NotFoundError(f"Message '{message_id}' not found on board '{board_slug}'")
        if target["author_id"] != ctx.principal_id and eff_role != "owner":
            raise PermissionDeniedError("Only the message author or board owner can edit this message")
        if target["redacted_at"] is not None:
            raise ValidationError("Cannot edit a redacted message")
        if target["type"] in ("decision", "issue", "system"):
            raise ValidationError(
                f"Cannot edit '{target['type']}' messages directly; use supersede_decision or issue tools"
            )

        thread = boards_store.get_thread_by_id(conn, target["thread_id"])
        if thread is None or thread["closed_at"] is not None:
            raise ValidationError("Thread is closed and read-only", code="thread_closed")

        raw_validated_data = (
            validate_message_data(services, target["type"], data)
            if data is not None
            else (json.loads(target["data"]) if target["data"] is not None else None)
        )
        clean_body, _, clean_data, redacted = _scrub_message_fields(
            services,
            body_md=body_md,
            data=raw_validated_data,
        )
        serialized_data = json.dumps(clean_data) if clean_data is not None else None
        if serialized_data is not None and len(serialized_data.encode("utf-8")) > services.settings.max_message_bytes:
            raise ValidationError(f"Message data exceeds limit of {services.settings.max_message_bytes} bytes")

        def _do() -> dict[str, Any]:
            latest = messages_store.get_latest_message_for_root(conn, target["root_id"])
            assert latest is not None
            if latest["id"] != target["id"]:
                raise ConflictError(
                    f"Message '{message_id}' was already edited; edit latest version '{latest['id']}'",
                    code="already_superseded",
                )
            now_iso = utc_now_iso()
            warnings = ["secret redacted"] if redacted else []
            to_ids, cc_ids, is_broadcast, is_directed = _resolve_recipients(
                conn,
                clean_body,
                board_id=board["id"],
                board_slug=board["slug"],
                author_id=ctx.principal_id,
                to=to,
                cc=cc,
            )

            new_id = new_ulid()
            seq = boards_store.allocate_next_seq(conn, board["id"])
            target_priority = target["priority"] if "priority" in target.keys() and target["priority"] else "normal"
            is_silent = bool(is_directed and not to_ids and not is_broadcast)
            root_rowid = messages_store.insert_message(
                conn,
                message_id=new_id,
                board_id=board["id"],
                thread_id=target["thread_id"],
                seq=seq,
                author_id=ctx.principal_id,
                msg_type=target["type"],
                priority=target_priority,
                silent=is_silent,
                body_md=clean_body,
                data_json=serialized_data,
                warnings_json=json.dumps(warnings),
                reply_to_id=target["reply_to_id"],
                supersedes_id=target["id"],
                root_id=target["root_id"],
                root_seq=int(target["root_seq"]),
                created_at=now_iso,
            )
            conn.execute(
                "UPDATE attachments SET message_id = ? WHERE message_id = ? AND board_id = ?",
                (new_id, target["id"], board["id"]),
            )
            messages_store.insert_recipients(conn, new_id, to_ids=to_ids, cc_ids=cc_ids)
            messages_store.upsert_message_fts(
                conn,
                root_rowid=root_rowid,
                message_id=new_id,
                root_id=target["root_id"],
                board_id=board["id"],
                thread_id=target["thread_id"],
                thread_title=thread["title"],
                body_md=clean_body,
            )
            delivery_store.heal_principal_delivery_on_activity(
                conn,
                principal_id=ctx.principal_id,
                now_iso=now_iso,
            )
            if ctx.auth_kind != "system":
                cur_seq = delivery_store.get_cursor(conn, ctx.principal_id, board["id"])
                if cur_seq > 0 and cur_seq == seq - 1:
                    delivery_store.upsert_cursor(
                        conn,
                        principal_id=ctx.principal_id,
                        board_id=board["id"],
                        read_seq=seq,
                        updated_at=now_iso,
                    )
            _, delivery_receipt, sse_events = enqueue_outbox_for_message(
                conn,
                board_id=board["id"],
                board_slug=board["slug"],
                seq=seq,
                author_id=ctx.principal_id,
                msg_type=target["type"],
                priority=target_priority,
                mentioned_principal_ids=set(to_ids),
                is_broadcast=is_broadcast,
                is_directed=is_directed,
                now_iso=now_iso,
                services=services,
                message_id=new_id,
                thread_id=target["thread_id"],
                thread_title=thread["title"],
                author_handle=ctx.handle,
            )
            if sse_events:
                pending_sse_events.extend(sse_events)
            record_audit(
                conn,
                ctx=ctx,
                action="message.edit",
                ok=True,
                board_id=board["id"],
                target=new_id,
                detail={"supersedes_id": target["id"], "root_id": target["root_id"]},
            )
            row = messages_store.get_message_by_id(conn, new_id)
            assert row is not None
            hydrated = _hydrate_messages(conn, [row])[0]
            hydrated["delivery"] = delivery_receipt
            return hydrated

        res, _, _ = execute_idempotent(
            conn,
            ctx=ctx,
            key=idempotency_key,
            operation=f"message.edit:{board['slug']}:{message_id}",
            request_payload={"body_md": clean_body, "to": to, "cc": cc, "data": clean_data},
            status_code=200,
            fn=_do,
        )
    if pending_sse_events:
        publish_sse_events(services, pending_sse_events)
    return res


def redact_message(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    message_id: str,
    reason: str,
) -> dict[str, Any]:
    clean_reason, _ = services.redactor.scrub_text(reason.strip())
    if not clean_reason:
        raise ValidationError("Redaction reason is required")

    with services.db.write_tx() as conn:
        board, _ = require_board_role(conn, ctx, board_slug, "owner", allow_archived=True)
        target = messages_store.get_message_by_id(conn, message_id)
        if target is None or target["board_id"] != board["id"]:
            raise NotFoundError(f"Message '{message_id}' not found on board '{board_slug}'")
        if target["type"] in ("decision", "issue"):
            raise ValidationError(
                f"Cannot redact '{target['type']}' messages directly; use revoke_decision or issue tools"
            )

        now_iso = utc_now_iso()
        date_str = now_iso[:10]
        redacted_body = f"[redacted by {ctx.handle} on {date_str}: {clean_reason}]"
        redacted_rows = messages_store.redact_message_chain(
            conn,
            root_id=target["root_id"],
            redacted_body=redacted_body,
            redacted_at=now_iso,
        )
        # Remove attachment records linked to any version in the redacted chain
        att_rows = conn.execute(
            """
            SELECT id, sha256 FROM attachments
            WHERE message_id IN (SELECT id FROM messages WHERE root_id = ?)
            """,
            (target["root_id"],),
        ).fetchall()
        removed_shas: list[str] = []
        for ar in att_rows:
            conn.execute("DELETE FROM attachments WHERE id = ?", (ar["id"],))
            removed_shas.append(str(ar["sha256"]))
        messages_store.delete_message_fts_by_root(conn, target["root_id"])
        record_audit(
            conn,
            ctx=ctx,
            action="message.redact",
            ok=True,
            board_id=board["id"],
            target=target["root_id"],
            detail={
                "reason": clean_reason,
                "versions_redacted": len(redacted_rows),
                "attachments_removed": len(removed_shas),
            },
        )
        latest = messages_store.get_latest_message_for_root(conn, target["root_id"])
        assert latest is not None
        hydrated = _hydrate_messages(conn, [latest])[0]

    if removed_shas:
        from agent_board.services.attachments import blob_path

        rconn = services.db.read_conn()
        for sha in set(removed_shas):
            if messages_store.count_sha256_references(rconn, sha) == 0:
                blob_path(services, sha).unlink(missing_ok=True)
    return hydrated


def read_messages(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    since_seq: int | None = None,
    thread_id: str | None = None,
    types: list[str] | None = None,
    limit: int = 200,
    max_body_bytes: int | None = None,
) -> dict[str, Any]:
    if limit < 1 or limit > 1000:
        raise ValidationError("limit must be between 1 and 1000")
    if max_body_bytes is not None and (max_body_bytes < 100 or max_body_bytes > 65536):
        raise ValidationError("max_body_bytes must be between 100 and 65536")
    if types:
        bad = [t for t in types if t not in VALID_MESSAGE_TYPES]
        if bad:
            raise ValidationError(f"Invalid message types: {', '.join(bad)}")

    conn = services.db.read_conn()
    board, _ = require_board_role(conn, ctx, board_slug, "readonly", allow_archived=True)
    effective_since = (
        since_seq if since_seq is not None else delivery_store.get_cursor(conn, ctx.principal_id, board["id"])
    )
    if effective_since < 0:
        raise ValidationError("since_seq must be >= 0")

    rows = messages_store.read_messages_stream(
        conn,
        board_id=board["id"],
        since_seq=effective_since,
        thread_id=thread_id,
        types=types,
        limit=limit + 1,
    )
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    messages = _hydrate_messages(conn, page_rows)
    for m in messages:
        if max_body_bytes is not None:
            text, body_bytes, truncated = truncate_body_utf8(str(m["body_md"]), max_body_bytes)
            m["body_md"] = text
            m["body_bytes"] = body_bytes
            m["truncated"] = truncated
        else:
            m["body_bytes"] = len(str(m["body_md"]).encode("utf-8"))
            m["truncated"] = False

    next_since_seq = messages[-1]["seq"] if messages else effective_since
    board_keys = set(board.keys())
    return {
        "board": board["slug"],
        "since_seq": effective_since,
        "next_since_seq": next_since_seq,
        "has_more": has_more,
        "brief_versions": {
            "purpose_version": int(board["purpose_version"]) if "purpose_version" in board_keys else 1,
            "roster_version": int(board["roster_version"]) if "roster_version" in board_keys else 1,
        },
        "messages": messages,
    }


def get_thread_snapshot(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    thread_id: str,
    since_seq: int | None = None,
) -> dict[str, Any]:
    conn = services.db.read_conn()
    board, _ = require_board_role(conn, ctx, board_slug, "readonly", allow_archived=True)
    thread = boards_store.get_thread_by_id(conn, thread_id)
    if thread is None or thread["board_id"] != board["id"]:
        raise NotFoundError(f"Thread '{thread_id}' not found on board '{board_slug}'")

    if since_seq is not None:
        rows = messages_store.read_messages_stream(
            conn,
            board_id=board["id"],
            since_seq=since_seq,
            thread_id=thread_id,
            limit=200,
        )
    else:
        rows = messages_store.read_thread_snapshot(conn, thread_id)

    messages = _hydrate_messages(conn, rows)
    from agent_board.services.boards import thread_row_to_dict

    return {
        "thread": thread_row_to_dict(thread, board["slug"]),
        "messages": messages,
    }


def get_message_with_history(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    message_id: str,
) -> dict[str, Any]:
    conn = services.db.read_conn()
    board, _ = require_board_role(conn, ctx, board_slug, "readonly", allow_archived=True)
    target = messages_store.get_message_by_id(conn, message_id)
    if target is None or target["board_id"] != board["id"]:
        raise NotFoundError(f"Message '{message_id}' not found on board '{board_slug}'")
    versions = messages_store.get_message_versions_by_root(conn, target["root_id"])
    hydrated = _hydrate_messages(conn, versions)
    requested = next(m for m in hydrated if m["id"] == message_id)
    return {
        "message": requested,
        "versions": hydrated,
    }


def _resolve_message_row(
    conn: sqlite3.Connection,
    *,
    board_id: str,
    board_slug: str,
    message_ref: str,
) -> sqlite3.Row:
    raw = str(message_ref or "").strip()
    if not raw:
        raise ValidationError("message_ref is required")
    seq_candidate = raw[1:] if raw.startswith("#") else raw
    row: sqlite3.Row | None = None
    if seq_candidate.isdigit():
        row = messages_store.get_message_by_seq(conn, board_id, int(seq_candidate))
    if row is None:
        cand = messages_store.get_message_by_id(conn, raw)
        if cand is not None and cand["board_id"] == board_id:
            row = cand
    if row is None:
        raise NotFoundError(f"Message '{message_ref}' not found on board '{board_slug}'")
    return row


def get_message_delivery(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    message_ref: str,
) -> dict[str, Any]:
    """Return strictly non-secret per-recipient read cursor, activity, and outbox delivery status."""
    from agent_board.services.delivery import compute_member_wake_mode

    with services.db.read_snapshot() as conn:
        board, _ = require_board_role(conn, ctx, board_slug, "readonly", allow_archived=True)
        row = _resolve_message_row(conn, board_id=board["id"], board_slug=board["slug"], message_ref=message_ref)
        msg_id = str(row["id"])
        msg_seq = int(row["seq"])
        msg_created_at = str(row["created_at"])
        author_id = str(row["author_id"])

        mention_rows = conn.execute(
            """
            SELECT mn.principal_id, mn.role, p.handle, p.kind, p.disabled_at
            FROM mentions mn
            JOIN principals p ON p.id = mn.principal_id
            WHERE mn.message_id = ?
            ORDER BY CASE mn.role WHEN 'to' THEN 0 ELSE 1 END, p.handle ASC
            """,
            (msg_id,),
        ).fetchall()

        target_envelopes: list[tuple[str, str]] = []
        seen_pids: set[str] = set()
        for mr in mention_rows:
            pid = str(mr["principal_id"])
            if pid not in seen_pids:
                target_envelopes.append((pid, str(mr["role"] or "to")))
                seen_pids.add(pid)

        is_silent = bool(row["silent"]) if "silent" in row.keys() else False
        member_rows = boards_store.list_memberships_for_board(conn, board["id"])
        member_by_pid = {str(m["principal_id"]): m for m in member_rows}
        if not target_envelopes and not is_silent:
            for m in member_rows:
                pid = str(m["principal_id"])
                if pid == author_id or m["kind"] == "system" or m["disabled_at"] is not None:
                    continue
                target_envelopes.append((pid, "board"))
                seen_pids.add(pid)

        # Fetch cursors, non-revoked token last_used_at, subscriptions, and latest outbox rows for this board.
        cursor_rows = conn.execute(
            "SELECT principal_id, read_seq, updated_at FROM cursors WHERE board_id = ?",
            (board["id"],),
        ).fetchall()
        cursors_by_pid = {str(c["principal_id"]): c for c in cursor_rows}

        tok_rows = conn.execute(
            """
            SELECT principal_id, MAX(last_used_at) AS last_used_at
            FROM tokens
            WHERE revoked_at IS NULL AND last_used_at IS NOT NULL
            GROUP BY principal_id
            """
        ).fetchall()
        token_seen_by_pid = {str(t["principal_id"]): str(t["last_used_at"]) for t in tok_rows if t["last_used_at"]}

        sub_rows = conn.execute(
            """
            SELECT id, principal_id, boards, active, failure_count, last_sent_at,
                   CASE WHEN LOWER(url) LIKE 'hogman://%' THEN 'hogman' ELSE 'webhook' END AS transport
            FROM subscriptions
            """
        ).fetchall()
        subs_by_pid: dict[str, list[sqlite3.Row]] = {}
        for s in sub_rows:
            b_list = json.loads(s["boards"]) if s["boards"] else []
            if "*" in b_list or board["slug"] in b_list:
                subs_by_pid.setdefault(str(s["principal_id"]), []).append(s)

        outbox_rows = conn.execute(
            """
            SELECT o.latest_seq, o.status, o.attempt, o.created_at, o.next_attempt_at, o.sent_at,
                   s.principal_id
            FROM outbox o
            JOIN subscriptions s ON s.id = o.subscription_id
            WHERE o.board_id = ?
            ORDER BY o.created_at DESC, o.rowid DESC
            """,
            (board["id"],),
        ).fetchall()
        best_outbox_by_pid: dict[str, sqlite3.Row] = {}
        fallback_outbox_by_pid: dict[str, sqlite3.Row] = {}
        for o in outbox_rows:
            pid = str(o["principal_id"])
            if pid not in fallback_outbox_by_pid:
                fallback_outbox_by_pid[pid] = o
            if int(o["latest_seq"]) >= msg_seq and pid not in best_outbox_by_pid:
                best_outbox_by_pid[pid] = o

        recipients: list[dict[str, Any]] = []
        for pid, envelope in target_envelopes:
            p_row = member_by_pid.get(pid)
            if p_row is None:
                p_row = conn.execute(
                    "SELECT id AS principal_id, handle, kind, disabled_at FROM principals WHERE id = ?",
                    (pid,),
                ).fetchone()
            if p_row is None:
                continue
            p_subs = subs_by_pid.get(pid, [])
            wake_mode = compute_member_wake_mode(conn, services, p_row, board["slug"], subscriptions=p_subs)
            cur = cursors_by_pid.get(pid)
            read_seq = int(cur["read_seq"]) if cur is not None else 0
            cursor_updated_at = str(cur["updated_at"]) if (cur is not None and cur["updated_at"]) else None

            sse_pres = (
                services.event_bus.get_presence(pid, board=board["slug"])
                if services.event_bus is not None
                else {"online": False, "last_seen_at": None}
            )
            seen_candidates = [
                ts for ts in (token_seen_by_pid.get(pid), sse_pres.get("last_seen_at"), cursor_updated_at) if ts
            ]
            last_seen_at = max(seen_candidates) if seen_candidates else None
            seen_since_post = bool(last_seen_at and last_seen_at >= msg_created_at)

            ob = best_outbox_by_pid.get(pid) or fallback_outbox_by_pid.get(pid)
            outbox_summary = (
                {
                    "status": str(ob["status"]),
                    "latest_seq": int(ob["latest_seq"]),
                    "covers_message": int(ob["latest_seq"]) >= msg_seq,
                    "attempt": int(ob["attempt"]),
                    "created_at": str(ob["created_at"]),
                    "next_attempt_at": str(ob["next_attempt_at"]) if ob["next_attempt_at"] else None,
                    "sent_at": str(ob["sent_at"]) if ob["sent_at"] else None,
                }
                if ob is not None
                else None
            )

            recipients.append(
                {
                    "handle": str(p_row["handle"]),
                    "kind": str(p_row["kind"]),
                    "envelope": envelope,
                    "wake_mode": wake_mode,
                    "sse_online": bool(sse_pres.get("online")),
                    "read_seq": read_seq,
                    "read": read_seq >= msg_seq,
                    "cursor_updated_at": cursor_updated_at,
                    "last_seen_at": last_seen_at,
                    "seen_since_post": seen_since_post,
                    "outbox": outbox_summary,
                }
            )

    return {
        "board": board["slug"],
        "message_id": msg_id,
        "seq": msg_seq,
        "type": str(row["type"]),
        "priority": str(row["priority"]) if "priority" in row.keys() else "normal",
        "silent": is_silent,
        "author_handle": str(row["author_handle"]),
        "thread_title": str(row["thread_title"]),
        "created_at": msg_created_at,
        "recipients": recipients,
    }
