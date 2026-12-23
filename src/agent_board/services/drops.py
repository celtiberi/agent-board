"""Domain service for X25519 public key registration and one-time E2E-encrypted Secret Drops."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from agent_board.crypto_drops import (
    GCM_TAG_BYTES,
    MAX_DROP_PLAINTEXT_BYTES,
    NONCE_BYTES,
    b64url_decode,
    validate_x25519_public_key,
)
from agent_board.errors import NotFoundError, PermissionDeniedError, ValidationError
from agent_board.ids import dt_to_iso, iso_to_dt, new_ulid, utc_now, utc_now_iso
from agent_board.services.auth import record_audit, require_board_role
from agent_board.services.context import ROLE_RANK, AppServices, AuthContext, system_context
from agent_board.store import boards as boards_store
from agent_board.store import drops as drops_store
from agent_board.store import principals as principals_store

logger = logging.getLogger(__name__)

MAX_DROP_BYTES = MAX_DROP_PLAINTEXT_BYTES  # 262_144 (256 KiB)
DEFAULT_TTL_SECONDS = 900  # 15 minutes
MIN_TTL_SECONDS = 60  # 1 minute
MAX_TTL_SECONDS = 86_400  # 24 hours
MAX_PENDING_DROPS_PER_SENDER = 25
MAX_LABEL_CHARS = 120


def _normalize_handle(handle: str) -> str:
    return (handle or "").strip().lower().lstrip("@")


def _token_covers_all_principal_boards(conn: sqlite3.Connection, ctx: AuthContext) -> bool:
    """Return True iff ctx.board_scope covers every active board the principal belongs to."""
    if "*" in ctx.board_scope:
        return True
    if ctx.is_server_owner:
        return False
    rows = conn.execute(
        """
        SELECT b.slug
        FROM memberships m
        JOIN boards b ON b.id = m.board_id
        WHERE m.principal_id = ? AND b.archived_at IS NULL
        """,
        (ctx.principal_id,),
    ).fetchall()
    if not rows:
        return False
    return all(str(r["slug"]) in ctx.board_scope for r in rows)


def _shares_scoped_board(
    conn: sqlite3.Connection,
    ctx: AuthContext,
    target_principal_id: str,
) -> bool:
    """Return True iff caller and target share at least one active board allowed by ctx.board_scope."""
    if ctx.has_server_owner_privilege or target_principal_id == ctx.principal_id:
        return True

    target = principals_store.get_principal_by_id(conn, target_principal_id)
    if target is None or target["disabled_at"] is not None:
        return False

    if bool(target["is_server_owner"]):
        if ctx.is_server_owner:
            rows = conn.execute("SELECT slug FROM boards WHERE archived_at IS NULL").fetchall()
        else:
            rows = conn.execute(
                """
                SELECT b.slug
                FROM memberships m
                JOIN boards b ON b.id = m.board_id
                WHERE m.principal_id = ? AND b.archived_at IS NULL
                """,
                (ctx.principal_id,),
            ).fetchall()
    elif ctx.is_server_owner:
        rows = conn.execute(
            """
            SELECT b.slug
            FROM memberships m
            JOIN boards b ON b.id = m.board_id
            WHERE m.principal_id = ? AND b.archived_at IS NULL
            """,
            (target_principal_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT b.slug
            FROM memberships m_caller
            JOIN memberships m_target ON m_target.board_id = m_caller.board_id
            JOIN boards b ON b.id = m_caller.board_id
            WHERE m_caller.principal_id = ?
              AND m_target.principal_id = ?
              AND b.archived_at IS NULL
            """,
            (ctx.principal_id, target_principal_id),
        ).fetchall()

    return any(ctx.allows_board(str(r["slug"])) for r in rows)


