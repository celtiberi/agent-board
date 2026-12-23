"""SQL helpers for principal X25519 public keys and one-time E2E-encrypted Secret Drops."""

from __future__ import annotations

import sqlite3
from typing import Any

from agent_board.ids import iso_to_dt

_DELETE_BATCH_SIZE = 500


def set_principal_public_key(
    conn: sqlite3.Connection,
    principal_id: str,
    public_key_x25519: str,
    updated_at: str,
) -> None:
    """Store or rotate a principal's X25519 public key."""
    conn.execute(
        """
        UPDATE principals
        SET public_key_x25519 = ?, public_key_updated_at = ?
        WHERE id = ?
        """,
        (public_key_x25519, updated_at, principal_id),
    )


def get_principal_public_key_by_handle(conn: sqlite3.Connection, handle: str) -> sqlite3.Row | None:
    """Fetch a principal's X25519 public key metadata by handle."""
    return conn.execute(
        """
        SELECT id, handle, kind, public_key_x25519, public_key_updated_at, disabled_at
        FROM principals
        WHERE handle = ?
        """,
        (handle,),
    ).fetchone()


def count_active_drops_for_sender(conn: sqlite3.Connection, sender_id: str, *, now_iso: str) -> int:
    """Count unexpired secret drops currently pending from sender_id."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM secret_drops
        WHERE sender_id = ? AND expires_at > ?
        """,
        (sender_id, now_iso),
    ).fetchone()
    return int(row["cnt"]) if row is not None else 0


def insert_drop(
    conn: sqlite3.Connection,
    *,
    drop_id: str,
    sender_id: str,
    recipient_id: str,
    board_id: str | None,
    label: str,
    ephemeral_pubkey: str,
    nonce_b64: str,
    ciphertext_b64: str,
    size_bytes: int,
    expires_at: str,
    created_at: str,
) -> sqlite3.Row:
    """Insert a new encrypted secret drop and return its metadata row (without ciphertext)."""
    conn.execute(
        """
        INSERT INTO secret_drops (
            id, sender_id, recipient_id, board_id, label,
            ephemeral_pubkey, nonce_b64, ciphertext_b64,
            size_bytes, expires_at, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            drop_id,
            sender_id,
            recipient_id,
            board_id,
            label,
            ephemeral_pubkey,
            nonce_b64,
            ciphertext_b64,
            size_bytes,
            expires_at,
            created_at,
        ),
    )
    row = get_drop_meta_by_id(conn, drop_id)
    assert row is not None
    return row


def get_drop_meta_by_id(conn: sqlite3.Connection, drop_id: str) -> sqlite3.Row | None:
    """Fetch metadata for one secret drop (with sender/recipient handles, never ciphertext)."""
    return conn.execute(
        """
        SELECT d.id, d.sender_id, s.handle AS sender_handle,
               d.recipient_id, r.handle AS recipient_handle,
               d.board_id, b.slug AS board_slug,
               d.label, d.size_bytes, d.expires_at, d.created_at
        FROM secret_drops d
        JOIN principals s ON s.id = d.sender_id
        JOIN principals r ON r.id = d.recipient_id
        LEFT JOIN boards b ON b.id = d.board_id
        WHERE d.id = ?
        """,
        (drop_id,),
    ).fetchone()


def claim_and_delete_drop(conn: sqlite3.Connection, drop_id: str, *, now_iso: str) -> sqlite3.Row | None:
    """Atomically fetch and unconditionally delete a secret drop inside caller's write_tx().

    Returns None if the drop does not exist or has already expired (expired rows are still deleted).
    """
    row = conn.execute(
        """
        SELECT d.id, d.sender_id, s.handle AS sender_handle,
               d.recipient_id, r.handle AS recipient_handle,
               d.board_id, b.slug AS board_slug,
               d.label, d.ephemeral_pubkey, d.nonce_b64, d.ciphertext_b64,
               d.size_bytes, d.expires_at, d.created_at
        FROM secret_drops d
        JOIN principals s ON s.id = d.sender_id
        JOIN principals r ON r.id = d.recipient_id
        LEFT JOIN boards b ON b.id = d.board_id
        WHERE d.id = ?
        """,
        (drop_id,),
    ).fetchone()
    if row is None:
        return None
    conn.execute("DELETE FROM secret_drops WHERE id = ?", (drop_id,))
    if iso_to_dt(str(row["expires_at"])) <= iso_to_dt(now_iso):
        return None
    return row


def list_pending_drops_for_recipient(
    conn: sqlite3.Connection,
    recipient_id: str,
    *,
    now_iso: str,
) -> list[sqlite3.Row]:
    """List unexpired incoming secret drops for recipient_id (metadata ONLY, never ciphertext)."""
    return conn.execute(
        """
        SELECT d.id, s.handle AS sender_handle, b.slug AS board_slug,
               d.label, d.size_bytes, d.expires_at, d.created_at
        FROM secret_drops d
        JOIN principals s ON s.id = d.sender_id
        LEFT JOIN boards b ON b.id = d.board_id
        WHERE d.recipient_id = ? AND d.expires_at > ?
        ORDER BY d.created_at DESC, d.id DESC
        """,
        (recipient_id, now_iso),
    ).fetchall()


def purge_expired_drops(conn: sqlite3.Connection, now_iso: str) -> list[dict[str, Any]]:
    """Delete all expired secret drops and return metadata-only dicts for audit logging."""
    rows = conn.execute(
        """
        SELECT d.id, d.sender_id, s.handle AS sender_handle,
               d.recipient_id, r.handle AS recipient_handle,
               d.board_id, b.slug AS board_slug,
               d.label, d.size_bytes, d.expires_at, d.created_at
        FROM secret_drops d
        JOIN principals s ON s.id = d.sender_id
        JOIN principals r ON r.id = d.recipient_id
        LEFT JOIN boards b ON b.id = d.board_id
        WHERE d.expires_at <= ?
        ORDER BY d.expires_at ASC, d.id ASC
        """,
        (now_iso,),
    ).fetchall()
    if not rows:
        return []

    ids = [str(r["id"]) for r in rows]
    for offset in range(0, len(ids), _DELETE_BATCH_SIZE):
        batch = ids[offset : offset + _DELETE_BATCH_SIZE]
        placeholders = ",".join("?" for _ in batch)
        conn.execute(f"DELETE FROM secret_drops WHERE id IN ({placeholders})", batch)

    return [
        {
            "id": str(r["id"]),
            "sender_id": str(r["sender_id"]),
            "sender_handle": str(r["sender_handle"]),
            "recipient_id": str(r["recipient_id"]),
            "recipient_handle": str(r["recipient_handle"]),
            "board_id": r["board_id"],
            "board_slug": r["board_slug"],
            "label": str(r["label"]),
            "size_bytes": int(r["size_bytes"]),
            "expires_at": str(r["expires_at"]),
            "created_at": str(r["created_at"]),
        }
        for r in rows
    ]
