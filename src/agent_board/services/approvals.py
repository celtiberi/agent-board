"""Domain service for the Human Decision Queue (A-n structured approvals)."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from agent_board.errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from agent_board.ids import dt_to_iso, new_ulid, utc_now, utc_now_iso
from agent_board.services.auth import record_audit, require_board_role
from agent_board.services.context import AppServices, AuthContext, system_context
from agent_board.services.idempotency import execute_idempotent
from agent_board.services.messages import post_message_in_tx
from agent_board.store import approvals as approvals_store
from agent_board.store import boards as boards_store
from agent_board.store import principals as principals_store

DEFAULT_APPROVAL_OPTIONS: tuple[dict[str, str], ...] = (
    {"id": "approve", "label": "Approve", "style": "primary"},
    {"id": "reject", "label": "Reject", "style": "danger"},
)

VALID_OPTION_STYLES = frozenset({"primary", "secondary", "danger"})
VALID_APPROVAL_PRIORITIES = frozenset({"normal", "urgent"})
VALID_APPROVAL_STATUSES = frozenset({"pending", "resolved", "cancelled", "expired"})

_OPTION_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_MAX_TITLE_CHARS = 140
_MAX_SUMMARY_BYTES = 4096
_MAX_COMMENT_BYTES = 4096
_MAX_OPTION_LABEL_CHARS = 60
_MIN_OPTIONS = 2
_MAX_OPTIONS = 6
_MAX_CONTEXT_REFS = 12
_MAX_CONTEXT_REF_CHARS = 200
_MIN_EXPIRES_HOURS = 1
_MAX_EXPIRES_HOURS = 720


def approval_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a hydrated approvals sqlite3.Row into its canonical API/UI dict."""
    return {
        "id": row["id"],
        "ref": f"A-{row['number']}",
        "board_id": row["board_id"],
        "board_slug": row["board_slug"],
        "board_name": row["board_name"],
        "number": int(row["number"]),
        "title": row["title"],
        "summary_md": row["summary_md"],
        "options": json.loads(row["options_json"]),
        "context_refs": json.loads(row["context_refs_json"]),
        "requested_by": row["requested_by"],
        "requested_by_handle": row["requested_by_handle"],
        "assigned_to": row["assigned_to"],
        "assigned_to_handle": row["assigned_to_handle"],
        "priority": row["priority"],
        "status": row["status"],
        "selected_option": row["selected_option"],
        "comment_md": row["comment_md"],
        "resolved_by": row["resolved_by"],
        "resolved_by_handle": row["resolved_by_handle"],
        "resolved_at": row["resolved_at"],
        "expires_at": row["expires_at"],
        "thread_id": row["thread_id"],
        "thread_title": row["thread_title"],
        "request_message_id": row["request_message_id"],
        "resolution_message_id": row["resolution_message_id"],
        "created_at": row["created_at"],
    }


def _validate_and_scrub_options(
    services: AppServices,
    options: Sequence[dict[str, Any]] | None,
) -> tuple[list[dict[str, str]], bool]:
    if options is None:
        return [dict(o) for o in DEFAULT_APPROVAL_OPTIONS], False
    if not isinstance(options, (list, tuple)):
        raise ValidationError("options must be a list of option objects")
    if len(options) < _MIN_OPTIONS or len(options) > _MAX_OPTIONS:
        raise ValidationError(f"options must contain between {_MIN_OPTIONS} and {_MAX_OPTIONS} items")

    cleaned: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    any_redacted = False

    for idx, item in enumerate(options):
        if not isinstance(item, dict):
            raise ValidationError(f"options[{idx}] must be an object with id and label")
        raw_id = item.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValidationError(f"options[{idx}].id is required")
        opt_id = raw_id.strip().lower()
        if not _OPTION_ID_RE.match(opt_id):
            raise ValidationError(
                f"options[{idx}].id '{raw_id}' must match [a-z0-9_-]{{1,32}}"
            )
        if opt_id in seen_ids:
            raise ValidationError(f"Duplicate option id '{opt_id}'")
        seen_ids.add(opt_id)

        raw_label = item.get("label")
        if not isinstance(raw_label, str) or not raw_label.strip():
            raise ValidationError(f"options[{idx}].label is required")
        trimmed_label = raw_label.strip()
        if len(trimmed_label) > _MAX_OPTION_LABEL_CHARS:
            raise ValidationError(
                f"options[{idx}].label exceeds {_MAX_OPTION_LABEL_CHARS} characters"
            )
        clean_label, label_changed = services.redactor.scrub_text(trimmed_label)
        any_redacted = any_redacted or label_changed

        raw_style = item.get("style")
        if raw_style is None or (isinstance(raw_style, str) and not raw_style.strip()):
            style = "secondary"
        elif isinstance(raw_style, str):
            style = raw_style.strip().lower()
            if style not in VALID_OPTION_STYLES:
                raise ValidationError(
                    f"options[{idx}].style must be one of primary, secondary, danger"
                )
        else:
            raise ValidationError(f"options[{idx}].style must be a string")

        cleaned.append({"id": opt_id, "label": clean_label, "style": style})

    return cleaned, any_redacted