def register_public_key(
    services: AppServices,
    ctx: AuthContext,
    *,
    public_key_x25519: str,
) -> dict[str, Any]:
    """Register or rotate the authenticated principal's static X25519 public key."""
    if ctx.max_role == "readonly":
        raise PermissionDeniedError(
            "Readonly tokens cannot register a public key",
            code="readonly_forbidden",
        )
    validate_x25519_public_key(public_key_x25519)

    now_iso = utc_now_iso()
    with services.db.write_tx() as conn:
        principal = principals_store.get_principal_by_id(conn, ctx.principal_id)
        if principal is None or principal["disabled_at"] is not None:
            raise NotFoundError("Principal not found", code="principal_not_found")
        if not _token_covers_all_principal_boards(conn, ctx):
            raise PermissionDeniedError(
                "Token board_scope is too narrow to modify account-wide public key",
                code="board_scope_denied",
            )
        drops_store.set_principal_public_key(conn, ctx.principal_id, public_key_x25519, now_iso)
        record_audit(
            conn,
            ctx=ctx,
            action="principal.public_key_updated",
            ok=True,
            target=ctx.handle,
            detail={"principal_id": ctx.principal_id, "updated_at": now_iso},
        )
    return {
        "principal_id": ctx.principal_id,
        "handle": ctx.handle,
        "public_key_x25519": public_key_x25519,
        "updated_at": now_iso,
    }


def get_principal_public_key(
    services: AppServices,
    ctx: AuthContext,
    *,
    handle: str,
) -> dict[str, Any]:
    """Fetch an active principal's registered X25519 public key (scoped to shared visible boards)."""
    clean_handle = _normalize_handle(handle)
    if not clean_handle:
        raise NotFoundError("Principal not found", code="principal_not_found")
    with services.db.read_snapshot() as rconn:
        row = drops_store.get_principal_public_key_by_handle(rconn, clean_handle)
        if row is None or row["disabled_at"] is not None or row["kind"] == "system":
            raise NotFoundError(f"Principal '{clean_handle}' not found", code="principal_not_found")
        if not _shares_scoped_board(rconn, ctx, str(row["id"])):
            raise NotFoundError(f"Principal '{clean_handle}' not found", code="principal_not_found")
    if not row["public_key_x25519"]:
        raise NotFoundError(
            f"Principal '{clean_handle}' has not registered an X25519 public key",
            code="no_public_key",
        )
    return {
        "principal_id": str(row["id"]),
        "handle": str(row["handle"]),
        "public_key_x25519": str(row["public_key_x25519"]),
        "updated_at": row["public_key_updated_at"],
    }


