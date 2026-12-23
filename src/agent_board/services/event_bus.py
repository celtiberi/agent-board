"""Thread-safe in-process SSE event bus and live presence registry."""

from __future__ import annotations

import asyncio
import secrets
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from agent_board.ids import new_ulid, utc_now_iso

_MAX_RING_EVENTS = 2000
_SUBSCRIBER_QUEUE_SIZE = 128


@dataclass(frozen=True, slots=True)
class BusEvent:
    """Single metadata-only event emitted over SSE."""

    event_id: int
    event_type: str
    principal_id: str
    board: str
    payload: dict[str, Any]
    created_at: str
    sse_id: str = ""


@dataclass(slots=True)
class StreamSubscriber:
    """Active SSE connection attached to the in-process EventBus."""

    conn_id: str
    principal_id: str
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[BusEvent | None]
    client_info: str = ""
    boards: frozenset[str] = field(default_factory=lambda: frozenset({"*"}))
    mentions_only: bool = False
    types: frozenset[str] | None = None
    token_id: str | None = None
    start_event_id: int = 0
    connected_at: str = field(default_factory=utc_now_iso)

    def matches_payload(self, event_type: str, payload: dict[str, Any], *, board: str = "") -> bool:
        """Return True if this subscriber should receive an event with the given metadata."""
        board_slug = (board or str(payload.get("board", "") or "")).strip().lower()
        if self.boards and "*" not in self.boards and board_slug and board_slug not in self.boards:
            return False
        if event_type == "drop.created" and not board_slug:
            if "*" not in self.boards:
                return False
            return True
        if event_type in ("approval.requested", "approval.resolved", "drop.created"):
            return True
        if self.mentions_only:
            if not (payload.get("mentioned") or payload.get("urgent")):
                return False
        if self.types is not None:
            ev_types = payload.get("types")
            if isinstance(ev_types, list) and ev_types:
                if not any(t in self.types for t in ev_types) and not payload.get("mentioned"):
                    return False
        return True

    def matches(self, event: BusEvent) -> bool:
        """Return True if this subscriber should receive the given metadata event."""
        return self.matches_payload(event.event_type, event.payload, board=event.board)


