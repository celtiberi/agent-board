"""Actionable cross-board inbox service with categorization, body caps, and pending approvals."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from agent_board.errors import ValidationError
from agent_board.ids import BROADCAST_MENTIONS, utc_now_iso
from agent_board.services.auth import require_board_role
from agent_board.services.context import AppServices, AuthContext
from agent_board.services.messages import _MENTION_RE, _strip_markdown_code, truncate_body_utf8
from agent_board.store import boards as boards_store
from agent_board.store import delivery as delivery_store
from agent_board.store import messages as messages_store

_ACTIONABLE_UNADDRESSED_TYPES = frozenset({"task", "question", "issue"})


def _visible_active_boards(
    conn: sqlite3.Connection,
    ctx: AuthContext,
    *,
    board_slug: str | None,
) -> list[tuple[sqlite3.Row, int]]:
    if board_slug is not None and board_slug.strip():
        clean_slug = board_slug.strip().lower()
        board, _ = require_board_role(conn, ctx, clean_slug, "readonly", allow_archived=False)
        read_seq = delivery_store.get_cursor(conn, ctx.principal_id, board["id"])
        return [(board, read_seq)]

    rows = boards_store.list_boards_for_principal(
        conn,
        ctx.principal_id,
        include_archived=False,
        is_server_owner=ctx.is_server_owner,
    )
    visible: list[tuple[sqlite3.Row, int]] = []
    for row in rows:
        if not ctx.allows_board(row["slug"]):
            continue
        if ctx.effective_role(row["membership_role"]) is None:
            continue
        visible.append((row, int(row["read_seq"])))
    return visible


def get_inbox(
    services: AppServices,
    ctx: AuthContext,
    *,
    board_slug: str | None = None,
    include_cc: bool = False,
    include_fyi: bool = False,
    max_body_bytes: int = 1200,
    limit: int = 50,
) -> dict[str, Any]:
    """Return categorized unread items, board counts, brief versions, and pending approvals across active boards."""
    if limit < 1 or limit > 200:
        raise ValidationError("limit must be between 1 and 200")
    if max_body_bytes < 100 or max_body_bytes > 65536:
        raise ValidationError("max_body_bytes must be between 100 and 65536")

    caller_handle = ctx.handle.lower()
    is_non_human = ctx.kind != "human"
    clean_board_filter = board_slug.strip().lower() if (board_slug and board_slug.strip()) else None

    with services.db.read_snapshot() as conn:
        boards_list = _visible_active_boards(conn, ctx, board_slug=clean_board_filter)

        brief_versions: dict[str, dict[str, int]] = {}
        counts_by_board: dict[str, dict[str, int]] = {}
        raw_unread_rows: list[sqlite3.Row] = []

        for board, read_seq in boards_list:
            slug = str(board["slug"])
            b_keys = set(board.keys())
            brief_versions[slug] = {
                "purpose_version": int(board["purpose_version"]) if "purpose_version" in b_keys else 1,
                "roster_version": int(board["roster_version"]) if "roster_version" in b_keys else 1,
            }
            counts_by_board[slug] = {
                "read_seq": read_seq,
                "latest_seq": max(0, int(board["next_seq"]) - 1),
                "direct": 0,
                "cc": 0,
                "fyi": 0,
                "total_unread": 0,
            }
            rows = conn.execute(
                """
                SELECT m.*, p.handle AS author_handle, b.slug AS board_slug,
                       t.title AS thread_title, t.state AS thread_state,
                       op.handle AS thread_owner_handle
                FROM messages m
                JOIN principals p ON p.id = m.author_id
                JOIN boards b ON b.id = m.board_id
                JOIN threads t ON t.id = m.thread_id
                LEFT JOIN principals op ON op.id = t.owner_id
                WHERE m.board_id = ?
                  AND m.seq > ?
                  AND m.author_id != ?
                  AND m.redacted_at IS NULL
                  AND m.silent = 0
                  AND NOT EXISTS (SELECT 1 FROM messages m2 WHERE m2.supersedes_id = m.id)
                ORDER BY m.seq ASC
                """,
                (board["id"], read_seq, ctx.principal_id),
            ).fetchall()
            raw_unread_rows.extend(rows)

        msg_ids = [str(r["id"]) for r in raw_unread_rows]
        to_map, cc_map = messages_store.get_recipients_for_messages(conn, msg_ids)
        attachments_map = messages_store.get_attachments_for_messages(conn, msg_ids)

        direct_all: list[dict[str, Any]] = []
        cc_all: list[dict[str, Any]] = []
        fyi_all: list[dict[str, Any]] = []

        for row in raw_unread_rows:
            mid = str(row["id"])
            slug = str(row["board_slug"])
            to_handles = to_map.get(mid, [])
            cc_handles = cc_map.get(mid, [])
            to_lower = {h.lower() for h in to_handles}
            cc_lower = {h.lower() for h in cc_handles}

            priority = str(row["priority"] or "normal")
            msg_type = str(row["type"])
            raw_body = str(row["body_md"])

            is_urgent = priority == "urgent"
            caller_in_to = caller_handle in to_lower
            caller_in_cc = caller_handle in cc_lower
            is_unaddressed_broadcast = (not to_handles) and bool(
                set(_MENTION_RE.findall(_strip_markdown_code(raw_body).lower())) & BROADCAST_MENTIONS
            )
            is_unaddressed_actionable = (
                is_non_human and (not to_handles) and (msg_type in _ACTIONABLE_UNADDRESSED_TYPES)
            )

            if caller_in_to or is_urgent or is_unaddressed_broadcast or is_unaddressed_actionable:
                category = "direct"
            elif caller_in_cc:
                category = "cc"
            else:
                category = "fyi"

            board_counts = counts_by_board[slug]
            board_counts[category] += 1
            board_counts["total_unread"] += 1

            if (category == "cc" and not include_cc) or (category == "fyi" and not include_fyi):
                continue

            body_text, body_bytes, truncated = truncate_body_utf8(raw_body, max_body_bytes)
            atts = attachments_map.get(mid, [])
            item = {
                "id": mid,
                "board_slug": slug,
                "thread_id": str(row["thread_id"]),
                "thread_title": str(row["thread_title"]),
                "thread_state": str(row["thread_state"] or "open"),
                "thread_owner_handle": row["thread_owner_handle"],
                "seq": int(row["seq"]),
                "author_handle": str(row["author_handle"]),
                "type": msg_type,
                "priority": priority,
                "category": category,
                "body_md": body_text,
                "body_bytes": body_bytes,
                "truncated": truncated,
                "to": to_handles,
                "cc": cc_handles,
                "attachment_ids": [str(a["id"]) for a in atts],
                "reply_to_id": row["reply_to_id"],
                "created_at": str(row["created_at"]),
            }
            if category == "direct":
                direct_all.append(item)
            elif category == "cc":
                cc_all.append(item)
            else:
                fyi_all.append(item)

        pending_approvals_for_you: list[dict[str, Any]] = []
        visible_board_ids = [str(b["id"]) for b, _ in boards_list]
        if visible_board_ids:
            now_iso = utc_now_iso()
            placeholders = ",".join("?" for _ in visible_board_ids)
            approval_rows = conn.execute(
                f"""
                SELECT a.id, a.board_id, b.slug AS board_slug, a.number, a.title,
                       a.summary_md, a.options_json, a.priority, a.thread_id,
                       a.request_message_id, a.created_at, a.expires_at,
                       p.handle AS requested_by_handle
                FROM approvals a
                JOIN boards b ON b.id = a.board_id
                JOIN principals p ON p.id = a.requested_by
                WHERE a.assigned_to = ?
                  AND a.status = 'pending'
                  AND (a.expires_at IS NULL OR a.expires_at > ?)
                  AND a.board_id IN ({placeholders})
                ORDER BY CASE WHEN a.priority = 'urgent' THEN 0 ELSE 1 END, a.created_at ASC
                LIMIT 50
                """,
                [ctx.principal_id, now_iso, *visible_board_ids],
            ).fetchall()
            for ar in approval_rows:
                summary_text, summary_bytes, summary_truncated = truncate_body_utf8(
                    str(ar["summary_md"]), max_body_bytes
                )
                pending_approvals_for_you.append(
                    {
                        "id": str(ar["id"]),
                        "ref": f"A-{ar['number']}",
                        "number": int(ar["number"]),
                        "board_slug": str(ar["board_slug"]),
                        "title": str(ar["title"]),
                        "summary_md": summary_text,
                        "summary_bytes": summary_bytes,
                        "truncated": summary_truncated,
                        "options": json.loads(ar["options_json"]),
                        "priority": str(ar["priority"]),
                        "requested_by_handle": str(ar["requested_by_handle"]),
                        "thread_id": str(ar["thread_id"]),
                        "request_message_id": str(ar["request_message_id"]),
                        "created_at": str(ar["created_at"]),
                        "expires_at": ar["expires_at"],
                    }
                )

    # Order urgent first, then chronological within each category; enforce total limit prioritizing direct > cc > fyi
    def _sort_key(it: dict[str, Any]) -> tuple[int, str, int]:
        return (0 if it["priority"] == "urgent" else 1, it["created_at"], it["seq"])

    direct_all.sort(key=_sort_key)
    cc_all.sort(key=_sort_key)
    fyi_all.sort(key=_sort_key)

    total_selected = len(direct_all) + len(cc_all) + len(fyi_all)
    has_more = total_selected > limit

    remaining = limit
    direct_page = direct_all[:remaining]
    remaining -= len(direct_page)
    cc_page = cc_all[:remaining] if remaining > 0 else []
    remaining -= len(cc_page)
    fyi_page = fyi_all[:remaining] if remaining > 0 else []

    total_direct = sum(c["direct"] for c in counts_by_board.values())
    total_cc = sum(c["cc"] for c in counts_by_board.values())
    total_fyi = sum(c["fyi"] for c in counts_by_board.values())

    return {
        "principal": ctx.handle,
        "board": clean_board_filter,
        "direct": direct_page,
        "cc": cc_page,
        "fyi": fyi_page,
        "has_more": has_more,
        "counts": {
            "direct": total_direct,
            "cc": total_cc,
            "fyi": total_fyi,
            "total_unread": total_direct + total_cc + total_fyi,
            "pending_approvals": len(pending_approvals_for_you),
        },
        "counts_by_board": counts_by_board,
        "brief_versions": brief_versions,
        "pending_approvals_for_you": pending_approvals_for_you,
    }