def _validate_and_scrub_context_refs(
    services: AppServices,
    context_refs: Sequence[str] | None,
) -> tuple[list[str], bool]:
    if context_refs is None:
        return [], False
    if not isinstance(context_refs, (list, tuple)):
        raise ValidationError("context_refs must be a list of strings")
    if len(context_refs) > _MAX_CONTEXT_REFS:
        raise ValidationError(f"context_refs may contain at most {_MAX_CONTEXT_REFS} items")

    cleaned: list[str] = []
    any_redacted = False
    for idx, raw_ref in enumerate(context_refs):
        if not isinstance(raw_ref, str):
            raise ValidationError(f"context_refs[{idx}] must be a string")
        trimmed = raw_ref.strip()
        if not trimmed:
            raise ValidationError(f"context_refs[{idx}] must not be empty")
        if len(trimmed) > _MAX_CONTEXT_REF_CHARS:
            raise ValidationError(
                f"context_refs[{idx}] exceeds {_MAX_CONTEXT_REF_CHARS} characters"
            )
        scrubbed, changed = services.redactor.scrub_text(trimmed)
        any_redacted = any_redacted or changed
        cleaned.append(scrubbed)

    return cleaned, any_redacted


def _resolve_assignee(conn: sqlite3.Connection, assigned_to: str, *, board_id: str) -> sqlite3.Row:
    raw = (assigned_to or "").strip()
    if not raw:
        raise ValidationError("assigned_to is required")
    handle = raw.lstrip("@").lower()
    row = principals_store.get_principal_by_handle(conn, handle)
    if row is None:
        row = principals_store.get_principal_by_id(conn, raw)
    if row is None or row["kind"] == "system" or row["disabled_at"] is not None:
        raise NotFoundError(f"Assignee principal '{assigned_to}' not found", code="assignee_not_found")
    if not bool(row["is_server_owner"]):
        if boards_store.get_membership(conn, board_id, row["id"]) is None:
            raise NotFoundError(
                f"Assignee principal '{assigned_to}' not found on this board",
                code="assignee_not_found",
            )
    return row


def _principal_can_receive_on_board(conn: sqlite3.Connection, board_id: str, principal_id: str) -> bool:
    row = principals_store.get_principal_by_id(conn, principal_id)
    if row is None or row["kind"] == "system" or row["disabled_at"] is not None:
        return False
    if bool(row["is_server_owner"]):
        return True
    return boards_store.get_membership(conn, board_id, principal_id) is not None


def _resolve_approval_post_target(
    conn: sqlite3.Connection,
    *,
    board_id: str,
    anchor_thread_id: str,
    request_message_id: str,
    now_iso: str,
) -> tuple[str | None, str | None, str | None]:
    """Return (thread_id, thread_title, reply_to_id) for approval resolution/cancellation notes.

    Posts in the anchor thread when open; if the anchor thread was closed, falls back to
    an open 'general' thread (reopening 'general' if needed) and clears reply_to_id when
    switching threads so pending approvals are never permanently wedged.
    """
    anchor = boards_store.get_thread_by_id(conn, anchor_thread_id)
    if anchor is not None and anchor["board_id"] == board_id and anchor["closed_at"] is None:
        return anchor_thread_id, None, request_message_id

    open_general = boards_store.get_open_thread_by_title(conn, board_id, "general")
    if open_general is not None:
        return str(open_general["id"]), None, None

    closed_general = boards_store.get_thread_by_title(conn, board_id, "general")
    if closed_general is not None and closed_general["closed_at"] is not None:
        boards_store.set_thread_closed(conn, str(closed_general["id"]), None, updated_at=now_iso)
        same_thread = str(closed_general["id"]) == anchor_thread_id
        return str(closed_general["id"]), None, (request_message_id if same_thread else None)

    return None, "general", None