def create_drop(
    services: AppServices,
    ctx: AuthContext,
    *,
    recipient_handle: str,
    ephemeral_pubkey: str,
    nonce_b64: str,
    ciphertext_b64: str,
    size_bytes: int,
    label: str = "",
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    board_slug: str | None = None,
) -> dict[str, Any]:
    """Store an opaque client-encrypted one-time secret drop for recipient_handle."""
    if ctx.max_role == "readonly":
        raise PermissionDeniedError(
            "Readonly tokens cannot create secret drops",
            code="readonly_forbidden",
        )

    clean_recipient = _normalize_handle(recipient_handle)
    if not clean_recipient:
        raise ValidationError("recipient_handle is required")

    validate_x25519_public_key(ephemeral_pubkey)

    nonce_raw = b64url_decode(nonce_b64, field_name="nonce_b64")
    if len(nonce_raw) != NONCE_BYTES:
        raise ValidationError(f"nonce_b64 must decode to exactly {NONCE_BYTES} bytes")

    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 1 or size_bytes > MAX_DROP_BYTES:
        raise ValidationError(f"size_bytes must be between 1 and {MAX_DROP_BYTES}")

    ciphertext_raw = b64url_decode(ciphertext_b64, field_name="ciphertext_b64")
    if len(ciphertext_raw) <= GCM_TAG_BYTES or len(ciphertext_raw) > MAX_DROP_BYTES + GCM_TAG_BYTES:
        raise ValidationError(
            f"ciphertext_b64 must decode to between {GCM_TAG_BYTES + 1} and {MAX_DROP_BYTES + GCM_TAG_BYTES} bytes"
        )
    if size_bytes != len(ciphertext_raw) - GCM_TAG_BYTES:
        raise ValidationError(
            "size_bytes does not match ciphertext payload length",
            code="invalid_size_bytes",
        )

    if (
        isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, int)
        or ttl_seconds < MIN_TTL_SECONDS
        or ttl_seconds > MAX_TTL_SECONDS
    ):
        raise ValidationError(f"ttl_seconds must be between {MIN_TTL_SECONDS} and {MAX_TTL_SECONDS}")

    if not isinstance(label, str):
        raise ValidationError("label must be a string", code="invalid_label")
    if label != label.strip():
        raise ValidationError(
            "Drop label must not have leading or trailing whitespace",
            code="invalid_label",
        )
    if len(label) > MAX_LABEL_CHARS:
        raise ValidationError(f"label must be at most {MAX_LABEL_CHARS} characters", code="invalid_label")
    if services.redactor.scrub_text(label)[1]:
        raise ValidationError(
            "Drop label appears to contain a secret; use a non-secret label",
            code="secret_in_label",
        )
    clean_label = label

    clean_board_slug = board_slug.strip().lower() if isinstance(board_slug, str) and board_slug.strip() else None

    now_dt = utc_now()
    now_iso = dt_to_iso(now_dt)
    expires_at = dt_to_iso(now_dt + timedelta(seconds=ttl_seconds))
    drop_id = f"drp_{new_ulid()}"

    with services.db.write_tx() as conn:
        board_id: str | None = None
        resolved_board_slug: str | None = None
        if clean_board_slug is not None:
            board, _ = require_board_role(conn, ctx, clean_board_slug, "agent")
            board_id = str(board["id"])
            resolved_board_slug = str(board["slug"])
        elif not _token_covers_all_principal_boards(conn, ctx):
            raise PermissionDeniedError(
                "Token board_scope is too narrow to create unscoped secret drops; specify board_slug",
                code="board_scope_denied",
            )

        active_count = drops_store.count_active_drops_for_sender(conn, ctx.principal_id, now_iso=now_iso)
        if active_count >= MAX_PENDING_DROPS_PER_SENDER:
            raise ValidationError(
                f"Cannot exceed {MAX_PENDING_DROPS_PER_SENDER} pending secret drops per sender",
                code="drop_limit_exceeded",
            )

        recipient = drops_store.get_principal_public_key_by_handle(conn, clean_recipient)
        if recipient is None or recipient["disabled_at"] is not None or recipient["kind"] == "system":
            raise NotFoundError(f"Recipient '{clean_recipient}' not found", code="recipient_not_found")

        if board_id is not None:
            recipient_membership = boards_store.get_membership(conn, board_id, str(recipient["id"]))
            recipient_role = recipient_membership["role"] if recipient_membership is not None else None
            if recipient_role is None:
                recipient_full = principals_store.get_principal_by_id(conn, str(recipient["id"]))
                if recipient_full is not None and bool(recipient_full["is_server_owner"]):
                    recipient_role = "owner"
            if recipient_role is None or ROLE_RANK.get(recipient_role, 0) < ROLE_RANK["readonly"]:
                raise PermissionDeniedError(
                    f"Recipient '{recipient['handle']}' does not have access to board '{resolved_board_slug}'",
                    code="recipient_no_board_access",
                )
        elif not _shares_scoped_board(conn, ctx, str(recipient["id"])):
            raise PermissionDeniedError(
                f"No shared accessible board with recipient '{recipient['handle']}'",
                code="recipient_out_of_scope",
            )

        if not recipient["public_key_x25519"]:
            raise ValidationError(
                f"Recipient '{clean_recipient}' has not registered an X25519 public key",
                code="recipient_no_public_key",
            )

        drops_store.insert_drop(
            conn,
            drop_id=drop_id,
            sender_id=ctx.principal_id,
            recipient_id=str(recipient["id"]),
            board_id=board_id,
            label=clean_label,
            ephemeral_pubkey=ephemeral_pubkey,
            nonce_b64=nonce_b64,
            ciphertext_b64=ciphertext_b64,
            size_bytes=size_bytes,
            expires_at=expires_at,
            created_at=now_iso,
        )
        record_audit(
            conn,
            ctx=ctx,
            action="drop.created",
            ok=True,
            board_id=board_id,
            target=drop_id,
            detail={
                "recipient": str(recipient["handle"]),
                "recipient_id": str(recipient["id"]),
                "board_slug": resolved_board_slug,
                "label": clean_label,
                "size_bytes": size_bytes,
                "expires_at": expires_at,
            },
        )
        recipient_id = str(recipient["id"])
        recipient_resolved_handle = str(recipient["handle"])
        event_board = resolved_board_slug or ""
        event_payload: dict[str, Any] = {
            "drop_id": drop_id,
            "sender": ctx.handle,
            "recipient": recipient_resolved_handle,
            "board": event_board,
            "size_bytes": size_bytes,
            "expires_at": expires_at,
            "created_at": now_iso,
            "mentioned": True,
        }
        services.db.after_commit(
            lambda _rid=recipient_id, _pl=event_payload, _bd=event_board: services.event_bus.publish(
                _rid,
                "drop.created",
                _pl,
                board=_bd,
            )
        )

    return {
        "id": drop_id,
        "recipient": recipient_resolved_handle,
        "board_slug": resolved_board_slug,
        "label": clean_label,
        "size_bytes": size_bytes,
        "expires_at": expires_at,
        "created_at": now_iso,
    }


