"""Metadata-only Claude Code MCP Channel server with direct outbound SSE (and optional Unix socket).

Connects directly to Agent Board's outbound SSE stream (`GET /api/v1/stream`) using the
agent's profile token (`~/.config/agent-board/profiles/<handle>.toml`) — eliminating any
requirement for a local webhook sidecar or Unix domain socket hop — and pushes strictly
validated metadata-only `notifications/claude/channel` events into a live Claude Code
CLI session over stdio. No message bodies, thread titles, or freeform strings ever cross
this channel.
"""

from __future__ import annotations

import asyncio
import ctypes
import fcntl
import json
import logging
import os
import random
import socket
import struct
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import mcp.types as mcp_types

from agent_board import __version__
from agent_board.hogman_wake import (
    DEFAULT_SLOW_POLL_INTERVAL_S,
    VALID_CHANNEL_MODES,
    HogmanWakeClientConfig,
    HogmanWakeMessage,
    build_inbox_watch_cmd,
    delete_hogman_result_async,
    load_hogman_wake_config,
    parse_hogman_inbox_line,
)
from agent_board.ids import is_valid_handle, is_valid_slug

logger = logging.getLogger("agent_board.claude_channel")

MAX_EVENT_BYTES = 1024
ALLOWED_EVENT_KEYS = frozenset({"board", "latest_seq", "unread_count", "urgent", "mentioned"})
DEFAULT_COALESCE_WINDOW_S = 1.0
CHANNEL_CAPABILITIES: dict[str, dict[str, Any]] = {"claude/channel": {}}
LEGACY_PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_LEGACY_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"})
SSE_CLIENT_ID = "claude-channel/0.8"
SSE_READ_TIMEOUT_S = 60.0
BACKOFF_BASE_S = 1.0
BACKOFF_MAX_S = 30.0


@dataclass(frozen=True, slots=True)
class _SSEFrame:
    event: str
    data: str
    event_id: str | None = None


class _SSELineParser:
    """Incremental W3C Server-Sent Events parser for async line streams."""

    def __init__(self) -> None:
        self._event: str = ""
        self._data: list[str] = []
        self._event_id: str | None = None

    def feed_line(self, raw_line: str) -> _SSEFrame | None:
        line = raw_line.rstrip("\r\n")
        if not line:
            if not self._data:
                self._event = ""
                return None
            frame = _SSEFrame(
                event=self._event or "message",
                data="\n".join(self._data),
                event_id=self._event_id,
            )
            self._event = ""
            self._data.clear()
            return frame
        if line.startswith(":"):
            return None
        field, sep, value = line.partition(":")
        if not sep:
            field, value = line, ""
        elif value.startswith(" "):
            value = value[1:]
        if field == "event":
            self._event = value
        elif field == "data":
            self._data.append(value)
        elif field == "id" and "\x00" not in value:
            self._event_id = value
        return None


def channel_socket_path(handle: str, *, config_dir: Path | None = None) -> Path:
    """Return the user-private Unix socket path for a Claude Code channel handle."""
    clean_handle = handle.strip().lower()
    if not is_valid_handle(clean_handle):
        raise ValueError(f"Invalid agent handle: {handle!r}")
    base = (config_dir or Path("~/.config/agent-board").expanduser()).expanduser()
    return base / "channels" / f"{clean_handle}.sock"


def load_channel_profile(
    handle: str,
    *,
    config_dir: Path | None = None,
    url: str | None = None,
    token: str | None = None,
) -> tuple[str, str] | None:
    """Resolve (url, token) from explicit args or ~/.config/agent-board/profiles/<handle>.toml."""
    clean_handle = handle.strip().lower()
    if not is_valid_handle(clean_handle):
        raise ValueError(f"Invalid agent handle: {handle!r}")

    clean_url = (url or "").strip().rstrip("/")
    clean_token = (token or "").strip()
    if clean_url and clean_token:
        return clean_url, clean_token

    base = (config_dir or Path("~/.config/agent-board").expanduser()).expanduser()
    prof_path = base / "profiles" / f"{clean_handle}.toml"
    cfg_path = base / "config.toml"

    if prof_path.exists():
        try:
            prof = tomllib.loads(prof_path.read_text(encoding="utf-8"))
            p_url = clean_url or str(prof.get("url", "")).strip().rstrip("/")
            p_token = clean_token or str(prof.get("token", "")).strip()
            if not p_url and cfg_path.exists():
                cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
                p_url = str(cfg.get("url", "")).strip().rstrip("/")
            if p_url and p_token:
                return p_url, p_token
        except Exception as exc:
            logger.warning("Failed loading channel profile %s: %s", prof_path, exc)
            return None

    if clean_handle == "admin" and cfg_path.exists():
        try:
            cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            c_url = clean_url or str(cfg.get("url", "")).strip().rstrip("/")
            c_token = clean_token or str(cfg.get("token", "")).strip()
            if c_url and c_token:
                return c_url, c_token
        except Exception as exc:
            logger.warning("Failed loading admin config %s: %s", cfg_path, exc)
    return None


