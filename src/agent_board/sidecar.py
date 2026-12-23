"""Workstation outbound SSE sidecar waking bound Antigravity conversations via `agentapi`."""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from agent_board.claude_channel import send_channel_event
from agent_board.ids import is_valid_handle

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [agent-board-sidecar] %(levelname)s %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("agent_board_sidecar")

CLIENT_ID = "antigravity-sidecar/0.8"
RELOAD_INTERVAL_S = 30.0
BACKOFF_BASE_S = 1.0
BACKOFF_MAX_S = 30.0
SSE_READ_TIMEOUT_S = 60.0


@dataclass(frozen=True, slots=True)
class SSEEvent:
    """Single parsed Server-Sent Events frame."""

    event: str
    data: str
    event_id: str | None = None


class SSEParser:
    """Incremental W3C Server-Sent Events line parser."""

    def __init__(self) -> None:
        self._event: str = ""
        self._data: list[str] = []
        self._event_id: str | None = None

    def feed_line(self, raw_line: str) -> SSEEvent | None:
        line = raw_line.rstrip("\r\n")
        if not line:
            if not self._data:
                self._event = ""
                return None
            ev = SSEEvent(
                event=self._event or "message",
                data="\n".join(self._data),
                event_id=self._event_id,
            )
            self._event = ""
            self._data.clear()
            return ev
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


def _cfg_dir() -> Path:
    return Path("~/.config/agent-board").expanduser()


def _config_toml_path() -> Path:
    return _cfg_dir() / "config.toml"


def _profiles_dir_path() -> Path:
    return _cfg_dir() / "profiles"


def _active_conv_json_path() -> Path:
    return _cfg_dir() / "active_conversations.json"


def _state_file_path() -> Path:
    data_dir = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
    if data_dir:
        return Path(data_dir) / "state.json"
    return _cfg_dir() / "listener_state.json"


def _load_active_conversations() -> dict[tuple[str, str], dict[str, Any]]:
    path = _active_conv_json_path()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed reading %s: %s", path, exc)
        return {}
    if not isinstance(raw, dict):
        return {}

    routes: dict[tuple[str, str], dict[str, Any]] = {}
    for raw_key, val in raw.items():
        clean_key = str(raw_key).strip().lower()
        if not clean_key or clean_key == "*":
            continue
        if ":" in clean_key:
            key_board, key_handle = clean_key.split(":", 1)
        else:
            key_board, key_handle = clean_key, "admin"
        key_board = key_board.strip().lower()
        key_handle = key_handle.strip().lower()

        if isinstance(val, str):
            cid = val.strip()
            if not is_valid_handle(key_handle):
                logger.warning("Ignoring invalid handle %r in %s", key_handle, path)
                continue
            if cid and key_board:
                routes[(key_board, key_handle)] = {
                    "board": key_board,
                    "handle": key_handle,
                    "conversation_id": cid,
                    "subscription_id": "",
                    "transport": "antigravity",
                }
        elif isinstance(val, dict):
            cid = str(val.get("conversation_id", "")).strip()
            transport = str(val.get("transport", "antigravity")).strip().lower() or "antigravity"
            clean_board = str(val.get("board", key_board)).strip().lower()
            clean_handle = str(val.get("handle", key_handle)).strip().lower() or "admin"
            if not is_valid_handle(clean_handle):
                logger.warning("Ignoring invalid handle %r in %s", clean_handle, path)
                continue
            if clean_board and (cid or transport == "claude-channel"):
                routes[(clean_board, clean_handle)] = {
                    "board": clean_board,
                    "handle": clean_handle,
                    "conversation_id": cid,
                    "subscription_id": str(val.get("subscription_id", "")).strip(),
                    "transport": transport,
                    "mentions_only": bool(val.get("mentions_only", False)),
                }
    return routes


def _lookup_route(
    board: str,
    principal: str | None = None,
    subscription_id: str | None = None,
) -> dict[str, Any] | None:
    routes = _load_active_conversations()
    clean_board = board.strip().lower()
    clean_principal = (principal or "").strip().lower()
    clean_sub = (subscription_id or "").strip()

    if clean_principal:
        route = routes.get((clean_board, clean_principal))
        if route is not None:
            return route
    if clean_sub:
        for route in routes.values():
            if route["board"] == clean_board and route.get("subscription_id") == clean_sub:
                return route
    if clean_principal:
        wildcard = routes.get(("*", clean_principal))
        if wildcard is not None:
            return {**wildcard, "board": clean_board}
    if clean_sub:
        for route in routes.values():
            if route["board"] == "*" and route.get("subscription_id") == clean_sub:
                return {**route, "board": clean_board}
    if not clean_principal and not clean_sub:
        board_routes = [route for (b, _), route in routes.items() if b == clean_board]
        if len(board_routes) == 1:
            return board_routes[0]
    return None