def _visible_board_ids_for_ctx(
    conn: sqlite3.Connection,
    ctx: AuthContext,
    *,
    include_archived: bool,
) -> list[str]:
    if ctx.auth_kind == "system":
        rows = boards_store.list_all_boards(conn)
        return [
            str(r["id"])
            for r in rows
            if (include_archived or r["archived_at"] is None) and ctx.allows_board(r["slug"])
        ]
    rows = boards_store.list_boards_for_principal(
        conn,
        ctx.principal_id,
        include_archived=include_archived,
        is_server_owner=ctx.is_server_owner,
    )
    visible: list[str] = []
    for r in rows:
        if not ctx.allows_board(r["slug"]):
            continue
        if ctx.effective_role(r["membership_role"]) is None:
            continue
        visible.append(str(r["id"]))
    return visible


def expire_due_approvals(
    services: AppServices,
    *,
    now_iso: str | None = None,
) -> list[dict[str, Any]]:
    """Expire all pending approvals whose expires_at <= now_iso and audit each transition."""
    ts = now_iso or utc_now_iso()
    with services.db.write_tx() as conn:
        expired_rows = approvals_store.expire_overdue_approvals(conn, ts)
        if not expired_rows:
            return []
        sys_ctx = system_context()
        for row in expired_rows:
            ref = f"A-{row['number']}"
            record_audit(
                conn,
                ctx=sys_ctx,
                action="approval.expired",
                ok=True,
                board_id=row["board_id"],
                target=ref,
                detail={
                    "assigned_to": row["assigned_to_handle"],
                    "requested_by": row["requested_by_handle"],
                    "expires_at": row["expires_at"],
                },
            )
        return [approval_row_to_dict(r) for r in expired_rows]


def _maybe_expire_overdue(services: AppServices) -> None:
    now_iso = utc_now_iso()
    if approvals_store.has_overdue_pending_approvals(services.db.read_conn(), now_iso):
        expire_due_approvals(services, now_iso=now_iso)