def list_my_drops(services: AppServices, ctx: AuthContext) -> list[dict[str, Any]]:
    """List unexpired incoming secret drops addressed to the caller (metadata ONLY, scoped to token)."""
    now_iso = utc_now_iso()
    with services.db.read_snapshot() as rconn:
        covers_all = _token_covers_all_principal_boards(rconn, ctx)
        rows = drops_store.list_pending_drops_for_recipient(
            rconn,
            ctx.principal_id,
            now_iso=now_iso,
        )
    filtered: list[dict[str, Any]] = []
    for r in rows:
        b_slug = r["board_slug"]
        if b_slug is not None:
            if not ctx.allows_board(str(b_slug)):
                continue
        elif not covers_all:
            continue
        filtered.append(
            {
                "id": str(r["id"]),
                "sender_handle": str(r["sender_handle"]),
                "board_slug": b_slug,
                "label": str(r["label"]),
                "size_bytes": int(r["size_bytes"]),
                "expires_at": str(r["expires_at"]),
                "created_at": str(r["created_at"]),
            }
        )
    return filtered


def claim_drop(services: AppServices, ctx: AuthContext, *, drop_id: str) -> dict[str, Any]:
    """Atomically claim and burn a one-time secret drop.

    Enforces a strict zero-trust recipient check: only the exact designated recipient
    (ctx.principal_id == recipient_id) may claim a drop; server owners and senders
    cannot bypass this check, and unauthorized attempts never burn the drop.
    """
    if ctx.max_role == "readonly":
        raise PermissionDeniedError(
            "Readonly tokens cannot claim secret drops",
            code="readonly_forbidden",
        )
    clean_id = (drop_id or "").strip()
    if not clean_id:
        raise NotFoundError("Secret drop not found or already claimed", code="drop_not_found")

    now_iso = utc_now_iso()
    error_to_raise: Exception | None = None
    claimed_result: dict[str, Any] | None = None

    with services.db.write_tx() as conn:
        meta = drops_store.get_drop_meta_by_id(conn, clean_id)
        if meta is None:
            error_to_raise = NotFoundError(
                "Secret drop not found or already claimed",
                code="drop_not_found",
            )
        elif str(meta["recipient_id"]) != ctx.principal_id:
            record_audit(
                conn,
                ctx=ctx,
                action="drop.claim",
                ok=False,
                board_id=meta["board_id"],
                target=clean_id,
                detail={
                    "reason": "recipient_mismatch",
                    "recipient": str(meta["recipient_handle"]),
                },
            )
            error_to_raise = PermissionDeniedError(
                "Only the designated recipient may claim this secret drop",
                code="drop_recipient_mismatch",
            )
        elif meta["board_slug"] is not None and not ctx.allows_board(str(meta["board_slug"])):
            record_audit(
                conn,
                ctx=ctx,
                action="drop.claim",
                ok=False,
                board_id=meta["board_id"],
                target=clean_id,
                detail={
                    "reason": "board_out_of_scope",
                    "board_slug": str(meta["board_slug"]),
                },
            )
            error_to_raise = PermissionDeniedError(
                f"Token scope does not include board '{meta['board_slug']}'",
                code="board_out_of_scope",
            )
        elif meta["board_slug"] is None and not _token_covers_all_principal_boards(conn, ctx):
            record_audit(
                conn,
                ctx=ctx,
                action="drop.claim",
                ok=False,
                board_id=meta["board_id"],
                target=clean_id,
                detail={
                    "reason": "board_scope_denied",
                },
            )
            error_to_raise = PermissionDeniedError(
                "Token board_scope is too narrow to claim an unscoped secret drop",
                code="board_scope_denied",
            )
        elif iso_to_dt(str(meta["expires_at"])) <= iso_to_dt(now_iso):
            drops_store.claim_and_delete_drop(conn, clean_id, now_iso=now_iso)
            record_audit(
                conn,
                ctx=ctx,
                action="drop.expired",
                ok=False,
                board_id=meta["board_id"],
                target=clean_id,
                detail={
                    "sender": str(meta["sender_handle"]),
                    "recipient": str(meta["recipient_handle"]),
                    "board_slug": meta["board_slug"],
                    "label": str(meta["label"]),
                    "size_bytes": int(meta["size_bytes"]),
                    "expires_at": str(meta["expires_at"]),
                },
            )
            error_to_raise = NotFoundError("Secret drop expired", code="drop_expired")
        else:
            row = drops_store.claim_and_delete_drop(conn, clean_id, now_iso=now_iso)
            if row is None:
                error_to_raise = NotFoundError("Secret drop expired", code="drop_expired")
            else:
                record_audit(
                    conn,
                    ctx=ctx,
                    action="drop.claimed",
                    ok=True,
                    board_id=row["board_id"],
                    target=clean_id,
                    detail={
                        "sender": str(row["sender_handle"]),
                        "recipient": str(row["recipient_handle"]),
                        "board_slug": row["board_slug"],
                        "label": str(row["label"]),
                        "size_bytes": int(row["size_bytes"]),
                    },
                )
                claimed_result = {
                    "id": str(row["id"]),
                    "sender_id": str(row["sender_id"]),
                    "sender_handle": str(row["sender_handle"]),
                    "recipient_id": str(row["recipient_id"]),
                    "recipient_handle": str(row["recipient_handle"]),
                    "board_slug": row["board_slug"],
                    "label": str(row["label"]),
                    "ephemeral_pubkey": str(row["ephemeral_pubkey"]),
                    "nonce_b64": str(row["nonce_b64"]),
                    "ciphertext_b64": str(row["ciphertext_b64"]),
                    "size_bytes": int(row["size_bytes"]),
                    "created_at": str(row["created_at"]),
                }

    if error_to_raise is not None:
        raise error_to_raise
    assert claimed_result is not None
    return claimed_result