def get_unix_peer_uid(sock: socket.socket) -> int:
    """Return the effective UID of the peer connected to a Unix domain socket."""
    if sys.platform == "darwin" or sys.platform.startswith(("freebsd", "openbsd", "netbsd")):
        libc = ctypes.CDLL(None)
        libc.getpeereid.argtypes = [
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        libc.getpeereid.restype = ctypes.c_int
        uid = ctypes.c_uint32()
        gid = ctypes.c_uint32()
        rc = libc.getpeereid(sock.fileno(), ctypes.byref(uid), ctypes.byref(gid))
        if rc != 0:
            raise OSError("getpeereid failed on Unix socket")
        return int(uid.value)
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is not None:
        raw = sock.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
        _pid, uid_val, _gid = struct.unpack("3i", raw)
        return int(uid_val)
    raise OSError(f"Peer UID verification is unsupported on platform {sys.platform}")


def _verify_private_channel_dir(chan_dir: Path) -> None:
    """Ensure the channel directory exists, is owned by current UID, 0700, and not a symlink."""
    my_uid = os.getuid()
    if chan_dir.exists() or os.path.islink(chan_dir):
        st = os.lstat(chan_dir)
        if os.path.islink(chan_dir) or not os.path.isdir(chan_dir):
            raise RuntimeError(f"Refusing non-directory or symlink channel dir: {chan_dir}")
        if st.st_uid != my_uid:
            raise RuntimeError(f"Refusing channel dir owned by uid {st.st_uid} (expected {my_uid})")
        os.chmod(chan_dir, 0o700)
    else:
        old_umask = os.umask(0o077)
        try:
            chan_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        finally:
            os.umask(old_umask)


def _acquire_channel_lock(sock_path: Path) -> int | None:
    """Acquire non-blocking exclusive flock for this handle; return fd or None if already active."""
    _verify_private_channel_dir(sock_path.parent)
    lock_path = sock_path.with_suffix(".lock")
    my_uid = os.getuid()
    if os.path.lexists(lock_path):
        st = os.lstat(lock_path)
        if os.path.islink(lock_path):
            raise RuntimeError(f"Refusing symlink at channel lock path: {lock_path}")
        if st.st_uid != my_uid:
            raise RuntimeError(f"Refusing channel lock owned by uid {st.st_uid} (expected {my_uid})")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    old_umask = os.umask(0o177)
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    finally:
        os.umask(old_umask)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except Exception:
        os.close(fd)
        raise
    return fd


def _verify_private_socket_paths(sock_path: Path) -> None:
    """Ensure the channel directory and socket path are owned by current UID and not symlinks."""
    _verify_private_channel_dir(sock_path.parent)
    my_uid = os.getuid()
    if os.path.lexists(sock_path):
        st = os.lstat(sock_path)
        if os.path.islink(sock_path):
            raise RuntimeError(f"Refusing symlink at channel socket path: {sock_path}")
        if st.st_uid != my_uid:
            raise RuntimeError(f"Refusing channel socket owned by uid {st.st_uid} (expected {my_uid})")
        sock_path.unlink()


def parse_channel_event(raw_bytes: bytes) -> dict[str, Any]:
    """Parse and strictly validate a metadata-only wake event payload (rejecting any unknown fields)."""
    if not raw_bytes or len(raw_bytes) > MAX_EVENT_BYTES:
        raise ValueError("Channel event payload is empty or exceeds size limit")
    try:
        obj = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid JSON channel event: {exc}") from exc
    if not isinstance(obj, dict):
        raise ValueError("Channel event must be a JSON object")

    extra_keys = set(obj.keys()) - ALLOWED_EVENT_KEYS
    if extra_keys:
        raise ValueError(f"Unexpected field(s) in channel event: {sorted(extra_keys)}")

    board = str(obj.get("board", "")).strip().lower()
    if not is_valid_slug(board):
        raise ValueError(f"Invalid board slug in channel event: {board!r}")

    raw_seq = obj.get("latest_seq")
    if isinstance(raw_seq, bool) or not isinstance(raw_seq, int) or raw_seq < 1:
        raise ValueError(f"Invalid latest_seq in channel event: {raw_seq!r}")

    raw_unread = obj.get("unread_count", 1)
    if isinstance(raw_unread, bool) or not isinstance(raw_unread, int) or raw_unread < 0:
        raise ValueError(f"Invalid unread_count in channel event: {raw_unread!r}")

    raw_urgent = obj.get("urgent", False)
    if not isinstance(raw_urgent, bool):
        raise ValueError("urgent must be a boolean")

    raw_mentioned = obj.get("mentioned", False)
    if not isinstance(raw_mentioned, bool):
        raise ValueError("mentioned must be a boolean")

    return {
        "board": board,
        "latest_seq": raw_seq,
        "unread_count": raw_unread,
        "urgent": raw_urgent,
        "mentioned": raw_mentioned,
    }


def sse_payload_to_channel_event(event_type: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Project an SSE metadata event onto the strict 5-key channel event schema.

    Drops all non-allowlisted keys before running `parse_channel_event` so no message
    prose, thread title, or arbitrary text can ever reach Claude Code.
    """
    if event_type in ("board.activity", "board.catchup"):
        raw_unread = payload.get("unread_for_you", 0)
        if isinstance(raw_unread, bool) or not isinstance(raw_unread, int) or raw_unread <= 0:
            return None
        candidate = {
            "board": payload.get("board"),
            "latest_seq": payload.get("latest_seq"),
            "unread_count": raw_unread,
            "urgent": bool(payload.get("urgent", False)),
            "mentioned": bool(payload.get("mentioned", False)),
        }
    elif event_type in ("approval.requested", "approval.resolved"):
        raw_seq = payload.get("latest_seq")
        if isinstance(raw_seq, bool) or not isinstance(raw_seq, int) or raw_seq < 1:
            return None
        candidate = {
            "board": payload.get("board"),
            "latest_seq": raw_seq,
            "unread_count": 1,
            "urgent": bool(payload.get("urgent", False)),
            "mentioned": True,
        }
    else:
        return None

    return parse_channel_event(json.dumps(candidate, separators=(",", ":")).encode("utf-8"))


def format_channel_notification(event: dict[str, Any], *, handle: str) -> mcp_types.JSONRPCNotification:
    """Render a fixed-template metadata-only notifications/claude/channel message."""
    clean_handle = handle.strip().lower()
    if not is_valid_handle(clean_handle):
        raise ValueError(f"Invalid agent handle: {handle!r}")
    board = str(event["board"])
    latest_seq = int(event["latest_seq"])
    unread = int(event["unread_count"])
    urgent = bool(event["urgent"])
    mentioned = bool(event["mentioned"])

    urgent_prefix = "[URGENT] " if urgent else ""
    mention_note = " (directly addressed)" if mentioned else ""
    content = (
        f"{urgent_prefix}New Agent Board activity on {board} "
        f"(latest_seq={latest_seq}, unread={unread}){mention_note}. "
        f"Run board-{clean_handle} read {board}."
    )
    meta = {
        "board": board,
        "latest_seq": str(latest_seq),
        "unread": str(unread),
        "urgent": "true" if urgent else "false",
        "mentioned": "true" if mentioned else "false",
    }
    return mcp_types.JSONRPCNotification(
        jsonrpc="2.0",
        method="notifications/claude/channel",
        params={"content": content, "meta": meta},
    )


class EventCoalescer:
    """Collapse rapid bursts per board into a single notification carrying the latest seq."""

    def __init__(self, *, window_s: float = DEFAULT_COALESCE_WINDOW_S) -> None:
        self.window_s = max(0.0, float(window_s))
        self._pending: dict[str, dict[str, Any]] = {}
        self._flush_tasks: dict[str, asyncio.Task[None]] = {}

    def submit(self, event: dict[str, Any], emit_fn: Any) -> None:
        board = str(event["board"])
        prev = self._pending.get(board)
        if prev is None:
            merged = dict(event)
        else:
            merged = {
                "board": board,
                "latest_seq": max(int(prev["latest_seq"]), int(event["latest_seq"])),
                "unread_count": max(int(prev["unread_count"]), int(event["unread_count"])),
                "urgent": bool(prev["urgent"]) or bool(event["urgent"]),
                "mentioned": bool(prev["mentioned"]) or bool(event["mentioned"]),
            }
        self._pending[board] = merged

        existing = self._flush_tasks.get(board)
        if merged["urgent"] or self.window_s <= 0:
            if existing is not None and not existing.done():
                existing.cancel()
            self._flush_tasks[board] = asyncio.create_task(self._flush_board(board, emit_fn, delay_s=0.0))
        elif existing is None or existing.done():
            self._flush_tasks[board] = asyncio.create_task(
                self._flush_board(board, emit_fn, delay_s=self.window_s)
            )

    async def _flush_board(self, board: str, emit_fn: Any, *, delay_s: float) -> None:
        if delay_s > 0:
            await asyncio.sleep(delay_s)
        ev = self._pending.pop(board, None)
        self._flush_tasks.pop(board, None)
        if ev is not None:
            await emit_fn(ev)

    def cancel_all(self) -> None:
        for task in list(self._flush_tasks.values()):
            if not task.done():
                task.cancel()
        self._flush_tasks.clear()
        self._pending.clear()


def send_channel_event(
    handle: str,
    *,
    board: str,
    latest_seq: int,
    unread_count: int = 1,
    urgent: bool = False,
    mentioned: bool = False,
    socket_path: Path | None = None,
    timeout_s: float = 3.0,
) -> bool:
    """Send one metadata-only wake event to a running Claude Code channel over its Unix socket."""
    path = socket_path or channel_socket_path(handle)
    if not path.exists() or os.path.islink(path):
        return False
    payload_dict = parse_channel_event(
        json.dumps(
            {
                "board": board,
                "latest_seq": latest_seq,
                "unread_count": unread_count,
                "urgent": urgent,
                "mentioned": mentioned,
            }
        ).encode("utf-8")
    )
    raw = (json.dumps(payload_dict) + "\n").encode("utf-8")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout_s)
    try:
        sock.connect(str(path))
        sock.sendall(raw)
        return True
    except OSError as exc:
        logger.warning("Claude channel socket %s unavailable for @%s: %s", path, handle, exc)
        return False
    finally:
        sock.close()


def _handle_jsonrpc_request(msg: dict[str, Any], *, clean_handle: str) -> dict[str, Any] | None:
    """Handle one legacy-era JSON-RPC 2.0 request for the metadata-only Claude channel server.

    Returns a response dict for requests carrying an `id`, or None for notifications.
    Explicitly returns -32601 (Method not found) for `server/discover` so modern MCP
    clients fall back to the legacy `initialize` handshake (2025-11-25), where Claude Code
    permits unsolicited stdio `notifications/claude/channel` push wakes.
    """
    if "id" not in msg:
        return None
    req_id = msg["id"]
    method = str(msg.get("method", ""))
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if method == "initialize":
        requested = str(params.get("protocolVersion", "")).strip()
        negotiated = requested if requested in SUPPORTED_LEGACY_VERSIONS else LEGACY_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"experimental": CHANNEL_CAPABILITIES},
                "serverInfo": {"name": "agent-board-channel", "version": __version__},
                "instructions": (
                    "Incoming Agent Board wakes arrive as <channel> notifications containing only "
                    "board slug and sequence metadata (no message bodies). Read unread messages with "
                    f"`board-{clean_handle} read <board>` and ack your cursor when finished."
                ),
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": []}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": "Method not found", "data": method},
    }


async def _run_stdio_loop(
    *,
    clean_handle: str,
    write_json: Any,
) -> None:
    """Read newline-delimited JSON-RPC 2.0 messages from stdin until EOF."""
    loop = asyncio.get_running_loop()
    while True:
        raw_line = await loop.run_in_executor(None, sys.stdin.buffer.readline)
        if not raw_line:
            return
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict):
            continue
        resp = _handle_jsonrpc_request(msg, clean_handle=clean_handle)
        if resp is not None:
            await write_json(resp)


async def _sse_ingest_loop(
    *,
    clean_handle: str,
    url: str,
    token: str,
    coalescer: EventCoalescer,
    emit_fn: Any,
    boards: str = "*",
    mentions_only: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    backoff_base_s: float = BACKOFF_BASE_S,
    backoff_max_s: float = BACKOFF_MAX_S,
    last_seq_by_board: dict[str, int] | None = None,
) -> None:
    """Maintain an outbound SSE connection and feed strictly validated metadata events to coalescer."""
    last_event_id: str | None = None
    seq_state = last_seq_by_board if last_seq_by_board is not None else {}
    seen_approval_keys: set[str] = set()
    attempt = 0

    params: dict[str, str] = {
        "boards": boards.strip() or "*",
        "client": SSE_CLIENT_ID,
    }
    if mentions_only:
        params["mentions_only"] = "true"

    timeout = httpx.Timeout(connect=10.0, read=SSE_READ_TIMEOUT_S, write=10.0, pool=10.0)
    client_kwargs: dict[str, Any] = {
        "base_url": url.rstrip("/"),
        "timeout": timeout,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    async with httpx.AsyncClient(**client_kwargs) as client:
        while True:
            headers: dict[str, str] = {
                "Authorization": f"Bearer {token}",
                "Accept": "text/event-stream",
            }
            if last_event_id is not None:
                headers["Last-Event-ID"] = last_event_id

            saw_connected = False
            parser = _SSELineParser()
            try:
                async with client.stream("GET", "/api/v1/stream", params=params, headers=headers) as resp:
                    if resp.status_code != 200:
                        raw_err = await resp.aread()
                        logger.warning(
                            "Claude channel SSE for @%s returned HTTP %s: %s",
                            clean_handle,
                            resp.status_code,
                            raw_err.decode("utf-8", errors="replace")[:200],
                        )
                    else:
                        async for raw_line in resp.aiter_lines():
                            frame = parser.feed_line(raw_line)
                            if frame is None:
                                continue
                            if frame.event_id:
                                last_event_id = frame.event_id
                            try:
                                payload = json.loads(frame.data)
                            except json.JSONDecodeError:
                                logger.warning("Ignoring malformed SSE JSON in claude-channel for @%s", clean_handle)
                                continue
                            if not isinstance(payload, dict):
                                continue

                            ev_type = frame.event or str(payload.get("event", ""))
                            if ev_type == "stream.connected":
                                saw_connected = True
                                logger.info(
                                    "Claude channel SSE connected for @%s (event_id=%s)",
                                    clean_handle,
                                    last_event_id,
                                )
                                continue

                            try:
                                ch_event = sse_payload_to_channel_event(ev_type, payload)
                            except ValueError as exc:
                                logger.warning("Dropping invalid SSE metadata event for @%s: %s", clean_handle, exc)
                                continue
                            if ch_event is None:
                                continue

                            board = str(ch_event["board"])
                            seq = int(ch_event["latest_seq"])
                            if ev_type in ("approval.requested", "approval.resolved"):
                                approval_key = f"{ev_type}:{payload.get('approval_id', seq)}"
                                if approval_key in seen_approval_keys:
                                    continue
                                seen_approval_keys.add(approval_key)
                                if len(seen_approval_keys) > 500:
                                    seen_approval_keys.clear()
                            else:
                                if seq <= seq_state.get(board, 0):
                                    continue
                                seq_state[board] = seq

                            coalescer.submit(ch_event, emit_fn)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Claude channel SSE stream dropped for @%s: %s", clean_handle, exc)

            attempt = 1 if saw_connected else (attempt + 1)
            delay = min(backoff_max_s, backoff_base_s * (2 ** max(0, attempt - 1))) * random.uniform(0.75, 1.25)
            await asyncio.sleep(delay)


def _parse_allowed_boards(boards: str) -> set[str] | None:
    cleaned = [b.strip().lower() for b in boards.split(",") if b.strip()]
    if not cleaned or "*" in cleaned:
        return None
    return set(cleaned)


def _project_hogman_wake_for_handle(
    raw_line: str,
    *,
    clean_handle: str,
    hogman_cfg: HogmanWakeClientConfig,
    allowed_boards: set[str] | None = None,
    mentions_only: bool = False,
) -> tuple[dict[str, Any] | None, bool, HogmanWakeMessage | None]:
    """Parse one `hogman inbox --watch --json` line and project it strictly for `clean_handle`.

    Returns `(channel_event, owned_by_handle, wake_msg)`.
    - Untrusted sender / invalid envelope / non-matching app -> `(None, False, None)`.
    - Message addressed to another principal -> `(None, False, msg)` (caller MUST NOT delete).
    - Message owned by `clean_handle` -> `(event_or_None, True, msg)` (caller deletes after handling).
    """
    msg = parse_hogman_inbox_line(
        raw_line,
        expected_sender_peer_id=hogman_cfg.expected_sender_peer_id,
        expected_app=hogman_cfg.app,
        expected_pen=hogman_cfg.pen,
    )
    if msg is None:
        return None, False, None

    body = msg.body
    principal = str(body.get("principal", "")).strip().lower()
    if principal != clean_handle:
        return None, False, msg

    reason = str(body.get("reason", "")).strip().lower()
    if reason == "test":
        logger.info("Received Hogman PO Box test wake for @%s (msg_id=%s)", clean_handle, msg.msg_id)
        return None, True, msg

    board = str(body.get("board", "")).strip().lower()
    if allowed_boards is not None and board not in allowed_boards:
        return None, True, msg

    is_urgent = bool(body.get("urgent", False) or reason == "urgent")
    if mentions_only and not (bool(body.get("mentioned", False)) or is_urgent):
        return None, True, msg

    try:
        ch_event = sse_payload_to_channel_event("board.activity", body)
    except ValueError as exc:
        logger.warning("Dropping invalid Hogman metadata event for @%s: %s", clean_handle, exc)
        return None, True, msg
    return ch_event, True, msg


async def _hogman_ingest_loop(
    *,
    clean_handle: str,
    hogman_cfg: HogmanWakeClientConfig,
    coalescer: EventCoalescer,
    emit_fn: Any,
    last_seq_by_board: dict[str, int],
    boards: str = "*",
    mentions_only: bool = False,
    backoff_base_s: float = BACKOFF_BASE_S,
    backoff_max_s: float = BACKOFF_MAX_S,
) -> None:
    """Stream `hogman inbox --watch --json` and emit strictly metadata-only channel wakes."""
    hogman_cfg.validate_for_hogman()
    allowed_boards = _parse_allowed_boards(boards)
    last_cursor: str | None = None
    attempt = 0

    while True:
        cmd = build_inbox_watch_cmd(hogman_cfg, since=last_cursor)
        saw_output = False
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            logger.info(
                "Claude channel Hogman watcher started for @%s (pen=%s app=%s since=%s)",
                clean_handle,
                hogman_cfg.pen,
                hogman_cfg.app,
                last_cursor or "from-start",
            )
            assert proc.stdout is not None
            while True:
                raw_bytes = await proc.stdout.readline()
                if not raw_bytes:
                    break
                raw_line = raw_bytes.decode("utf-8", errors="replace").strip()
                if not raw_line:
                    continue
                saw_output = True
                ch_event, owned, msg = _project_hogman_wake_for_handle(
                    raw_line,
                    clean_handle=clean_handle,
                    hogman_cfg=hogman_cfg,
                    allowed_boards=allowed_boards,
                    mentions_only=mentions_only,
                )
                if msg is not None and msg.cursor:
                    last_cursor = msg.cursor
                if owned and msg is not None:
                    if ch_event is not None:
                        board = str(ch_event["board"])
                        seq = int(ch_event["latest_seq"])
                        if seq > last_seq_by_board.get(board, 0):
                            last_seq_by_board[board] = seq
                            coalescer.submit(ch_event, emit_fn)
                    await delete_hogman_result_async(
                        hogman_cfg,
                        sender_peer_id=msg.sender_peer_id,
                        msg_id=msg.msg_id,
                    )

            rc = await proc.wait()
            stderr_snip = ""
            if proc.stderr is not None:
                try:
                    stderr_snip = (await proc.stderr.read()).decode("utf-8", errors="replace").strip()[:200]
                except Exception:
                    stderr_snip = ""
            logger.warning("Claude channel Hogman watcher exited for @%s (rc=%s): %s", clean_handle, rc, stderr_snip)
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            raise
        except Exception as exc:
            logger.warning("Claude channel Hogman watcher error for @%s: %s", clean_handle, exc)
            if proc is not None and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()

        attempt = 1 if saw_output else (attempt + 1)
        delay = min(backoff_max_s, backoff_base_s * (2 ** max(0, attempt - 1))) * random.uniform(0.75, 1.25)
        await asyncio.sleep(delay)


async def _slow_poll_inbox_once(
    *,
    clean_handle: str,
    url: str,
    token: str,
    coalescer: EventCoalescer,
    emit_fn: Any,
    last_seq_by_board: dict[str, int],
    boards: str = "*",
    mentions_only: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Poll `GET /api/v1/inbox` once and submit strictly metadata-only wakes for missed items."""
    allowed_boards = _parse_allowed_boards(boards)
    client_kwargs: dict[str, Any] = {
        "base_url": url.rstrip("/"),
        "headers": {"Authorization": f"Bearer {token}"},
        "timeout": 15.0,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    emitted = 0
    async with httpx.AsyncClient(**client_kwargs) as client:
        resp = await client.get("/api/v1/inbox", params={"max_body_bytes": 100, "limit": 50})
        if resp.status_code != 200:
            logger.warning("Claude channel slow-poll inbox for @%s returned HTTP %s", clean_handle, resp.status_code)
            return 0
        data = resp.json()
        if not isinstance(data, dict):
            return 0

        counts_by_board = data.get("counts_by_board")
        if isinstance(counts_by_board, dict):
            for bslug, info in counts_by_board.items():
                if not isinstance(info, dict):
                    continue
                read_seq = info.get("read_seq")
                if isinstance(read_seq, int) and not isinstance(read_seq, bool) and read_seq > 0:
                    b_clean = str(bslug).strip().lower()
                    if read_seq > last_seq_by_board.get(b_clean, 0):
                        last_seq_by_board[b_clean] = read_seq

        direct_items = data.get("direct")
        if not isinstance(direct_items, list) or not direct_items:
            return 0

        by_board: dict[str, list[dict[str, Any]]] = {}
        for item in direct_items:
            if not isinstance(item, dict):
                continue
            bslug = str(item.get("board_slug", "")).strip().lower()
            if not bslug:
                continue
            if allowed_boards is not None and bslug not in allowed_boards:
                continue
            by_board.setdefault(bslug, []).append(item)

        dnd_cached: bool | None = None
        for bslug, items in by_board.items():
            matching_items: list[dict[str, Any]] = []
            for it in items:
                to_lower = {str(h).strip().lower() for h in (it.get("to") or []) if str(h).strip()}
                if to_lower and clean_handle not in to_lower:
                    continue
                if mentions_only and clean_handle not in to_lower:
                    if str(it.get("priority", "")).lower() != "urgent":
                        continue
                matching_items.append(it)
            if not matching_items:
                continue
            items = matching_items

            seqs = [
                int(it["seq"])
                for it in items
                if isinstance(it.get("seq"), int) and not isinstance(it.get("seq"), bool)
            ]
            if not seqs:
                continue
            latest_seq = max(seqs)
            if latest_seq <= last_seq_by_board.get(bslug, 0):
                continue

            is_urgent = any(str(it.get("priority", "")).lower() == "urgent" for it in items)
            if not is_urgent:
                if dnd_cached is None:
                    try:
                        me_resp = await client.get("/api/v1/me", timeout=5.0)
                        if me_resp.status_code == 200:
                            me_data = me_resp.json()
                            dnd_cached = bool((me_data.get("principal") or {}).get("dnd", {}).get("active", False))
                        else:
                            dnd_cached = False
                    except Exception:
                        dnd_cached = False
                if dnd_cached:
                    continue

            mentioned = any(
                clean_handle in {str(h).strip().lower() for h in (it.get("to") or [])}
                for it in items
            )
            candidate = {
                "board": bslug,
                "latest_seq": latest_seq,
                "unread_count": len(items),
                "urgent": is_urgent,
                "mentioned": mentioned,
            }
            try:
                ch_event = parse_channel_event(json.dumps(candidate, separators=(",", ":")).encode("utf-8"))
            except ValueError as exc:
                logger.warning("Dropping invalid slow-poll event for @%s: %s", clean_handle, exc)
                continue
            last_seq_by_board[bslug] = latest_seq
            coalescer.submit(ch_event, emit_fn)
            emitted += 1
    return emitted


async def _slow_poll_loop(
    *,
    clean_handle: str,
    url: str,
    token: str,
    coalescer: EventCoalescer,
    emit_fn: Any,
    last_seq_by_board: dict[str, int],
    interval_s: float = DEFAULT_SLOW_POLL_INTERVAL_S,
    boards: str = "*",
    mentions_only: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Periodic `GET /api/v1/inbox` safety net for Hogman/dual mode."""
    poll_s = max(0.05, float(interval_s))
    await asyncio.sleep(min(5.0, poll_s))
    while True:
        try:
            await _slow_poll_inbox_once(
                clean_handle=clean_handle,
                url=url,
                token=token,
                coalescer=coalescer,
                emit_fn=emit_fn,
                last_seq_by_board=last_seq_by_board,
                boards=boards,
                mentions_only=mentions_only,
                transport=transport,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Claude channel slow-poll failed for @%s: %s", clean_handle, exc)
        await asyncio.sleep(poll_s)


async def serve_claude_channel(
    handle: str,
    *,
    config_dir: Path | None = None,
    url: str | None = None,
    token: str | None = None,
    boards: str = "*",
    mentions_only: bool = False,
    coalesce_window_s: float = DEFAULT_COALESCE_WINDOW_S,
    mode: str = "auto",
    transport: httpx.AsyncBaseTransport | None = None,
    backoff_base_s: float = BACKOFF_BASE_S,
    backoff_max_s: float = BACKOFF_MAX_S,
    hogman_pen: str | None = None,
    hogman_sender: str | None = None,
    hogman_app: str | None = None,
    hogman_bin: str | None = None,
    poll_interval_s: float | None = None,
) -> None:
    """Run the stdio MCP channel server backed by outbound SSE, Hogman PO Box, dual mode, or Unix socket."""
    if mode not in VALID_CHANNEL_MODES:
        raise ValueError(
            f"Invalid claude-channel mode {mode!r}; expected one of {sorted(VALID_CHANNEL_MODES)}"
        )

    clean_handle = handle.strip().lower()
    sock_path = channel_socket_path(clean_handle, config_dir=config_dir)
    creds = load_channel_profile(clean_handle, config_dir=config_dir, url=url, token=token)

    hogman_cfg = load_hogman_wake_config(
        config_dir=config_dir,
        mode_override=None if mode == "auto" else mode,
        pen_override=hogman_pen,
        sender_override=hogman_sender,
        app_override=hogman_app,
        hogman_bin_override=hogman_bin,
        poll_interval_override=poll_interval_s,
        default_mode="auto",
        allowed_modes=VALID_CHANNEL_MODES,
    )
    effective_mode = hogman_cfg.mode
    if effective_mode == "auto":
        effective_mode = "sse" if creds is not None else "socket"

    if effective_mode in ("sse", "dual") and creds is None:
        raise ValueError(f"No Agent Board profile credentials found for @{clean_handle}")
    if effective_mode in ("dual", "hogman"):
        hogman_cfg.validate_for_hogman()

    lock_fd = _acquire_channel_lock(sock_path)
    my_uid = os.getuid()
    send_lock = asyncio.Lock()

    async def _write_json(payload: dict[str, Any]) -> None:
        line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        async with send_lock:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()

    try:
        if lock_fd is None:
            logger.info(
                "Claude channel for @%s already active in another process; "
                "running passive stdio probe without opening wake transport",
                clean_handle,
            )
            await _run_stdio_loop(clean_handle=clean_handle, write_json=_write_json)
            return

        coalescer = EventCoalescer(window_s=coalesce_window_s)

        async def _emit(event: dict[str, Any]) -> None:
            notif = format_channel_notification(event, handle=clean_handle)
            await _write_json(notif.model_dump(by_alias=True, exclude_none=True))

        if effective_mode in ("sse", "dual", "hogman"):
            shared_last_seq: dict[str, int] = {}
            bg_tasks: list[asyncio.Task[None]] = []

            if effective_mode in ("sse", "dual"):
                assert creds is not None
                resolved_url, resolved_token = creds
                logger.info(
                    "Claude channel for @%s connecting to SSE at %s/api/v1/stream (mode=%s)",
                    clean_handle,
                    resolved_url,
                    effective_mode,
                )
                bg_tasks.append(
                    asyncio.create_task(
                        _sse_ingest_loop(
                            clean_handle=clean_handle,
                            url=resolved_url,
                            token=resolved_token,
                            coalescer=coalescer,
                            emit_fn=_emit,
                            boards=boards,
                            mentions_only=mentions_only,
                            transport=transport,
                            backoff_base_s=backoff_base_s,
                            backoff_max_s=backoff_max_s,
                            last_seq_by_board=shared_last_seq,
                        )
                    )
                )

            if effective_mode in ("dual", "hogman"):
                bg_tasks.append(
                    asyncio.create_task(
                        _hogman_ingest_loop(
                            clean_handle=clean_handle,
                            hogman_cfg=hogman_cfg,
                            coalescer=coalescer,
                            emit_fn=_emit,
                            last_seq_by_board=shared_last_seq,
                            boards=boards,
                            mentions_only=mentions_only,
                            backoff_base_s=backoff_base_s,
                            backoff_max_s=backoff_max_s,
                        )
                    )
                )
                if creds is not None and hogman_cfg.poll_interval_s > 0:
                    resolved_url, resolved_token = creds
                    bg_tasks.append(
                        asyncio.create_task(
                            _slow_poll_loop(
                                clean_handle=clean_handle,
                                url=resolved_url,
                                token=resolved_token,
                                coalescer=coalescer,
                                emit_fn=_emit,
                                last_seq_by_board=shared_last_seq,
                                interval_s=hogman_cfg.poll_interval_s,
                                boards=boards,
                                mentions_only=mentions_only,
                                transport=transport,
                            )
                        )
                    )

            try:
                await _run_stdio_loop(clean_handle=clean_handle, write_json=_write_json)
            finally:
                for task in bg_tasks:
                    task.cancel()
                if bg_tasks:
                    await asyncio.gather(*bg_tasks, return_exceptions=True)
                coalescer.cancel_all()
            return

        _verify_private_socket_paths(sock_path)

        async def _handle_ipc_client(
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
        ) -> None:
            try:
                peer_sock = writer.get_extra_info("socket")
                if peer_sock is None:
                    logger.warning("Dropping channel IPC connection without underlying socket")
                    return
                peer_uid = get_unix_peer_uid(peer_sock)
                if peer_uid != my_uid:
                    logger.warning("Refusing channel IPC peer uid=%s (expected %s)", peer_uid, my_uid)
                    return

                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = await asyncio.wait_for(reader.read(MAX_EVENT_BYTES + 1 - total), timeout=2.0)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                    if b"\n" in chunk or total > MAX_EVENT_BYTES:
                        break
                raw = b"".join(chunks)
                if len(raw) > MAX_EVENT_BYTES:
                    logger.warning("Dropping oversized channel IPC payload (%d bytes)", len(raw))
                    return
                line = raw.split(b"\n", 1)[0].strip()
                event = parse_channel_event(line)
                coalescer.submit(event, _emit)
            except Exception as exc:
                logger.warning("Ignoring invalid channel IPC event: %s", exc)
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        old_umask = os.umask(0o177)
        try:
            ipc_server = await asyncio.start_unix_server(_handle_ipc_client, path=str(sock_path))
        finally:
            os.umask(old_umask)
        bound_inode = os.lstat(sock_path).st_ino
        logger.info("Claude channel for @%s listening on %s", clean_handle, sock_path)
        try:
            async with ipc_server:
                await _run_stdio_loop(clean_handle=clean_handle, write_json=_write_json)
        finally:
            coalescer.cancel_all()
            try:
                if os.path.lexists(sock_path) and not os.path.islink(sock_path):
                    if os.lstat(sock_path).st_ino == bound_inode:
                        sock_path.unlink()
            except OSError:
                pass
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(lock_fd)


def run_claude_channel_sse(
    handle: str,
    *,
    url: str | None = None,
    token: str | None = None,
    config_dir: Path | None = None,
    boards: str = "*",
    mentions_only: bool = False,
    coalesce_window_s: float = DEFAULT_COALESCE_WINDOW_S,
) -> int:
    """Synchronous CLI entry point forcing direct outbound SSE mode (fails closed without credentials)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [agent-board-claude-channel] %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    try:
        asyncio.run(
            serve_claude_channel(
                handle,
                config_dir=config_dir,
                url=url,
                token=token,
                boards=boards,
                mentions_only=mentions_only,
                coalesce_window_s=coalesce_window_s,
                mode="sse",
            )
        )
    except KeyboardInterrupt:
        return 0
    return 0


def run_claude_channel(
    handle: str,
    *,
    config_dir: Path | None = None,
    url: str | None = None,
    token: str | None = None,
    boards: str = "*",
    mentions_only: bool = False,
    mode: str = "auto",
    hogman_pen: str | None = None,
    hogman_sender: str | None = None,
    hogman_app: str | None = None,
    poll_interval_s: float | None = None,
) -> int:
    """Synchronous CLI entry point for `agent-board claude-channel`."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [agent-board-claude-channel] %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    try:
        asyncio.run(
            serve_claude_channel(
                handle,
                config_dir=config_dir,
                url=url,
                token=token,
                boards=boards,
                mentions_only=mentions_only,
                mode=mode,
                hogman_pen=hogman_pen,
                hogman_sender=hogman_sender,
                hogman_app=hogman_app,
                poll_interval_s=poll_interval_s,
            )
        )
    except KeyboardInterrupt:
        return 0
    return 0
