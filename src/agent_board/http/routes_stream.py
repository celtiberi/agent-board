"""Outbound Server-Sent Events (SSE) wake stream (`GET /api/v1/stream`)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse

from agent_board.errors import ValidationError
from agent_board.http.deps import get_services, require_api_read
from agent_board.ids import dt_to_iso, iso_to_dt, utc_now, utc_now_iso
from agent_board.services import delivery as delivery_svc
from agent_board.services.auth import require_board_role
from agent_board.services.context import AppServices, AuthContext
from agent_board.services.event_bus import BusEvent, StreamSubscriber
from agent_board.services.messages import VALID_MESSAGE_TYPES
from agent_board.store import boards as boards_store
from agent_board.store import delivery as delivery_store
from agent_board.store import principals as principals_store

router = APIRouter()

KEEPALIVE_INTERVAL_S: float = 25.0

_ALLOWED_SSE_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {
        "event",
        "event_id",
        "board",
        "principal",
        "latest_seq",
        "unread_for_you",
        "types",
        "mentioned",
        "urgent",
        "trigger_seqs",
        "reason",
        "nudge_id",
        "sent_at",
        "server_time",
        "approval_id",
        "approval_ref",
        "number",
        "requested_by",
        "resolved_by",
        "selected_option",
        "status",
        "priority",
        "created_at",
        "expires_at",
        "drop_id",
        "sender",
        "size_bytes",
    }
)


def _format_sse(event_type: str, payload: dict[str, Any], *, event_id: str | int | None = None) -> str:
    """Format one strictly single-line JSON metadata SSE frame."""
    safe_event = event_type.replace("\r", "").replace("\n", "").strip() or "message"
    lines = [f"event: {safe_event}"]
    if event_id is not None:
        safe_id = str(event_id).replace("\r", "").replace("\n", "").replace("\x00", "").strip()
        if safe_id:
            lines.append(f"id: {safe_id}")
    lines.append(f"data: {json.dumps(payload, separators=(',', ':'))}")
    return "\n".join(lines) + "\n\n"


def _sanitize_event_payload(ev: BusEvent) -> dict[str, Any]:
    """Strip any non-metadata keys so message/approval prose can never leak over SSE."""
    clean: dict[str, Any] = {k: v for k, v in ev.payload.items() if k in _ALLOWED_SSE_PAYLOAD_KEYS}
    clean.setdefault("event", ev.event_type)
    clean["event_id"] = ev.event_id
    if ev.board:
        clean.setdefault("board", ev.board)
    return clean


@dataclass(frozen=True, slots=True)
class _LiveAuthState:
    auth_ok: bool
    is_server_owner: bool
    board_scope: tuple[str, ...]
    dnd_active: bool


def _resolve_live_auth_in_conn(
    conn: sqlite3.Connection,
    ctx: AuthContext,
    *,
    now_dt: datetime,
    now_iso: str,
) -> _LiveAuthState:
    if ctx.auth_kind == "system":
        return _LiveAuthState(
            auth_ok=True,
            is_server_owner=True,
            board_scope=ctx.board_scope,
            dnd_active=False,
        )

    principal = principals_store.get_principal_by_id(conn, ctx.principal_id)
    if principal is None or principal["disabled_at"] is not None:
        return _LiveAuthState(auth_ok=False, is_server_owner=False, board_scope=(), dnd_active=False)

    live_scope: tuple[str, ...] = ctx.board_scope
    if ctx.auth_kind == "token":
        if not ctx.token_id:
            return _LiveAuthState(auth_ok=False, is_server_owner=False, board_scope=(), dnd_active=False)
        tok_row = conn.execute(
            "SELECT revoked_at, expires_at, board_scope FROM tokens WHERE id = ?",
            (ctx.token_id,),
        ).fetchone()
        if tok_row is None or tok_row["revoked_at"] is not None:
            return _LiveAuthState(auth_ok=False, is_server_owner=False, board_scope=(), dnd_active=False)
        if tok_row["expires_at"] is not None and iso_to_dt(str(tok_row["expires_at"])) <= now_dt:
            return _LiveAuthState(auth_ok=False, is_server_owner=False, board_scope=(), dnd_active=False)
        try:
            parsed_scope = json.loads(tok_row["board_scope"])
            if isinstance(parsed_scope, list):
                live_scope = tuple(str(s).strip().lower() for s in parsed_scope if str(s).strip())
        except Exception:
            live_scope = ctx.board_scope

    dnd_active = bool(delivery_svc.format_dnd_status(principal, now_iso=now_iso).get("active", False))
    return _LiveAuthState(
        auth_ok=True,
        is_server_owner=bool(principal["is_server_owner"]),
        board_scope=live_scope,
        dnd_active=dnd_active,
    )


def _is_event_authorized_in_conn(
    conn: sqlite3.Connection,
    ctx: AuthContext,
    auth_state: _LiveAuthState,
    ev: BusEvent,
) -> bool:
    if ctx.auth_kind == "system":
        return True

    scope_set = {s.strip().lower() for s in auth_state.board_scope if s.strip()}
    has_star_scope = "*" in scope_set
    board_slug = ev.board.strip().lower()

    if board_slug:
        if not has_star_scope and board_slug not in scope_set:
            return False
        board_row = boards_store.get_board_by_slug(conn, board_slug)
        if board_row is None:
            return False
        if not auth_state.is_server_owner:
            membership = boards_store.get_membership(conn, board_row["id"], ctx.principal_id)
            if membership is None or ctx.effective_role(membership["role"]) is None:
                return False
        return True

    # Unscoped event (e.g. unscoped drop.created with ev.board == ""):
    # require "*" in board_scope or every active principal board in board_scope.
    if has_star_scope:
        return True
    active_boards = boards_store.list_boards_for_principal(
        conn,
        ctx.principal_id,
        include_archived=False,
        is_server_owner=auth_state.is_server_owner,
    )
    active_slugs = {str(r["slug"]).strip().lower() for r in active_boards}
    return bool(active_slugs) and active_slugs.issubset(scope_set)


def _validate_requested_boards(services: AppServices, ctx: AuthContext, explicit_slugs: list[str]) -> None:
    rconn = services.db.read_conn()
    for slug in explicit_slugs:
        require_board_role(rconn, ctx, slug, "readonly", allow_archived=True)


def _filter_replay_events(
    services: AppServices,
    ctx: AuthContext,
    sub: StreamSubscriber,
    candidates: list[BusEvent],
) -> tuple[bool, list[BusEvent]]:
    """Re-validate auth, board membership/scope, and DND for ring-buffered replay events."""
    now_dt = utc_now()
    now_iso = dt_to_iso(now_dt)
    with services.db.read_snapshot() as conn:
        auth_state = _resolve_live_auth_in_conn(conn, ctx, now_dt=now_dt, now_iso=now_iso)
        if not auth_state.auth_ok:
            return False, []
        allowed: list[BusEvent] = []
        for ev in candidates:
            if not sub.matches(ev):
                continue
            if not _is_event_authorized_in_conn(conn, ctx, auth_state, ev):
                continue
            if auth_state.dnd_active and not bool(ev.payload.get("urgent", False)):
                continue
            allowed.append(ev)
        return True, allowed


def _check_live_event_access(
    services: AppServices,
    ctx: AuthContext,
    ev: BusEvent | None,
) -> tuple[bool, bool]:
    """Re-validate auth on keepalives/events and board membership + DND on live events.

    Returns (auth_ok, should_emit). When auth_ok is False, the SSE stream MUST terminate.
    """
    now_dt = utc_now()
    now_iso = dt_to_iso(now_dt)
    with services.db.read_snapshot() as conn:
        auth_state = _resolve_live_auth_in_conn(conn, ctx, now_dt=now_dt, now_iso=now_iso)
        if not auth_state.auth_ok:
            return False, False
        if ev is None:
            return True, False
        if not _is_event_authorized_in_conn(conn, ctx, auth_state, ev):
            return True, False
        if not bool(ev.payload.get("urgent", False)) and auth_state.dnd_active:
            return True, False
        return True, True


def _collect_catchup_frames(
    services: AppServices,
    ctx: AuthContext,
    *,
    has_wildcard: bool,
    explicit_slugs: set[str],
    mentions_only: bool,
    allowed_types: frozenset[str] | None,
) -> tuple[bool, list[tuple[str, dict[str, Any]]]]:
    """Build lightweight metadata-only catch-up events from SQLite inside a single WAL snapshot."""
    now_dt = utc_now()
    now_iso = dt_to_iso(now_dt)
    frames: list[tuple[str, dict[str, Any]]] = []
    filter_cfg: dict[str, Any] = {
        "mentions_only": mentions_only,
        "types": sorted(allowed_types) if allowed_types else [],
    }

    with services.db.read_snapshot() as conn:
        auth_state = _resolve_live_auth_in_conn(conn, ctx, now_dt=now_dt, now_iso=now_iso)
        if not auth_state.auth_ok:
            return False, []
        dnd_active = auth_state.dnd_active
        scope_set = {s.strip().lower() for s in auth_state.board_scope if s.strip()}
        has_star_scope = "*" in scope_set

        board_rows = boards_store.list_boards_for_principal(
            conn,
            ctx.principal_id,
            include_archived=False,
            is_server_owner=auth_state.is_server_owner,
        )
        visible_slugs: set[str] = set()
        for row in board_rows:
            slug = str(row["slug"])
            if not has_star_scope and slug not in scope_set:
                continue
            if ctx.effective_role(row["membership_role"]) is None:
                continue
            if not has_wildcard and slug not in explicit_slugs:
                continue
            visible_slugs.add(slug)

            if int(row["unread_count"]) <= 0:
                continue

            details = delivery_store.get_nudge_unread_details(
                conn,
                board_id=str(row["id"]),
                principal_id=ctx.principal_id,
                read_seq=int(row["read_seq"]),
                filter_cfg=filter_cfg,
            )
            trigger_seqs = [int(s) for s in details["trigger_seqs"]]
            if not trigger_seqs:
                continue

            is_urgent = bool(details.get("urgent", False))
            if dnd_active and not is_urgent:
                continue

            frames.append(
                (
                    "board.catchup",
                    {
                        "event": "board.catchup",
                        "board": slug,
                        "principal": ctx.handle,
                        "latest_seq": max(trigger_seqs),
                        "unread_for_you": int(details["unread_count"]),
                        "types": list(details["types"]),
                        "mentioned": bool(details["mentioned"]),
                        "urgent": is_urgent,
                        "trigger_seqs": trigger_seqs,
                        "reason": "catchup",
                    },
                )
            )

        if visible_slugs:
            approval_rows = conn.execute(
                """
                SELECT a.id, a.number, a.priority, a.created_at, a.expires_at,
                       b.slug AS board_slug,
                       p.handle AS requested_by_handle,
                       m.seq AS request_seq
                FROM approvals a
                JOIN boards b ON b.id = a.board_id
                JOIN principals p ON p.id = a.requested_by
                LEFT JOIN messages m ON m.id = a.request_message_id
                WHERE a.assigned_to = ?
                  AND a.status = 'pending'
                  AND b.archived_at IS NULL
                  AND (a.expires_at IS NULL OR a.expires_at > ?)
                ORDER BY a.created_at ASC
                """,
                (ctx.principal_id, now_iso),
            ).fetchall()
            for arow in approval_rows:
                board_slug = str(arow["board_slug"])
                if board_slug not in visible_slugs:
                    continue
                is_urgent = str(arow["priority"]).lower() == "urgent"
                if dnd_active and not is_urgent:
                    continue
                num = int(arow["number"])
                frames.append(
                    (
                        "approval.requested",
                        {
                            "event": "approval.requested",
                            "approval_id": str(arow["id"]),
                            "approval_ref": f"A-{num}",
                            "number": num,
                            "board": board_slug,
                            "principal": ctx.handle,
                            "requested_by": str(arow["requested_by_handle"]),
                            "priority": str(arow["priority"]),
                            "urgent": is_urgent,
                            "latest_seq": int(arow["request_seq"]) if arow["request_seq"] is not None else 0,
                            "created_at": str(arow["created_at"]),
                            "expires_at": arow["expires_at"],
                            "reason": "catchup",
                        },
                    )
                )

    return True, frames


@router.get("/stream")
async def stream_events(
    request: Request,
    boards: str = Query(default="*"),
    mentions_only: bool = Query(default=False),
    types: str | None = Query(default=None),
    client: str = Query(default=""),
    once: bool = Query(default=False),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> StreamingResponse:
    """Metadata-only Server-Sent Events stream for real-time wakes and presence."""
    raw_boards = [b.strip().lower() for b in boards.split(",") if b.strip()]
    if not raw_boards:
        raw_boards = ["*"]

    has_wildcard = "*" in raw_boards
    explicit_slugs = list(dict.fromkeys(b for b in raw_boards if b != "*"))

    if explicit_slugs:
        await asyncio.to_thread(_validate_requested_boards, services, ctx, explicit_slugs)

    parsed_types: frozenset[str] | None = None
    if types is not None:
        raw_types = [t.strip().lower() for t in types.split(",") if t.strip()]
        if raw_types:
            bad = [t for t in raw_types if t not in VALID_MESSAGE_TYPES]
            if bad:
                raise ValidationError(f"Invalid message type(s): {', '.join(bad)}")
            parsed_types = frozenset(raw_types)

    if has_wildcard:
        if "*" in ctx.board_scope:
            sub_boards: frozenset[str] = frozenset({"*"})
        else:
            scoped = frozenset(b.strip().lower() for b in ctx.board_scope if b.strip())
            sub_boards = scoped if scoped else frozenset({"__no_board__"})
    else:
        sub_boards = frozenset(explicit_slugs)

    clean_client = " ".join(client.split())[:120]
    parsed_last_id = services.event_bus.parse_sse_id(last_event_id)
    keepalive_s = max(0.01, float(KEEPALIVE_INTERVAL_S))

    async def _event_stream() -> AsyncIterator[str]:
        sub = services.event_bus.subscribe(
            ctx.principal_id,
            client_info=clean_client,
            boards=sub_boards,
            mentions_only=mentions_only,
            types=parsed_types,
            token_id=ctx.token_id,
        )
        try:
            start_id = sub.start_event_id
            connected_payload = {
                "event": "stream.connected",
                "principal": ctx.handle,
                "event_id": start_id,
                "server_time": utc_now_iso(),
            }
            # Never emit SSE `id:` on stream.connected so clients only advance Last-Event-ID
            # after catch-up completes or real replay/live events are delivered.
            yield _format_sse("stream.connected", connected_payload)

            buffered: list[BusEvent] | None = None
            if parsed_last_id is not None and parsed_last_id <= start_id:
                buffered = services.event_bus.events_since(ctx.principal_id, parsed_last_id)

            emitted_event_ids: set[int] = set()
            if buffered is not None:
                replay_candidates = list(buffered) if once else [ev for ev in buffered if ev.event_id <= start_id]
                auth_ok, allowed_replay = await asyncio.to_thread(
                    _filter_replay_events,
                    services,
                    ctx,
                    sub,
                    replay_candidates,
                )
                if not auth_ok:
                    return
                for ev in allowed_replay:
                    if ev.event_id > start_id:
                        emitted_event_ids.add(ev.event_id)
                    sse_id = ev.sse_id or services.event_bus.format_sse_id(ev.event_id)
                    yield _format_sse(ev.event_type, _sanitize_event_payload(ev), event_id=sse_id)
            else:
                auth_ok, catchup_frames = await asyncio.to_thread(
                    _collect_catchup_frames,
                    services,
                    ctx,
                    has_wildcard=has_wildcard,
                    explicit_slugs=set(explicit_slugs),
                    mentions_only=mentions_only,
                    allowed_types=parsed_types,
                )
                if not auth_ok:
                    return
                last_idx = len(catchup_frames) - 1
                sync_sse_id = services.event_bus.format_sse_id(start_id)
                for idx, (ev_type, payload) in enumerate(catchup_frames):
                    frame_id = sync_sse_id if idx == last_idx else None
                    yield _format_sse(ev_type, payload, event_id=frame_id)

            if once:
                return

            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(sub.queue.get(), timeout=keepalive_s)
                except TimeoutError:
                    if await request.is_disconnected():
                        break
                    auth_ok, _ = await asyncio.to_thread(_check_live_event_access, services, ctx, None)
                    if not auth_ok:
                        break
                    yield ": keepalive\n\n"
                    continue
                if ev is None:
                    break
                if ev.event_id <= start_id or ev.event_id in emitted_event_ids:
                    emitted_event_ids.discard(ev.event_id)
                    continue
                auth_ok, should_emit = await asyncio.to_thread(_check_live_event_access, services, ctx, ev)
                if not auth_ok:
                    break
                if not should_emit:
                    continue
                sse_id = ev.sse_id or services.event_bus.format_sse_id(ev.event_id)
                yield _format_sse(ev.event_type, _sanitize_event_payload(ev), event_id=sse_id)
        finally:
            services.event_bus.unsubscribe(sub.conn_id)

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
