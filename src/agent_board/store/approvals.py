"""SQL helpers for the Human Decision Queue (A-n structured approvals)."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable

from agent_board.ids import utc_now_iso

_APPROVAL_REF_RE = re.compile(r"^[Aa]-(\d+)$")

_HYDRATED_SELECT = """
SELECT a.*,
       b.slug AS board_slug,
       b.name AS board_name,
       req.handle AS requested_by_handle,
       asg.handle AS assigned_to_handle,
       res.handle AS resolved_by_handle,
       t.title AS thread_title
FROM approvals a
JOIN boards b ON b.id = a.board_id
JOIN principals req ON req.id = a.requested_by
JOIN principals asg ON asg.id = a.assigned_to
LEFT JOIN principals res ON res.id = a.resolved_by
JOIN threads t ON t.id = a.thread_id
"""


def parse_approval_ref(ref: str) -> tuple[str, int | str]:
    """Parse 'A-12', 'a-12', '12', or ULID into ('number', 12) or ('id', ulid)."""
    trimmed = ref.strip()
    match = _APPROVAL_REF_RE.match(trimmed)
    if match:
        return ("number", int(match.group(1)))
    if trimmed.isdigit():
        return ("number", int(trimmed))
    return ("id", trimmed)


def allocate_next_approval_num(conn: sqlite3.Connection, board_id: str) -> int:
    """Atomically increment and return the previous boards.next_approval_num inside caller's write_tx."""
    row = conn.execute(
        """
        UPDATE boards
        SET next_approval_num = next_approval_num + 1
        WHERE id = ?
        RETURNING next_approval_num - 1 AS num
        """,
        (board_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"Board {board_id} disappeared during approval allocation")
    return int(row["num"])


def insert_approval(
    conn: sqlite3.Connection,
    *,
    approval_id: str,
    board_id: str,
    number: int,
    title: str,
    summary_md: str,
    options_json: str,
    context_refs_json: str,
    requested_by: str,
    assigned_to: str,
    priority: str,
    expires_at: str | None,
    thread_id: str,
    request_message_id: str,
    created_at: str,
) -> None:
    """Insert a new pending approval row."""
    conn.execute(
        """
        INSERT INTO approvals (
            id, board_id, number, title, summary_md, options_json,
            context_refs_json, requested_by, assigned_to, priority, status,
            selected_option, comment_md, resolved_by, resolved_at, expires_at,
            thread_id, request_message_id, resolution_message_id, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, NULL, NULL, ?, ?, ?, NULL, ?)
        """,
        (
            approval_id,
            board_id,
            number,
            title,
            summary_md,
            options_json,
            context_refs_json,
            requested_by,
            assigned_to,
            priority,
            expires_at,
            thread_id,
            request_message_id,
            created_at,
        ),
    )


def get_approval_by_id(conn: sqlite3.Connection, approval_id: str) -> sqlite3.Row | None:
    """Fetch a hydrated approval row by primary ULID."""
    return conn.execute(
        f"{_HYDRATED_SELECT} WHERE a.id = ?",
        (approval_id,),
    ).fetchone()


def get_approval_by_ref(conn: sqlite3.Connection, board_id: str, ref: str) -> sqlite3.Row | None:
    """Fetch a hydrated approval row by 'A-12', 'a-12', '12', or ULID scoped to board_id."""
    ref_kind, ref_val = parse_approval_ref(ref)
    where_col = "a.number = ?" if ref_kind == "number" else "a.id = ?"
    return conn.execute(
        f"{_HYDRATED_SELECT} WHERE a.board_id = ? AND {where_col}",
        (board_id, ref_val),
    ).fetchone()


def list_approvals(
    conn: sqlite3.Connection,
    *,
    board_id: str | None = None,
    assigned_to: str | None = None,
    requested_by: str | None = None,
    status: str | None = None,
    visible_board_ids: Iterable[str] | None = None,
    limit: int = 100,
) -> list[sqlite3.Row]:
    """List hydrated approvals with optional cross-board visibility and principal/status filters."""
    clauses: list[str] = ["1 = 1"]
    params: list[object] = []

    if visible_board_ids is not None:
        board_ids = list(dict.fromkeys(visible_board_ids))
        if not board_ids:
            return []
        placeholders = ", ".join("?" for _ in board_ids)
        clauses.append(f"a.board_id IN ({placeholders})")
        params.extend(board_ids)

    if board_id is not None:
        clauses.append("a.board_id = ?")
        params.append(board_id)

    if assigned_to is not None:
        clauses.append("a.assigned_to = ?")
        params.append(assigned_to)

    if requested_by is not None:
        clauses.append("a.requested_by = ?")
        params.append(requested_by)

    if status is not None and status != "all":
        clauses.append("a.status = ?")
        params.append(status)

    where_sql = " AND ".join(clauses)
    params.append(limit)
    return conn.execute(
        f"""
        {_HYDRATED_SELECT}
        WHERE {where_sql}
        ORDER BY
            CASE a.status WHEN 'pending' THEN 0 ELSE 1 END ASC,
            CASE a.priority WHEN 'urgent' THEN 0 ELSE 1 END ASC,
            CASE WHEN a.status = 'pending' THEN a.created_at ELSE '' END ASC,
            COALESCE(a.resolved_at, a.created_at) DESC,
            a.number DESC
        LIMIT ?
        """,
        params,
    ).fetchall()


def resolve_approval_row(
    conn: sqlite3.Connection,
    *,
    approval_id: str,
    selected_option: str,
    comment_md: str | None,
    resolved_by: str,
    resolved_at: str,
    resolution_message_id: str,
) -> int:
    """Atomically transition a pending approval to resolved; returns affected rowcount."""
    cur = conn.execute(
        """
        UPDATE approvals
        SET status = 'resolved',
            selected_option = ?,
            comment_md = ?,
            resolved_by = ?,
            resolved_at = ?,
            resolution_message_id = ?
        WHERE id = ? AND status = 'pending'
        """,
        (selected_option, comment_md, resolved_by, resolved_at, resolution_message_id, approval_id),
    )
    return cur.rowcount


def cancel_approval_row(
    conn: sqlite3.Connection,
    *,
    approval_id: str,
    comment_md: str | None,
    resolved_by: str,
    resolved_at: str,
    resolution_message_id: str,
) -> int:
    """Atomically transition a pending approval to cancelled; returns affected rowcount."""
    cur = conn.execute(
        """
        UPDATE approvals
        SET status = 'cancelled',
            comment_md = ?,
            resolved_by = ?,
            resolved_at = ?,
            resolution_message_id = ?
        WHERE id = ? AND status = 'pending'
        """,
        (comment_md, resolved_by, resolved_at, resolution_message_id, approval_id),
    )
    return cur.rowcount


def has_overdue_pending_approvals(conn: sqlite3.Connection, now_iso: str) -> bool:
    """Return True if at least one pending approval has passed its expires_at deadline."""
    row = conn.execute(
        """
        SELECT 1
        FROM approvals
        WHERE status = 'pending'
          AND expires_at IS NOT NULL
          AND expires_at <= ?
        LIMIT 1
        """,
        (now_iso,),
    ).fetchone()
    return row is not None


def expire_overdue_approvals(conn: sqlite3.Connection, now_iso: str) -> list[sqlite3.Row]:
    """Expire overdue pending approvals and return their hydrated rows."""
    due_rows = conn.execute(
        """
        SELECT id
        FROM approvals
        WHERE status = 'pending'
          AND expires_at IS NOT NULL
          AND expires_at <= ?
        ORDER BY expires_at ASC, created_at ASC
        """,
        (now_iso,),
    ).fetchall()
    if not due_rows:
        return []
    due_ids = [str(r["id"]) for r in due_rows]
    placeholders = ", ".join("?" for _ in due_ids)
    conn.execute(
        f"""
        UPDATE approvals
        SET status = 'expired',
            resolved_at = ?
        WHERE status = 'pending'
          AND id IN ({placeholders})
        """,
        [now_iso, *due_ids],
    )
    return conn.execute(
        f"{_HYDRATED_SELECT} WHERE a.id IN ({placeholders}) ORDER BY a.expires_at ASC, a.number ASC",
        due_ids,
    ).fetchall()


def count_pending_for_principal(
    conn: sqlite3.Connection,
    principal_id: str,
    *,
    visible_board_ids: Iterable[str] | None = None,
    now_iso: str | None = None,
) -> int:
    """Count active-board unexpired pending approvals currently assigned to principal_id."""
    ref_iso = now_iso or utc_now_iso()
    clauses = [
        "a.assigned_to = ?",
        "a.status = 'pending'",
        "b.archived_at IS NULL",
        "(a.expires_at IS NULL OR a.expires_at > ?)",
    ]
    params: list[object] = [principal_id, ref_iso]
    if visible_board_ids is not None:
        board_ids = list(dict.fromkeys(visible_board_ids))
        if not board_ids:
            return 0
        placeholders = ", ".join("?" for _ in board_ids)
        clauses.append(f"a.board_id IN ({placeholders})")
        params.extend(board_ids)
    where_sql = " AND ".join(clauses)
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS cnt
        FROM approvals a
        JOIN boards b ON b.id = a.board_id
        WHERE {where_sql}
        """,
        params,
    ).fetchone()
    return int(row["cnt"]) if row is not None else 0