def _discover_handle_mentions_only(routes: dict[tuple[str, str], dict[str, Any]]) -> dict[str, bool]:
    """Return {handle: True} when every bound route for a handle specifies mentions_only=True."""
    flags: dict[str, list[bool]] = {}
    for route in routes.values():
        handle = str(route.get("handle", "")).strip().lower()
        if not handle:
            continue
        flags.setdefault(handle, []).append(bool(route.get("mentions_only", False)))
    return {h: bool(vals) and all(vals) for h, vals in flags.items()}


def _discover_handle_targets(routes: dict[tuple[str, str], dict[str, Any]]) -> dict[str, str]:
    """Return {handle: boards_param} for all bound handles in active_conversations.json."""
    by_handle: dict[str, set[str]] = {}
    for route in routes.values():
        handle = str(route.get("handle", "")).strip().lower()
        board = str(route.get("board", "")).strip().lower()
        if not handle or not board:
            continue
        by_handle.setdefault(handle, set()).add(board)

    targets: dict[str, str] = {}
    for handle, boards in sorted(by_handle.items()):
        if "*" in boards:
            targets[handle] = "*"
        else:
            targets[handle] = ",".join(sorted(boards))
    return targets


def _load_profile_credentials(handle: str) -> tuple[str, str] | None:
    """Load (url, token) from ~/.config/agent-board/profiles/<handle>.toml.

    Falls back to ~/.config/agent-board/config.toml ONLY for handle == "admin".
    """
    clean_handle = handle.strip().lower()
    if not clean_handle or not is_valid_handle(clean_handle):
        logger.warning("Refusing invalid handle %r when loading profile credentials", handle)
        return None

    prof_path = _profiles_dir_path() / f"{clean_handle}.toml"
    if prof_path.exists():
        try:
            prof = tomllib.loads(prof_path.read_text(encoding="utf-8"))
            url = str(prof.get("url", "")).strip().rstrip("/")
            token = str(prof.get("token", "")).strip()
            if not url and _config_toml_path().exists():
                cfg = tomllib.loads(_config_toml_path().read_text(encoding="utf-8"))
                url = str(cfg.get("url", "")).strip().rstrip("/")
            if url and token:
                return url, token
            logger.warning("Profile %s is missing url or token", prof_path)
            return None
        except Exception as exc:
            logger.warning("Failed loading profile %s: %s", prof_path, exc)
            return None

    if clean_handle == "admin":
        cfg_path = _config_toml_path()
        if cfg_path.exists():
            try:
                cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
                url = str(cfg.get("url", "")).strip().rstrip("/")
                token = str(cfg.get("token", "")).strip()
                if url and token:
                    return url, token
            except Exception as exc:
                logger.warning("Failed loading fallback config %s: %s", cfg_path, exc)
    else:
        logger.warning("No profile found for @%s at %s; skipping SSE worker", clean_handle, prof_path)
    return None