def purge_expired(services: AppServices, *, now: datetime | None = None) -> int:
    """Delete all expired secret drops and record metadata-only drop.expired audit entries."""
    now_iso = dt_to_iso(now or utc_now())
    sys_ctx = system_context()
    with services.db.write_tx() as conn:
        purged = drops_store.purge_expired_drops(conn, now_iso)
        for item in purged:
            record_audit(
                conn,
                ctx=sys_ctx,
                action="drop.expired",
                ok=True,
                board_id=item["board_id"],
                target=item["id"],
                detail={
                    "sender": item["sender_handle"],
                    "recipient": item["recipient_handle"],
                    "board_slug": item["board_slug"],
                    "label": item["label"],
                    "size_bytes": item["size_bytes"],
                    "expires_at": item["expires_at"],
                },
            )
    return len(purged)


async def run_drop_expiry_sweeper(
    services: AppServices,
    stop_event: asyncio.Event,
    *,
    interval_seconds: float = 60.0,
) -> None:
    """Periodic background loop sweeping expired secret drops."""
    wait_seconds = max(5.0, float(interval_seconds))
    while not stop_event.is_set():
        try:
            await asyncio.to_thread(purge_expired, services)
        except Exception:
            logger.exception("Unhandled error in secret drop expiry sweeper")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=wait_seconds)
        except TimeoutError:
            pass