def request_approval(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    title: str,
    summary_md: str,
    assigned_to: str,
    options: Sequence[dict[str, Any]] | None = None,
    context_refs: Sequence[str] | None = None,
    priority: str = "normal",
    thread_id: str | None = None,
    thread_title: str | None = None,
    expires_in_hours: int | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Create a structured A-n approval request, post its anchor question, and publish SSE wake."""
    raw_title = (title or "").strip()
    if not raw_title:
        raise ValidationError("title is required")
    if len(raw_title) > _MAX_TITLE_CHARS:
        raise ValidationError(f"title must be <= {_MAX_TITLE_CHARS} characters")

    raw_summary = (summary_md or "").strip()
    if not raw_summary:
        raise ValidationError("summary_md is required")
    if len(raw_summary.encode("utf-8")) > _MAX_SUMMARY_BYTES:
        raise ValidationError(f"summary_md must be <= {_MAX_SUMMARY_BYTES} bytes")

    clean_priority = (priority or "normal").strip().lower()
    if clean_priority not in VALID_APPROVAL_PRIORITIES:
        raise ValidationError("priority must be 'normal' or 'urgent'")

    if expires_in_hours is not None:
        if isinstance(expires_in_hours, bool) or not isinstance(expires_in_hours, int):
            raise ValidationError("expires_in_hours must be an integer between 1 and 720")
        if expires_in_hours < _MIN_EXPIRES_HOURS or expires_in_hours > _MAX_EXPIRES_HOURS:
            raise ValidationError(
                f"expires_in_hours must be between {_MIN_EXPIRES_HOURS} and {_MAX_EXPIRES_HOURS}"
            )

    clean_title, title_changed = services.redactor.scrub_text(raw_title)
    clean_summary, summary_changed = services.redactor.scrub_text(raw_summary)
    clean_options, options_changed = _validate_and_scrub_options(services, options)
    clean_refs, refs_changed = _validate_and_scrub_context_refs(services, context_refs)

    clean_thread_title: str | None = None
    thread_changed = False
    if thread_title is not None and thread_title.strip():
        clean_thread_title, thread_changed = services.redactor.scrub_text(thread_title.strip())

    pre_redacted = title_changed or summary_changed or options_changed or refs_changed or thread_changed
    clean_thread_id = thread_id.strip() if thread_id and thread_id.strip() else None

    with services.db.write_tx() as conn:
        board, _ = require_board_role(conn, ctx, board_slug, "agent")
        assignee_row = _resolve_assignee(conn, assigned_to, board_id=board["id"])
        assignee_id = str(assignee_row["id"])
        assignee_handle = str(assignee_row["handle"])
        canonical_slug = str(board["slug"])

        def _do() -> dict[str, Any]:
            now = utc_now()
            now_iso = dt_to_iso(now)
            expires_at = (
                dt_to_iso(now + timedelta(hours=expires_in_hours))
                if expires_in_hours is not None
                else None
            )
            num = approvals_store.allocate_next_approval_num(conn, board["id"])
            ref = f"A-{num}"
            approval_id = new_ulid()

            option_summary = " / ".join(f"`{o['id']}` ({o['label']})" for o in clean_options)
            body_parts = [f"**[{ref}] {clean_title}**", "", clean_summary]
            if clean_refs:
                refs_lines = "\n".join(f"- {r}" for r in clean_refs)
                body_parts.extend(["", f"_Context:_\n{refs_lines}"])
            body_parts.extend(["", f"_Options:_ {option_summary}"])
            if expires_at is not None:
                body_parts.append(f"_Expires:_ {expires_at}")

            target_thread_title = (
                None
                if clean_thread_id
                else (clean_thread_title or f"{ref}: {clean_title}"[:200])
            )
            msg = post_message_in_tx(
                conn,
                services=services,
                ctx=ctx,
                board=board,
                msg_type="question",
                priority=clean_priority,
                body_md="\n".join(body_parts),
                thread_id=clean_thread_id,
                thread_title=target_thread_title,
                to=[assignee_handle],
                data={
                    "for": assignee_handle,
                    "approval_ref": ref,
                    "approval_id": approval_id,
                    "action": "requested",
                },
                pre_redacted=pre_redacted,
                now_iso=now_iso,
                pending_sse_events=[],
            )

            approvals_store.insert_approval(
                conn,
                approval_id=approval_id,
                board_id=board["id"],
                number=num,
                title=clean_title,
                summary_md=clean_summary,
                options_json=json.dumps(clean_options),
                context_refs_json=json.dumps(clean_refs),
                requested_by=ctx.principal_id,
                assigned_to=assignee_id,
                priority=clean_priority,
                expires_at=expires_at,
                thread_id=msg["thread_id"],
                request_message_id=msg["id"],
                created_at=now_iso,
            )
            record_audit(
                conn,
                ctx=ctx,
                action="approval.requested",
                ok=True,
                board_id=board["id"],
                target=ref,
                detail={
                    "assigned_to": assignee_handle,
                    "priority": clean_priority,
                    "expires_at": expires_at,
                },
            )
            row = approvals_store.get_approval_by_id(conn, approval_id)
            assert row is not None
            out = approval_row_to_dict(row)
            req_payload = {
                "event": "approval.requested",
                "board": out["board_slug"],
                "principal": out["assigned_to_handle"],
                "approval_id": out["id"],
                "approval_ref": out["ref"],
                "ref": out["ref"],
                "number": out["number"],
                "latest_seq": int(msg["seq"]),
                "requested_by": out["requested_by_handle"],
                "assigned_to": out["assigned_to_handle"],
                "priority": out["priority"],
                "urgent": out["priority"] == "urgent",
                "mentioned": True,
                "created_at": out["created_at"],
                "expires_at": out["expires_at"],
            }
            target_pid = str(out["assigned_to"])
            target_board = str(out["board_slug"])
            services.db.after_commit(
                lambda _pid=target_pid, _p=req_payload, _b=target_board: services.event_bus.publish(
                    _pid,
                    "approval.requested",
                    _p,
                    board=_b,
                )
            )
            return out

        res, _, _ = execute_idempotent(
            conn,
            ctx=ctx,
            key=idempotency_key,
            operation=f"approval.request:{canonical_slug}",
            request_payload={
                "title": clean_title,
                "summary_md": clean_summary,
                "assigned_to": assignee_handle,
                "options": clean_options,
                "context_refs": clean_refs,
                "priority": clean_priority,
                "thread_id": clean_thread_id,
                "thread_title": clean_thread_title,
                "expires_in_hours": expires_in_hours,
            },
            status_code=201,
            fn=_do,
        )

    return res


def list_approvals(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str | None = None,
    status: str = "pending",
    assigned_to: str | None = None,
    requested_by: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List approvals on one board or across all boards visible to ctx."""
    clean_status = (status or "pending").strip().lower()
    if clean_status not in ("all", *VALID_APPROVAL_STATUSES):
        raise ValidationError("status must be pending, resolved, cancelled, expired, or all")
    if limit < 1 or limit > 500:
        raise ValidationError("limit must be between 1 and 500")

    _maybe_expire_overdue(services)

    conn = services.db.read_conn()
    target_board_id: str | None = None
    visible_board_ids: list[str] | None = None
    if board_slug is not None and board_slug.strip():
        board, _ = require_board_role(conn, ctx, board_slug.strip().lower(), "readonly", allow_archived=True)
        target_board_id = str(board["id"])
    else:
        visible_board_ids = _visible_board_ids_for_ctx(
            conn,
            ctx,
            include_archived=(clean_status != "pending"),
        )
        if not visible_board_ids:
            return []

    assigned_to_id: str | None = None
    if assigned_to is not None and assigned_to.strip():
        tok = assigned_to.strip().lstrip("@").lower()
        if tok == "me":
            assigned_to_id = ctx.principal_id
        else:
            p = principals_store.get_principal_by_handle(conn, tok)
            if p is None:
                p = principals_store.get_principal_by_id(conn, assigned_to.strip())
            if p is None:
                return []
            assigned_to_id = str(p["id"])

    requested_by_id: str | None = None
    if requested_by is not None and requested_by.strip():
        tok = requested_by.strip().lstrip("@").lower()
        if tok == "me":
            requested_by_id = ctx.principal_id
        else:
            p = principals_store.get_principal_by_handle(conn, tok)
            if p is None:
                p = principals_store.get_principal_by_id(conn, requested_by.strip())
            if p is None:
                return []
            requested_by_id = str(p["id"])

    rows = approvals_store.list_approvals(
        conn,
        board_id=target_board_id,
        assigned_to=assigned_to_id,
        requested_by=requested_by_id,
        status=clean_status,
        visible_board_ids=visible_board_ids,
        limit=limit,
    )
    return [approval_row_to_dict(r) for r in rows]


def get_approval(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    ref: str,
) -> dict[str, Any]:
    """Fetch a single approval by A-n, number, or ULID on board_slug."""
    _maybe_expire_overdue(services)
    conn = services.db.read_conn()
    board, _ = require_board_role(conn, ctx, board_slug, "readonly", allow_archived=True)
    row = approvals_store.get_approval_by_ref(conn, board["id"], ref)
    if row is None:
        raise NotFoundError(f"Approval '{ref}' not found on board '{board_slug}'", code="approval_not_found")
    return approval_row_to_dict(row)


def count_pending_approvals(services: AppServices, ctx: AuthContext) -> int:
    """Count pending approvals currently assigned to ctx across visible active boards."""
    _maybe_expire_overdue(services)
    conn = services.db.read_conn()
    visible_ids = _visible_board_ids_for_ctx(conn, ctx, include_archived=False)
    return approvals_store.count_pending_for_principal(
        conn,
        ctx.principal_id,
        visible_board_ids=visible_ids,
    )


def resolve_approval(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    ref: str,
    option: str,
    comment_md: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Resolve a pending approval with one of its structured options and wake the requester."""
    raw_option = (option or "").strip()
    if not raw_option:
        raise ValidationError("option is required")
    opt_norm = raw_option.lower()

    clean_comment: str | None = None
    comment_changed = False
    if comment_md is not None and comment_md.strip():
        trimmed_comment = comment_md.strip()
        if len(trimmed_comment.encode("utf-8")) > _MAX_COMMENT_BYTES:
            raise ValidationError(f"comment_md must be <= {_MAX_COMMENT_BYTES} bytes")
        clean_comment, comment_changed = services.redactor.scrub_text(trimmed_comment)

    _maybe_expire_overdue(services)

    with services.db.write_tx() as conn:
        board, eff_role = require_board_role(conn, ctx, board_slug, "agent")
        initial_row = approvals_store.get_approval_by_ref(conn, board["id"], ref)
        if initial_row is None:
            raise NotFoundError(f"Approval '{ref}' not found on board '{board_slug}'", code="approval_not_found")

        can_resolve = (
            ctx.has_server_owner_privilege
            or eff_role == "owner"
            or ctx.principal_id == initial_row["assigned_to"]
        )
        if not can_resolve:
            raise PermissionDeniedError(
                "Only the assigned principal or a board owner may resolve this approval",
                code="approval_resolve_forbidden",
            )

        approval_id = str(initial_row["id"])
        canonical_slug = str(board["slug"])

        def _do() -> dict[str, Any]:
            row = approvals_store.get_approval_by_id(conn, approval_id)
            assert row is not None
            label_ref = f"A-{row['number']}"
            now_iso = utc_now_iso()

            if row["status"] != "pending":
                raise ConflictError(
                    f"Approval {label_ref} is already '{row['status']}'",
                    code="approval_already_closed",
                )
            if row["expires_at"] is not None and row["expires_at"] <= now_iso:
                raise ConflictError(
                    f"Approval {label_ref} has expired",
                    code="approval_already_closed",
                )

            options_list = json.loads(row["options_json"])
            matched = next(
                (o for o in options_list if str(o["id"]).lower() == opt_norm),
                None,
            )
            if matched is None:
                valid_ids = ", ".join(str(o["id"]) for o in options_list)
                raise ValidationError(
                    f"Invalid option '{raw_option}' for {label_ref}; valid options: {valid_ids}",
                    code="invalid_approval_option",
                )
            selected_id = str(matched["id"])
            selected_label = str(matched["label"])

            body_parts = [f"**[{label_ref}] Resolved: {selected_label} (`{selected_id}`)** — {row['title']}"]
            if clean_comment:
                body_parts.extend(["", clean_comment])
            body_parts.append(f"\n_Resolved by @{ctx.handle}_")

            wake_to = (
                [str(row["requested_by_handle"])]
                if _principal_can_receive_on_board(conn, board["id"], str(row["requested_by"]))
                else []
            )
            target_thread_id, target_thread_title, target_reply_to_id = _resolve_approval_post_target(
                conn,
                board_id=str(board["id"]),
                anchor_thread_id=str(row["thread_id"]),
                request_message_id=str(row["request_message_id"]),
                now_iso=now_iso,
            )
            msg = post_message_in_tx(
                conn,
                services=services,
                ctx=ctx,
                board=board,
                thread_id=target_thread_id,
                thread_title=target_thread_title,
                msg_type="status",
                priority=str(row["priority"]),
                body_md="\n".join(body_parts),
                to=wake_to,
                data={
                    "target_message_id": str(row["request_message_id"]),
                    "state": "resolved",
                    "approval_ref": label_ref,
                    "approval_id": approval_id,
                    "selected_option": selected_id,
                    "action": "resolved",
                },
                reply_to_id=target_reply_to_id,
                pre_redacted=comment_changed,
                now_iso=now_iso,
                pending_sse_events=[],
            )

            changed = approvals_store.resolve_approval_row(
                conn,
                approval_id=approval_id,
                selected_option=selected_id,
                comment_md=clean_comment,
                resolved_by=ctx.principal_id,
                resolved_at=now_iso,
                resolution_message_id=msg["id"],
            )
            if changed != 1:
                raise ConflictError(
                    f"Approval {label_ref} is already closed",
                    code="approval_already_closed",
                )

            record_audit(
                conn,
                ctx=ctx,
                action="approval.resolved",
                ok=True,
                board_id=board["id"],
                target=label_ref,
                detail={
                    "selected_option": selected_id,
                    "requested_by": row["requested_by_handle"],
                },
            )
            updated = approvals_store.get_approval_by_id(conn, approval_id)
            assert updated is not None
            out = approval_row_to_dict(updated)
            if wake_to:
                res_payload = {
                    "event": "approval.resolved",
                    "board": out["board_slug"],
                    "principal": out["requested_by_handle"],
                    "approval_id": out["id"],
                    "approval_ref": out["ref"],
                    "ref": out["ref"],
                    "number": out["number"],
                    "latest_seq": int(msg["seq"]),
                    "selected_option": out["selected_option"],
                    "resolved_by": ctx.handle,
                    "status": out["status"],
                    "mentioned": True,
                    "urgent": out["priority"] == "urgent",
                }
                req_pid = str(out["requested_by"])
                res_board = str(out["board_slug"])
                services.db.after_commit(
                    lambda _pid=req_pid, _p=res_payload, _b=res_board: services.event_bus.publish(
                        _pid,
                        "approval.resolved",
                        _p,
                        board=_b,
                    )
                )
            return out

        res, _, _ = execute_idempotent(
            conn,
            ctx=ctx,
            key=idempotency_key,
            operation=f"approval.resolve:{canonical_slug}:{approval_id}",
            request_payload={"option": opt_norm, "comment_md": clean_comment},
            status_code=200,
            fn=_do,
        )

    return res


def cancel_approval(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str,
    ref: str,
    reason: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Cancel a pending approval with a silent closure note in the anchor thread."""
    clean_reason: str | None = None
    reason_changed = False
    if reason is not None and reason.strip():
        trimmed_reason = reason.strip()
        if len(trimmed_reason.encode("utf-8")) > _MAX_COMMENT_BYTES:
            raise ValidationError(f"reason must be <= {_MAX_COMMENT_BYTES} bytes")
        clean_reason, reason_changed = services.redactor.scrub_text(trimmed_reason)

    _maybe_expire_overdue(services)

    with services.db.write_tx() as conn:
        board, eff_role = require_board_role(conn, ctx, board_slug, "agent")
        initial_row = approvals_store.get_approval_by_ref(conn, board["id"], ref)
        if initial_row is None:
            raise NotFoundError(f"Approval '{ref}' not found on board '{board_slug}'", code="approval_not_found")

        can_cancel = (
            ctx.has_server_owner_privilege
            or eff_role == "owner"
            or ctx.principal_id in (initial_row["requested_by"], initial_row["assigned_to"])
        )
        if not can_cancel:
            raise PermissionDeniedError(
                "Only the requester, assignee, or a board owner may cancel this approval",
                code="approval_cancel_forbidden",
            )

        approval_id = str(initial_row["id"])
        canonical_slug = str(board["slug"])

        def _do() -> dict[str, Any]:
            row = approvals_store.get_approval_by_id(conn, approval_id)
            assert row is not None
            label_ref = f"A-{row['number']}"
            now_iso = utc_now_iso()

            if row["status"] != "pending":
                raise ConflictError(
                    f"Approval {label_ref} is already '{row['status']}'",
                    code="approval_already_closed",
                )
            if row["expires_at"] is not None and row["expires_at"] <= now_iso:
                raise ConflictError(
                    f"Approval {label_ref} has expired",
                    code="approval_already_closed",
                )

            body_parts = [f"**[{label_ref}] Cancelled** — {row['title']}"]
            if clean_reason:
                body_parts.extend(["", f"_Reason:_ {clean_reason}"])
            body_parts.append(f"\n_Cancelled by @{ctx.handle}_")

            target_thread_id, target_thread_title, target_reply_to_id = _resolve_approval_post_target(
                conn,
                board_id=str(board["id"]),
                anchor_thread_id=str(row["thread_id"]),
                request_message_id=str(row["request_message_id"]),
                now_iso=now_iso,
            )
            msg = post_message_in_tx(
                conn,
                services=services,
                ctx=ctx,
                board=board,
                thread_id=target_thread_id,
                thread_title=target_thread_title,
                msg_type="status",
                priority="normal",
                body_md="\n".join(body_parts),
                to=[],
                data={
                    "target_message_id": str(row["request_message_id"]),
                    "state": "cancelled",
                    "approval_ref": label_ref,
                    "approval_id": approval_id,
                    "action": "cancelled",
                },
                reply_to_id=target_reply_to_id,
                suppress_wake=True,
                pre_redacted=reason_changed,
                now_iso=now_iso,
            )

            changed = approvals_store.cancel_approval_row(
                conn,
                approval_id=approval_id,
                comment_md=clean_reason,
                resolved_by=ctx.principal_id,
                resolved_at=now_iso,
                resolution_message_id=msg["id"],
            )
            if changed != 1:
                raise ConflictError(
                    f"Approval {label_ref} is already closed",
                    code="approval_already_closed",
                )

            record_audit(
                conn,
                ctx=ctx,
                action="approval.cancelled",
                ok=True,
                board_id=board["id"],
                target=label_ref,
                detail={"reason": clean_reason},
            )
            updated = approvals_store.get_approval_by_id(conn, approval_id)
            assert updated is not None
            return approval_row_to_dict(updated)

        res, _, _ = execute_idempotent(
            conn,
            ctx=ctx,
            key=idempotency_key,
            operation=f"approval.cancel:{canonical_slug}:{approval_id}",
            request_payload={"reason": clean_reason},
            status_code=200,
            fn=_do,
        )
        return res