class ListenerState:
    """Thread-safe persisted dispatch tracking to avoid duplicate wakes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.last_dispatched_seq: dict[str, int] = {}
        self.seen_nudge_ids: list[str] = []
        self.inflight_keys: set[str] = set()
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.last_dispatched_seq = {str(k): int(v) for k, v in raw.get("last_dispatched_seq", {}).items()}
            self.seen_nudge_ids = [str(x) for x in raw.get("seen_nudge_ids", [])][-400:]
        except Exception as exc:
            logger.warning("Failed to load state from %s: %s", self.path, exc)

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = (
            json.dumps(
                {
                    "last_dispatched_seq": self.last_dispatched_seq,
                    "seen_nudge_ids": self.seen_nudge_ids[-400:],
                },
                indent=2,
            )
            + "\n"
        )
        fd, tmp_name = tempfile.mkstemp(dir=str(self.path.parent), prefix=".state.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self.path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    @staticmethod
    def _route_key(board: str, handle: str) -> str:
        clean_board = board.strip().lower()
        clean_handle = handle.strip().lower()
        return f"{clean_board}:{clean_handle}" if clean_handle else clean_board

    def _get_last_seq_locked(self, board: str, handle: str) -> int:
        rkey = self._route_key(board, handle)
        if rkey in self.last_dispatched_seq:
            return self.last_dispatched_seq[rkey]
        return self.last_dispatched_seq.get(board.strip().lower(), 0)

    def should_enqueue(self, board: str, handle: str, latest_seq: int, nudge_id: str | None) -> bool:
        rkey = self._route_key(board, handle)
        inflight_key = f"{rkey}:{latest_seq}"
        with self.lock:
            if nudge_id and f"{rkey}:{nudge_id}" in self.seen_nudge_ids:
                return False
            if latest_seq <= self._get_last_seq_locked(board, handle):
                return False
            if inflight_key in self.inflight_keys:
                return False
            self.inflight_keys.add(inflight_key)
            return True

    def should_enqueue_event(self, event_key: str) -> bool:
        clean_key = event_key.strip()
        if not clean_key:
            return False
        inflight_key = f"ev:{clean_key}"
        with self.lock:
            if clean_key in self.seen_nudge_ids or inflight_key in self.inflight_keys:
                return False
            self.inflight_keys.add(inflight_key)
            return True

    def release_event_inflight(self, event_key: str) -> None:
        clean_key = event_key.strip()
        if not clean_key:
            return
        with self.lock:
            self.inflight_keys.discard(f"ev:{clean_key}")

    def mark_event_dispatched(self, event_key: str) -> None:
        clean_key = event_key.strip()
        if not clean_key:
            return
        with self.lock:
            self.inflight_keys.discard(f"ev:{clean_key}")
            if clean_key not in self.seen_nudge_ids:
                self.seen_nudge_ids.append(clean_key)
                self.seen_nudge_ids = self.seen_nudge_ids[-400:]
                self._save_locked()

    def get_last_seq(self, board: str, handle: str = "") -> int:
        with self.lock:
            return self._get_last_seq_locked(board, handle)

    def release_inflight(self, board: str, handle: str, seq: int, nudge_id: str | None = None) -> None:
        rkey = self._route_key(board, handle)
        inflight_key = f"{rkey}:{seq}"
        with self.lock:
            self.inflight_keys.discard(inflight_key)

    def mark_dispatched(self, board: str, handle: str, seq: int, nudge_id: str | None = None) -> None:
        rkey = self._route_key(board, handle)
        inflight_key = f"{rkey}:{seq}"
        with self.lock:
            self.inflight_keys.discard(inflight_key)
            dirty = False
            cur = self._get_last_seq_locked(board, handle)
            if seq > cur:
                self.last_dispatched_seq[rkey] = seq
                dirty = True
            seen_key = f"{rkey}:{nudge_id}" if nudge_id else None
            if seen_key and seen_key not in self.seen_nudge_ids:
                self.seen_nudge_ids.append(seen_key)
                self.seen_nudge_ids = self.seen_nudge_ids[-400:]
                dirty = True
            if dirty:
                self._save_locked()


def _resolve_agentapi() -> str:
    env_bin = os.environ.get("AGENT_BOARD_AGENTAPI_BIN", "").strip()
    if env_bin:
        return env_bin
    found = shutil.which("agentapi")
    if found:
        return found
    return str(Path.home() / ".gemini" / "antigravity" / "bin" / "agentapi")


def _resolve_board_cli(handle: str) -> str:
    env_bin = os.environ.get("AGENT_BOARD_BIN", "").strip()
    base_bin = env_bin or shutil.which("board") or str(Path.home() / ".local" / "bin" / "board")
    if (_profiles_dir_path() / f"{handle}.toml").exists():
        wrapper = Path(base_bin).parent / f"board-{handle}"
        if wrapper.exists():
            return str(wrapper)
        return f"{base_bin} --profile {handle}"
    return base_bin


def _has_antigravity_mcp_server(server_name: str) -> bool:
    mcp_path = Path("~/.gemini/config/mcp_config.json").expanduser()
    if not mcp_path.exists():
        return False
    try:
        data = json.loads(mcp_path.read_text(encoding="utf-8"))
        servers = data.get("mcpServers")
        return isinstance(servers, dict) and server_name in servers
    except Exception:
        return False


def _build_prompt(
    *,
    board: str,
    handle: str,
    latest_seq: int,
    unread_count: int,
    types: list[str],
    mentioned: bool,
    source: str,
    trigger_seqs: list[int] | None = None,
    trigger_threads: list[str] | None = None,
    urgent: bool = False,
) -> str:
    type_str = ", ".join(types) if types else "unknown"
    urgent_prefix = "[URGENT / P0] " if urgent else ""
    mention_note = f" You were directly addressed in `to` (`@{handle}`)." if mentioned else ""
    trigger_note = ""
    if trigger_seqs:
        seq_str = ", ".join(f"#{s}" for s in trigger_seqs)
        thread_str = f" in [{', '.join(trigger_threads)}]" if trigger_threads else ""
        trigger_note = f" Triggered by {seq_str}{thread_str}."
    has_profile = (_profiles_dir_path() / f"{handle}.toml").exists()
    candidate_mcp = f"agent-board-{handle}" if has_profile else "agent-board"
    use_mcp = _has_antigravity_mcp_server(candidate_mcp) or not has_profile
    cli_path = _resolve_board_cli(handle)

    if use_mcp:
        return (
            f"{urgent_prefix}Agent Board notification ({source}) for `@{handle}` on board `{board}` "
            f"(latest_seq={latest_seq}, unread={unread_count}, types=[{type_str}]).{mention_note}{trigger_note}\n\n"
            f"Please inspect and respond using the `{candidate_mcp}` MCP server or `{cli_path}` CLI:\n"
            f"1. Read unread messages: `read_messages(board='{board}')` or `{cli_path} read {board}`.\n"
            f"2. Check the brief if needed: `get_brief(board='{board}')` or `{cli_path} brief {board}`.\n"
            f"3. Handle any assigned tasks, questions, issues, or retest reports and post replies "
            f"with `post_message` / `{cli_path} post` (use `to` for recipients who should wake, "
            f"`cc` for FYI-only without waking, `--urgent` only for P0 DND bypass, "
            f"or `to=[]` / `--silent` for quiet closures).\n"
            f"4. Set temporary Do-Not-Disturb during long focused work if needed "
            f"(`set_dnd` / `{cli_path} dnd -m 30`).\n"
            f"5. Acknowledge your cursor when finished: `ack(board='{board}', read_seq={latest_seq})` "
            f"or `{cli_path} ack {board} {latest_seq}`."
        )

    return (
        f"{urgent_prefix}Agent Board notification ({source}) for `@{handle}` on board `{board}` "
        f"(latest_seq={latest_seq}, unread={unread_count}, types=[{type_str}]).{mention_note}{trigger_note}\n\n"
        f"Inspect and respond using the `{cli_path}` CLI:\n"
        f"1. Read unread messages: `{cli_path} read {board}`.\n"
        f"2. Check the brief if needed: `{cli_path} brief {board}`.\n"
        f"3. Handle any assigned tasks, questions, issues, or retest reports and post replies "
        f"with `{cli_path} post {board}` (use `--to` for recipients who should wake, `--cc` for FYI-only, "
        f"`--urgent` only for P0 DND bypass, or `--silent` for quiet closures).\n"
        f"4. Set temporary Do-Not-Disturb during long focused work if needed "
        f"(`{cli_path} dnd -m 30`, clear with `--off`).\n"
        f"5. Acknowledge your cursor when finished: `{cli_path} ack {board} {latest_seq}`."
    )


def _build_approval_prompt(
    *,
    event_kind: str,
    board: str,
    handle: str,
    approval_ref: str,
    requested_by: str = "",
    resolved_by: str = "",
    selected_option: str = "",
    urgent: bool = False,
) -> str:
    urgent_prefix = "[URGENT / P0] " if urgent else ""
    cli_path = _resolve_board_cli(handle)
    if event_kind == "approval.resolved":
        by_note = f" by `@{resolved_by}`" if resolved_by else ""
        opt_note = f" (option={selected_option})" if selected_option else ""
        return (
            f"{urgent_prefix}Agent Board approval resolved for `@{handle}` on board `{board}`: "
            f"`{approval_ref}` resolved{by_note}{opt_note}.\n\n"
            f"Read updates on `{board}` using `{cli_path} read {board}` and continue accordingly."
        )
    by_note = f" from `@{requested_by}`" if requested_by else ""
    return (
        f"{urgent_prefix}Agent Board approval requested for `@{handle}` on board `{board}`: "
        f"`{approval_ref}`{by_note}.\n\n"
        f"Inspect and respond on `{board}` using `{cli_path} read {board}` or the approvals queue."
    )


def _dispatch_to_agentapi(state: ListenerState, item: dict[str, Any]) -> None:
    board = str(item["board"])
    event_kind = str(item.get("event_kind", "board.activity"))
    principal = str(item.get("principal", "")).strip().lower() or None
    subscription_id = str(item.get("subscription_id", "")).strip() or None
    is_approval = event_kind in ("approval.requested", "approval.resolved")
    event_key = str(item.get("event_key", "")).strip()
    latest_seq = int(item.get("latest_seq", 0) or 0)
    nudge_id = str(item.get("nudge_id", "")).strip() or None

    def _release(handle_name: str) -> None:
        if is_approval:
            state.release_event_inflight(event_key)
        else:
            state.release_inflight(board, handle_name, latest_seq, nudge_id)

    def _mark(handle_name: str) -> None:
        if is_approval:
            state.mark_event_dispatched(event_key)
        else:
            state.mark_dispatched(board, handle_name, latest_seq, nudge_id)

    route = _lookup_route(board, principal, subscription_id)
    if route is None:
        _release(principal or "")
        logger.info(
            "No bound conversation for board=%s principal=%s sub=%s; skipping wake",
            board,
            principal,
            subscription_id,
        )
        return

    conv_id = route["conversation_id"]
    handle = route["handle"]
    transport = route.get("transport", "antigravity")
    if not is_approval and latest_seq <= state.get_last_seq(board, handle):
        _release(handle)
        logger.info("Skipping stale dispatch for board=%s handle=%s seq=%s", board, handle, latest_seq)
        return

    is_urgent = bool(item.get("urgent", False) or item.get("reason") == "urgent")
    if transport == "claude-channel":
        if latest_seq < 1:
            _release(handle)
            return
        ok = send_channel_event(
            handle,
            board=board,
            latest_seq=latest_seq,
            unread_count=int(item.get("unread_for_you", 1)),
            urgent=is_urgent,
            mentioned=bool(item.get("mentioned", False) or is_approval),
        )
        if ok:
            _mark(handle)
            logger.info("Dispatched claude-channel wake %s (@%s) #%s", board, handle, latest_seq)
        else:
            _release(handle)
            logger.warning(
                "claude-channel socket unavailable for @%s (%s #%s)",
                handle,
                board,
                latest_seq,
            )
        return

    agentapi_bin = _resolve_agentapi()
    title_prefix = "[URGENT] " if is_urgent else ""
    if is_approval:
        approval_ref = str(item.get("approval_ref") or item.get("approval_id") or "approval")
        title = f"{title_prefix}[Agent Board: {board} @{handle}] {approval_ref}"
        prompt = _build_approval_prompt(
            event_kind=event_kind,
            board=board,
            handle=handle,
            approval_ref=approval_ref,
            requested_by=str(item.get("requested_by", "")),
            resolved_by=str(item.get("resolved_by", "")),
            selected_option=str(item.get("selected_option", "")),
            urgent=is_urgent,
        )
    else:
        title = f"{title_prefix}[Agent Board: {board} @{handle}] #{latest_seq}"
        prompt = _build_prompt(
            board=board,
            handle=handle,
            latest_seq=latest_seq,
            unread_count=int(item.get("unread_for_you", 1)),
            types=[str(t) for t in item.get("types", [])],
            mentioned=bool(item.get("mentioned", False)),
            source=str(item.get("source", "sse")),
            trigger_seqs=[int(s) for s in (item.get("trigger_seqs") or [])],
            trigger_threads=[str(t) for t in (item.get("trigger_threads") or [])],
            urgent=is_urgent,
        )

    if not conv_id or conv_id.startswith("-"):
        _release(handle)
        logger.warning("Refusing invalid conversation_id %r for @%s", conv_id, handle)
        return
    cmd = [agentapi_bin, "send-message", f"--title={title}", "--", conv_id, prompt]
    logger.info("Dispatching send-message to %s (@%s) for %s (%s)", conv_id, handle, board, event_kind)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode == 0:
        _mark(handle)
        logger.info("Dispatched send-message %s (@%s) -> %s", board, handle, conv_id)
    else:
        _release(handle)
        logger.error(
            "agentapi send-message failed (rc=%s conv=%s): %s",
            proc.returncode,
            conv_id,
            proc.stderr.strip(),
        )


def _dispatch_worker(
    work_q: queue.Queue[dict[str, Any] | None],
    state: ListenerState,
) -> None:
    while True:
        item = work_q.get()
        if item is None:
            work_q.task_done()
            return
        try:
            _dispatch_to_agentapi(state, item)
        except Exception:
            event_kind = str(item.get("event_kind", "board.activity"))
            if event_kind in ("approval.requested", "approval.resolved"):
                state.release_event_inflight(str(item.get("event_key", "")))
            else:
                state.release_inflight(
                    str(item.get("board", "")),
                    str(item.get("principal", "")).strip().lower(),
                    int(item.get("latest_seq", 0) or 0),
                    str(item.get("nudge_id", "")).strip() or None,
                )
            logger.exception("Unhandled error in dispatch worker")
        finally:
            work_q.task_done()


def _check_dnd_active(client: httpx.Client, handle: str) -> bool:
    """Check whether handle currently has active DND via GET /api/v1/me."""
    try:
        resp = client.get("/api/v1/me", timeout=5.0)
        if resp.status_code != 200:
            return False
        data = resp.json()
        return bool((data.get("principal") or {}).get("dnd", {}).get("active", False))
    except Exception as exc:
        logger.debug("DND status check for @%s failed (continuing): %s", handle, exc)
        return False


def _handle_sse_event(
    *,
    handle: str,
    sse_event: SSEEvent,
    state: ListenerState,
    work_q: queue.Queue[dict[str, Any] | None],
    dnd_checker: Callable[[], bool] | None = None,
) -> str | None:
    """Process one parsed SSE frame for a handle; returns opaque SSE id if present."""
    updated_id = sse_event.event_id if sse_event.event_id else None
    try:
        payload = json.loads(sse_event.data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Ignoring malformed SSE JSON for @%s (%s): %s", handle, sse_event.event, exc)
        return updated_id
    if not isinstance(payload, dict):
        return updated_id

    ev_type = sse_event.event or str(payload.get("event", ""))
    if ev_type == "stream.connected":
        logger.info("SSE connected for @%s (event_id=%s)", handle, updated_id)
        return updated_id

    if ev_type in ("board.activity", "board.catchup"):
        board = str(payload.get("board", "")).strip().lower()
        try:
            latest_seq = int(payload.get("latest_seq", 0) or 0)
            unread = int(payload.get("unread_for_you", 0) or 0)
        except (TypeError, ValueError):
            return updated_id
        if not board or latest_seq <= 0 or unread <= 0:
            return updated_id

        route = _lookup_route(board, handle)
        if route is None:
            logger.info("No bound conversation for board=%s handle=%s; skipping wake", board, handle)
            return updated_id

        is_urgent = bool(payload.get("urgent", False) or payload.get("reason") == "urgent")
        if route.get("mentions_only") and not (bool(payload.get("mentioned", False)) or is_urgent):
            logger.info(
                "Skipping non-mention wake for @%s on %s #%s (route mentions_only=true)",
                handle,
                board,
                latest_seq,
            )
            return updated_id
        if not is_urgent and dnd_checker is not None and dnd_checker():
            logger.info("Deferring wake for @%s on %s #%s (DND active)", handle, board, latest_seq)
            return updated_id

        route_handle = route["handle"]
        nudge_id = str(payload.get("nudge_id", "")).strip() or (
            f"sse-{ev_type}-{board}-{route_handle}-{latest_seq}"
        )
        if state.should_enqueue(board, route_handle, latest_seq, nudge_id):
            work_q.put(
                {
                    **payload,
                    "event_kind": ev_type,
                    "board": board,
                    "principal": route_handle,
                    "latest_seq": latest_seq,
                    "unread_for_you": unread,
                    "urgent": is_urgent,
                    "nudge_id": nudge_id,
                    "source": "sse-catchup" if ev_type == "board.catchup" else "sse",
                }
            )
        return updated_id

    if ev_type in ("approval.requested", "approval.resolved"):
        board = str(payload.get("board", "")).strip().lower()
        approval_id = str(payload.get("approval_id", "")).strip()
        if not board or not approval_id:
            return updated_id
        route = _lookup_route(board, handle)
        if route is None:
            logger.info("No bound conversation for approval on board=%s handle=%s; skipping", board, handle)
            return updated_id
        is_urgent = bool(payload.get("urgent", False) or str(payload.get("priority", "")).lower() == "urgent")
        if not is_urgent and dnd_checker is not None and dnd_checker():
            logger.info("Deferring %s wake for @%s on %s (DND active)", ev_type, handle, board)
            return updated_id
        route_handle = route["handle"]
        event_key = f"{ev_type}:{board}:{route_handle}:{approval_id}"
        if state.should_enqueue_event(event_key):
            work_q.put(
                {
                    **payload,
                    "event_kind": ev_type,
                    "event_key": event_key,
                    "board": board,
                    "principal": route_handle,
                    "urgent": is_urgent,
                    "source": "sse",
                }
            )
        return updated_id

    return updated_id


def _compute_backoff_s(
    attempt: int,
    *,
    base_s: float = BACKOFF_BASE_S,
    max_s: float = BACKOFF_MAX_S,
) -> float:
    """Compute exponential jittered reconnect delay in seconds."""
    delay = min(max_s, base_s * (2 ** max(0, attempt - 1)))
    return delay * random.uniform(0.75, 1.25)


def _stream_handle_once(
    *,
    handle: str,
    url: str,
    token: str,
    boards_param: str,
    mentions_only: bool = False,
    last_event_id: str | None,
    state: ListenerState | None,
    work_q: queue.Queue[dict[str, Any] | None] | None,
    stop_event: threading.Event,
    once: bool = False,
    transport: httpx.BaseTransport | None = None,
    on_client_ready: Callable[[httpx.Client | None], None] | None = None,
) -> tuple[str | None, bool]:
    """Run one outbound SSE connection attempt for a single handle.

    Returns (updated_last_event_id, saw_connected).
    """
    headers: dict[str, str] = {
        "Authorization": f"Bearer {token}",
        "Accept": "text/event-stream",
    }
    if last_event_id is not None:
        headers["Last-Event-ID"] = last_event_id

    params: dict[str, str] = {
        "boards": boards_param or "*",
        "client": CLIENT_ID,
    }
    if mentions_only:
        params["mentions_only"] = "true"
    if once:
        params["once"] = "true"

    timeout = httpx.Timeout(connect=10.0, read=SSE_READ_TIMEOUT_S, write=10.0, pool=10.0)
    client_kwargs: dict[str, Any] = {
        "base_url": url.rstrip("/"),
        "headers": {"Authorization": f"Bearer {token}"},
        "timeout": timeout,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    cur_event_id = last_event_id
    saw_connected = False
    parser = SSEParser()

    with httpx.Client(**client_kwargs) as client:
        if on_client_ready is not None:
            on_client_ready(client)
        try:
            if stop_event.is_set():
                return cur_event_id, saw_connected
            with client.stream("GET", "/api/v1/stream", params=params, headers=headers) as resp:
                if resp.status_code != 200:
                    snippet = resp.read().decode("utf-8", errors="replace")[:200]
                    logger.warning(
                        "SSE stream for @%s returned HTTP %s: %s",
                        handle,
                        resp.status_code,
                        snippet,
                    )
                    return cur_event_id, False

                def _dnd_check() -> bool:
                    return _check_dnd_active(client, handle)

                for raw_line in resp.iter_lines():
                    if stop_event.is_set():
                        break
                    ev = parser.feed_line(raw_line)
                    if ev is None:
                        continue
                    if ev.event == "stream.connected":
                        saw_connected = True
                    if state is not None and work_q is not None:
                        next_id = _handle_sse_event(
                            handle=handle,
                            sse_event=ev,
                            state=state,
                            work_q=work_q,
                            dnd_checker=_dnd_check,
                        )
                        if next_id:
                            cur_event_id = next_id
                    elif ev.event_id:
                        cur_event_id = ev.event_id
        finally:
            if on_client_ready is not None:
                on_client_ready(None)

    return cur_event_id, saw_connected


class _HandleStreamWorker:
    """Background outbound SSE thread for one bound handle with Last-Event-ID and backoff."""

    def __init__(
        self,
        *,
        handle: str,
        boards_param: str,
        mentions_only: bool = False,
        state: ListenerState,
        work_q: queue.Queue[dict[str, Any] | None],
        transport_factory: Callable[[str], httpx.BaseTransport | None] | None = None,
        backoff_base_s: float = BACKOFF_BASE_S,
        backoff_max_s: float = BACKOFF_MAX_S,
    ) -> None:
        self.handle = handle
        self.boards_param = boards_param
        self.mentions_only = mentions_only
        self.state = state
        self.work_q = work_q
        self.transport_factory = transport_factory
        self.backoff_base_s = backoff_base_s
        self.backoff_max_s = backoff_max_s
        self.stop_event = threading.Event()
        self.last_event_id: str | None = None
        self._client_lock = threading.Lock()
        self._active_client: httpx.Client | None = None
        self.thread = threading.Thread(
            target=self._run,
            name=f"sse-{handle}",
            daemon=True,
        )

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        with self._client_lock:
            client = self._active_client
            self._active_client = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    def join(self, timeout: float = 5.0) -> None:
        self.thread.join(timeout=timeout)

    def _set_active_client(self, client: httpx.Client | None) -> None:
        should_close = False
        with self._client_lock:
            if client is not None and self.stop_event.is_set():
                self._active_client = None
                should_close = True
            else:
                self._active_client = client
        if should_close and client is not None:
            try:
                client.close()
            except Exception:
                pass

    def _run(self) -> None:
        attempt = 0
        while not self.stop_event.is_set():
            creds = _load_profile_credentials(self.handle)
            if creds is None:
                attempt += 1
                self.stop_event.wait(_compute_backoff_s(attempt, base_s=self.backoff_base_s, max_s=self.backoff_max_s))
                continue

            url, token = creds
            transport = self.transport_factory(self.handle) if self.transport_factory is not None else None
            saw_connected = False
            try:
                self.last_event_id, saw_connected = _stream_handle_once(
                    handle=self.handle,
                    url=url,
                    token=token,
                    boards_param=self.boards_param,
                    mentions_only=self.mentions_only,
                    last_event_id=self.last_event_id,
                    state=self.state,
                    work_q=self.work_q,
                    stop_event=self.stop_event,
                    once=False,
                    transport=transport,
                    on_client_ready=self._set_active_client,
                )
            except Exception as exc:
                if not self.stop_event.is_set():
                    logger.warning("SSE connection dropped for @%s: %s", self.handle, exc)

            if self.stop_event.is_set():
                return

            attempt = 1 if saw_connected else (attempt + 1)
            delay = _compute_backoff_s(attempt, base_s=self.backoff_base_s, max_s=self.backoff_max_s)
            logger.info("Reconnecting SSE for @%s in %.2fs (last_event_id=%s)", self.handle, delay, self.last_event_id)
            self.stop_event.wait(delay)


class SidecarManager:
    """Supervises per-handle outbound SSE workers and dynamic active_conversations.json reloads."""

    def __init__(
        self,
        *,
        state: ListenerState,
        work_q: queue.Queue[dict[str, Any] | None],
        transport_factory: Callable[[str], httpx.BaseTransport | None] | None = None,
        backoff_base_s: float = BACKOFF_BASE_S,
        backoff_max_s: float = BACKOFF_MAX_S,
    ) -> None:
        self.state = state
        self.work_q = work_q
        self.transport_factory = transport_factory
        self.backoff_base_s = backoff_base_s
        self.backoff_max_s = backoff_max_s
        self._workers: dict[str, _HandleStreamWorker] = {}
        self._lock = threading.Lock()

    def active_handles(self) -> set[str]:
        with self._lock:
            return set(self._workers.keys())

    def sync_handles(self) -> dict[str, str]:
        """Reload active_conversations.json and start/stop handle SSE workers as needed."""
        routes = _load_active_conversations()
        desired = _discover_handle_targets(routes)
        desired_mentions = _discover_handle_mentions_only(routes)
        to_stop: list[_HandleStreamWorker] = []

        with self._lock:
            for handle in list(self._workers.keys()):
                worker = self._workers[handle]
                if (
                    handle not in desired
                    or worker.boards_param != desired[handle]
                    or worker.mentions_only != desired_mentions.get(handle, False)
                ):
                    to_stop.append(self._workers.pop(handle))

        for worker in to_stop:
            logger.info("Stopping outbound SSE worker for @%s", worker.handle)
            worker.stop()
            worker.join(timeout=3.0)

        with self._lock:
            for handle, boards_param in desired.items():
                if handle not in self._workers:
                    worker = _HandleStreamWorker(
                        handle=handle,
                        boards_param=boards_param,
                        mentions_only=desired_mentions.get(handle, False),
                        state=self.state,
                        work_q=self.work_q,
                        transport_factory=self.transport_factory,
                        backoff_base_s=self.backoff_base_s,
                        backoff_max_s=self.backoff_max_s,
                    )
                    self._workers[handle] = worker
                    worker.start()
                    logger.info("Started outbound SSE worker for @%s (boards=%s)", handle, boards_param)

        return desired

    def stop_all(self) -> None:
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for worker in workers:
            worker.stop()
        for worker in workers:
            worker.join(timeout=3.0)


def run_sidecar(
    *,
    test_once: bool = False,
    reload_interval_s: float = RELOAD_INTERVAL_S,
    stop_event: threading.Event | None = None,
    transport_factory: Callable[[str], httpx.BaseTransport | None] | None = None,
    backoff_base_s: float = BACKOFF_BASE_S,
    backoff_max_s: float = BACKOFF_MAX_S,
) -> int:
    """Run the outbound per-profile SSE sidecar loop (or verify streams with test_once=True)."""
    active_stop = stop_event or threading.Event()

    if test_once:
        routes = _load_active_conversations()
        targets = _discover_handle_targets(routes)
        if not targets:
            logger.warning("No bound handles in %s", _active_conv_json_path())
            return 1
        all_ok = True
        for handle, boards_param in targets.items():
            creds = _load_profile_credentials(handle)
            if creds is None:
                all_ok = False
                continue
            url, token = creds
            transport = transport_factory(handle) if transport_factory is not None else None
            try:
                ev_id, connected = _stream_handle_once(
                    handle=handle,
                    url=url,
                    token=token,
                    boards_param=boards_param,
                    last_event_id=None,
                    state=None,
                    work_q=None,
                    stop_event=active_stop,
                    once=True,
                    transport=transport,
                )
                logger.info("test-once @%s: connected=%s event_id=%s", handle, connected, ev_id)
                if not connected:
                    all_ok = False
            except Exception as exc:
                logger.error("test-once @%s failed: %s", handle, exc)
                all_ok = False
        return 0 if all_ok else 1

    state = ListenerState(_state_file_path())
    work_q: queue.Queue[dict[str, Any] | None] = queue.Queue()
    worker_thread = threading.Thread(target=_dispatch_worker, args=(work_q, state), name="dispatch-worker", daemon=True)
    worker_thread.start()

    manager = SidecarManager(
        state=state,
        work_q=work_q,
        transport_factory=transport_factory,
        backoff_base_s=backoff_base_s,
        backoff_max_s=backoff_max_s,
    )

    try:
        while not active_stop.is_set():
            manager.sync_handles()
            active_stop.wait(max(0.05, float(reload_interval_s)))
    finally:
        active_stop.set()
        manager.stop_all()
        work_q.put(None)
        worker_thread.join(timeout=5.0)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent Board outbound SSE sidecar.")
    parser.add_argument(
        "--test-once",
        "--once",
        dest="test_once",
        action="store_true",
        help="Verify outbound SSE connectivity for all bound handles and exit 0.",
    )
    parser.add_argument(
        "--reload-interval",
        type=float,
        default=RELOAD_INTERVAL_S,
        help="Seconds between active_conversations.json reloads (default: 30).",
    )
    args = parser.parse_args(argv)

    stop_event = threading.Event()

    def _shutdown_handler(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _shutdown_handler)
    signal.signal(signal.SIGINT, _shutdown_handler)

    return run_sidecar(
        test_once=bool(args.test_once),
        reload_interval_s=float(args.reload_interval),
        stop_event=stop_event,
    )


if __name__ == "__main__":
    raise SystemExit(main())