class EventBus:
    """Thread-safe pub/sub bus linking sync SQLite commits to async SSE streams."""

    def __init__(self, *, max_ring_events: int = _MAX_RING_EVENTS, boot_id: str | None = None) -> None:
        self._lock = threading.Lock()
        self.boot_id = boot_id or secrets.token_hex(4)
        self._next_event_id = 1
        self._ring: deque[BusEvent] = deque(maxlen=max_ring_events)
        self._subscribers: dict[str, StreamSubscriber] = {}
        self._by_principal: dict[str, set[str]] = {}
        self._last_seen: dict[str, str] = {}
        self._closed = False

    def format_sse_id(self, event_id: int) -> str:
        """Format a boot-epoch-scoped SSE event ID so restarts never collide."""
        return f"{self.boot_id}:{int(event_id)}"

    def parse_sse_id(self, raw_id: str | int | None) -> int | None:
        """Parse an incoming Last-Event-ID; returns None if malformed or from a prior server boot."""
        if raw_id is None:
            return None
        if isinstance(raw_id, int):
            return raw_id if raw_id >= 0 else None
        text = str(raw_id).strip()
        if not text:
            return None
        if ":" in text:
            epoch, _, seq_str = text.partition(":")
            if epoch != self.boot_id:
                return None
            if not seq_str.isdigit():
                return None
            return int(seq_str)
        # Bare integers without boot epoch cannot be trusted across restarts; fall back to DB catch-up.
        return None

    def subscribe(
        self,
        principal_id: str,
        *,
        loop: asyncio.AbstractEventLoop | None = None,
        client_info: str = "",
        boards: set[str] | frozenset[str] | list[str] | None = None,
        mentions_only: bool = False,
        types: set[str] | frozenset[str] | list[str] | None = None,
        token_id: str | None = None,
    ) -> StreamSubscriber:
        """Register an active SSE subscriber for a principal."""
        active_loop = loop or asyncio.get_running_loop()
        norm_boards = frozenset(b.strip().lower() for b in (boards or ["*"]) if b and b.strip()) or frozenset({"*"})
        norm_types = frozenset(t.strip().lower() for t in types if t and t.strip()) if types else None
        now = utc_now_iso()
        sub = StreamSubscriber(
            conn_id=new_ulid(),
            principal_id=principal_id,
            loop=active_loop,
            queue=asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_SIZE),
            client_info=client_info[:120],
            boards=norm_boards,
            mentions_only=bool(mentions_only),
            types=norm_types,
            token_id=token_id,
            connected_at=now,
        )
        closed = False
        with self._lock:
            sub.start_event_id = self._next_event_id - 1
            if self._closed:
                closed = True
            else:
                self._subscribers[sub.conn_id] = sub
                self._by_principal.setdefault(principal_id, set()).add(sub.conn_id)
                self._last_seen[principal_id] = now
        if closed:
            self._enqueue_threadsafe(sub, None)
        return sub

    def unsubscribe(self, conn_id: str) -> None:
        """Remove an SSE subscriber and update last_seen timestamp."""
        now = utc_now_iso()
        with self._lock:
            sub = self._subscribers.pop(conn_id, None)
            if sub is not None:
                p_set = self._by_principal.get(sub.principal_id)
                if p_set is not None:
                    p_set.discard(conn_id)
                    if not p_set:
                        self._by_principal.pop(sub.principal_id, None)
                self._last_seen[sub.principal_id] = now

    def disconnect_principal(self, principal_id: str) -> int:
        """Immediately disconnect all active SSE streams for a disabled principal."""
        with self._lock:
            conn_ids = list(self._by_principal.pop(principal_id, ()))
            targets = [self._subscribers.pop(cid) for cid in conn_ids if cid in self._subscribers]
        for sub in targets:
            self._enqueue_threadsafe(sub, None)
        return len(targets)

    def disconnect_token(self, token_id: str) -> int:
        """Immediately disconnect all active SSE streams authenticated with a revoked token."""
        if not token_id:
            return 0
        targets: list[StreamSubscriber] = []
        with self._lock:
            for cid, sub in list(self._subscribers.items()):
                if sub.token_id == token_id:
                    targets.append(self._subscribers.pop(cid))
                    p_set = self._by_principal.get(sub.principal_id)
                    if p_set is not None:
                        p_set.discard(cid)
                        if not p_set:
                            self._by_principal.pop(sub.principal_id, None)
        for sub in targets:
            self._enqueue_threadsafe(sub, None)
        return len(targets)

    def has_matching_subscriber(
        self,
        principal_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        board: str = "",
    ) -> bool:
        """Return True if at least one live SSE stream for principal_id will accept this event."""
        with self._lock:
            conn_ids = self._by_principal.get(principal_id)
            if not conn_ids:
                return False
            for cid in conn_ids:
                sub = self._subscribers.get(cid)
                if sub is not None and sub.matches_payload(event_type, payload, board=board):
                    return True
            return False

    def publish(
        self,
        principal_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        board: str = "",
    ) -> int:
        """Publish a post-commit metadata event to all matching SSE streams for principal_id.

        Safe to call from synchronous worker threads or async coroutines.
        Returns the number of live SSE connections woken.
        """
        now = utc_now_iso()
        board_slug = (board or str(payload.get("board", "") or "")).strip().lower()
        with self._lock:
            if self._closed:
                return 0
            ev_id = self._next_event_id
            self._next_event_id += 1
            sse_id = self.format_sse_id(ev_id)
            enriched = {**payload, "event_id": ev_id}
            event = BusEvent(
                event_id=ev_id,
                event_type=event_type,
                principal_id=principal_id,
                board=board_slug,
                payload=enriched,
                created_at=now,
                sse_id=sse_id,
            )
            self._ring.append(event)
            conn_ids = list(self._by_principal.get(principal_id, ()))
            targets = [self._subscribers[cid] for cid in conn_ids if cid in self._subscribers]

        delivered = 0
        for sub in targets:
            if not sub.matches(event):
                continue
            if self._enqueue_threadsafe(sub, event):
                delivered += 1
        return delivered

    def _enqueue_threadsafe(self, sub: StreamSubscriber, item: BusEvent | None) -> bool:
        if sub.loop.is_closed():
            return False

        def _put() -> None:
            try:
                sub.queue.put_nowait(item)
            except asyncio.QueueFull:
                try:
                    sub.queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    sub.queue.put_nowait(item)
                except asyncio.QueueFull:
                    pass

        try:
            sub.loop.call_soon_threadsafe(_put)
            return True
        except RuntimeError:
            return False

    def events_since(self, principal_id: str, last_event_id: int) -> list[BusEvent] | None:
        """Return buffered events after last_event_id for principal_id, or None if ring rolled past it."""
        with self._lock:
            cur_id = self._next_event_id - 1
            if last_event_id < 0 or last_event_id > cur_id:
                return None
            if not self._ring:
                return [] if last_event_id == 0 else None
            oldest_id = self._ring[0].event_id
            if last_event_id < oldest_id - 1:
                return None
            return [
                ev
                for ev in self._ring
                if ev.principal_id == principal_id and ev.event_id > last_event_id
            ]

    def current_event_id(self) -> int:
        with self._lock:
            return self._next_event_id - 1

    def is_online(self, principal_id: str, *, board: str | None = None) -> bool:
        """Return True if principal has at least one active SSE connection (optionally matching board)."""
        with self._lock:
            conn_ids = self._by_principal.get(principal_id)
            if not conn_ids:
                return False
            if not board:
                return True
            clean_board = board.strip().lower()
            for cid in conn_ids:
                sub = self._subscribers.get(cid)
                if sub and ("*" in sub.boards or clean_board in sub.boards):
                    return True
            return False

    def get_presence(self, principal_id: str, *, board: str | None = None) -> dict[str, Any]:
        """Return presence snapshot for one principal (optionally scoped to one board)."""
        clean_board = board.strip().lower() if board else None
        with self._lock:
            conn_ids = list(self._by_principal.get(principal_id, ()))
            subs = [self._subscribers[cid] for cid in conn_ids if cid in self._subscribers]
            if clean_board:
                subs = [s for s in subs if "*" in s.boards or clean_board in s.boards]
            return {
                "online": bool(subs),
                "connections": len(subs),
                "clients": [s.client_info for s in subs if s.client_info],
                "last_seen_at": self._last_seen.get(principal_id),
            }

    def all_presence(self) -> dict[str, dict[str, Any]]:
        """Return presence snapshots for all online or recently seen principals."""
        with self._lock:
            pids = set(self._by_principal.keys()) | set(self._last_seen.keys())
            result: dict[str, dict[str, Any]] = {}
            for pid in pids:
                conn_ids = list(self._by_principal.get(pid, ()))
                subs = [self._subscribers[cid] for cid in conn_ids if cid in self._subscribers]
                result[pid] = {
                    "online": bool(subs),
                    "connections": len(subs),
                    "clients": [s.client_info for s in subs if s.client_info],
                    "last_seen_at": self._last_seen.get(pid),
                }
            return result

    def shutdown(self) -> None:
        """Close the bus and wake all active SSE streams so they exit cleanly."""
        with self._lock:
            self._closed = True
            targets = list(self._subscribers.values())
            self._subscribers.clear()
            self._by_principal.clear()
        for sub in targets:
            self._enqueue_threadsafe(sub, None)
