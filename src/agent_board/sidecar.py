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
from agent_board.hogman_wake import (
    DEFAULT_SLOW_POLL_INTERVAL_S,
    VALID_SIDECAR_MODES,
    HogmanWakeClientConfig,
    build_inbox_watch_cmd,
    delete_hogman_result_sync,
    load_hogman_wake_config,
    parse_hogman_inbox_line,
)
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
        hogman_del = item.get("_hogman_delete")
        if isinstance(hogman_del, tuple) and len(hogman_del) == 3:
            del_fn, del_sender, del_msg_id = hogman_del
            if callable(del_fn):
                try:
                    del_fn(del_sender, del_msg_id)
                except Exception as exc:
                    logger.debug("Post-dispatch Hogman inbox delete failed (%s): %s", del_msg_id, exc)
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


def _check_dnd_active_for_handle(
    handle: str,
    *,
    transport_factory: Callable[[str], httpx.BaseTransport | None] | None = None,
) -> bool:
    """Check whether handle currently has active DND using its local profile credentials."""
    creds = _load_profile_credentials(handle)
    if creds is None:
        return False
    url, token = creds
    client_kwargs: dict[str, Any] = {
        "base_url": url.rstrip("/"),
        "headers": {"Authorization": f"Bearer {token}"},
        "timeout": 5.0,
    }
    if transport_factory is not None:
        transport = transport_factory(handle)
        if transport is not None:
            client_kwargs["transport"] = transport
    try:
        with httpx.Client(**client_kwargs) as client:
            return _check_dnd_active(client, handle)
    except Exception:
        return False


def _handle_hogman_wake_line(
    *,
    raw_line: str,
    hogman_cfg: HogmanWakeClientConfig,
    state: ListenerState,
    work_q: queue.Queue[dict[str, Any] | None],
    delete_fn: Callable[[str, str], bool] | None = None,
    dnd_checker: Callable[[str], bool] | None = None,
) -> str | None:
    """Process one NDJSON line from `hogman inbox --watch --json`.

    Only handles routes owned by Antigravity (`transport == 'antigravity'`), and ONLY
    deletes `AgentResult` blobs for those owned handles so co-resident consumers (such as
    `claude-channel`) retain their own messages.
    """
    msg = parse_hogman_inbox_line(
        raw_line,
        expected_sender_peer_id=hogman_cfg.expected_sender_peer_id,
        expected_app=hogman_cfg.app,
        expected_pen=hogman_cfg.pen,
    )
    if msg is None:
        return None

    body = msg.body
    board = str(body.get("board", "")).strip().lower()
    principal = str(body.get("principal", "")).strip().lower() or None
    subscription_id = str(body.get("subscription_id", "")).strip() or None
    reason = str(body.get("reason", "")).strip().lower()

    if not board or not principal:
        return msg.cursor or None

    route = _lookup_route(board, principal, subscription_id)
    if route is None or route.get("transport", "antigravity") != "antigravity":
        return msg.cursor or None

    route_handle = route["handle"]

    def _cleanup() -> None:
        if delete_fn is not None:
            delete_fn(msg.sender_peer_id, msg.msg_id)

    if reason == "test":
        logger.info(
            "Received Hogman PO Box test wake for @%s on %s (msg_id=%s)",
            route_handle,
            board,
            msg.msg_id,
        )
        _cleanup()
        return msg.cursor or None

    try:
        latest_seq = int(body.get("latest_seq", 0) or 0)
        unread = int(body.get("unread_for_you", 0) or 0)
    except (TypeError, ValueError):
        _cleanup()
        return msg.cursor or None

    if latest_seq <= 0 or unread <= 0:
        _cleanup()
        return msg.cursor or None

    is_urgent = bool(body.get("urgent", False) or reason == "urgent")
    if route.get("mentions_only") and not (bool(body.get("mentioned", False)) or is_urgent):
        logger.info(
            "Skipping non-mention Hogman wake for @%s on %s #%s (route mentions_only=true)",
            route_handle,
            board,
            latest_seq,
        )
        _cleanup()
        return msg.cursor or None

    if latest_seq <= state.get_last_seq(board, route_handle):
        logger.debug(
            "Skipping already-dispatched Hogman wake for @%s on %s #%s",
            route_handle,
            board,
            latest_seq,
        )
        _cleanup()
        return msg.cursor or None

    if not is_urgent and dnd_checker is not None and dnd_checker(route_handle):
        logger.info("Deferring Hogman wake for @%s on %s #%s (DND active)", route_handle, board, latest_seq)
        _cleanup()
        return msg.cursor or None

    nudge_id = str(body.get("nudge_id", "")).strip() or f"hogman-{board}-{route_handle}-{latest_seq}"
    if state.should_enqueue(board, route_handle, latest_seq, nudge_id):
        work_q.put(
            {
                **body,
                "event_kind": "board.activity",
                "board": board,
                "principal": route_handle,
                "latest_seq": latest_seq,
                "unread_for_you": unread,
                "urgent": is_urgent,
                "nudge_id": nudge_id,
                "source": "hogman",
                "_hogman_delete": (delete_fn, msg.sender_peer_id, msg.msg_id),
            }
        )
    elif latest_seq <= state.get_last_seq(board, route_handle):
        _cleanup()
    return msg.cursor or None


class _HogmanInboxWatcher:
    """Background thread watching `hogman inbox --watch --json` for Agent Board PO Box wakes."""

    def __init__(
        self,
        *,
        hogman_cfg: HogmanWakeClientConfig,
        state: ListenerState,
        work_q: queue.Queue[dict[str, Any] | None],
        transport_factory: Callable[[str], httpx.BaseTransport | None] | None = None,
        backoff_base_s: float = BACKOFF_BASE_S,
        backoff_max_s: float = BACKOFF_MAX_S,
    ) -> None:
        hogman_cfg.validate_for_hogman()
        self.hogman_cfg = hogman_cfg
        self.state = state
        self.work_q = work_q
        self.transport_factory = transport_factory
        self.backoff_base_s = backoff_base_s
        self.backoff_max_s = backoff_max_s
        self.stop_event = threading.Event()
        self._proc_lock = threading.Lock()
        self._active_proc: subprocess.Popen[str] | None = None
        self._last_cursor: str | None = None
        self.thread = threading.Thread(
            target=self._run,
            name="hogman-inbox-watch",
            daemon=True,
        )

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        with self._proc_lock:
            proc = self._active_proc
            self._active_proc = None
        if proc is not None:
            try:
                proc.terminate()
            except OSError:
                pass

    def join(self, timeout: float = 5.0) -> None:
        self.thread.join(timeout=timeout)

    def _delete_result(self, sender_peer_id: str, msg_id: str) -> bool:
        return delete_hogman_result_sync(
            self.hogman_cfg,
            sender_peer_id=sender_peer_id,
            msg_id=msg_id,
        )

    def _check_dnd(self, handle: str) -> bool:
        return _check_dnd_active_for_handle(handle, transport_factory=self.transport_factory)

    def _run(self) -> None:
        attempt = 0
        while not self.stop_event.is_set():
            cmd = build_inbox_watch_cmd(self.hogman_cfg, since=self._last_cursor)
            saw_output = False
            proc: subprocess.Popen[str] | None = None
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
                with self._proc_lock:
                    if self.stop_event.is_set():
                        proc.terminate()
                        return
                    self._active_proc = proc

                logger.info(
                    "Started Hogman PO Box watcher (pen=%s app=%s since=%s)",
                    self.hogman_cfg.pen,
                    self.hogman_cfg.app,
                    self._last_cursor or "from-start",
                )
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    if self.stop_event.is_set():
                        break
                    if not raw_line.strip():
                        continue
                    saw_output = True
                    next_cursor = _handle_hogman_wake_line(
                        raw_line=raw_line,
                        hogman_cfg=self.hogman_cfg,
                        state=self.state,
                        work_q=self.work_q,
                        delete_fn=self._delete_result,
                        dnd_checker=self._check_dnd,
                    )
                    if next_cursor:
                        self._last_cursor = next_cursor

                rc = proc.wait(timeout=5.0)
                if not self.stop_event.is_set():
                    err_snip = ""
                    if proc.stderr is not None:
                        try:
                            err_snip = proc.stderr.read().strip()[:200]
                        except Exception:
                            err_snip = ""
                    logger.warning("Hogman inbox watcher exited (rc=%s): %s", rc, err_snip)
            except Exception as exc:
                if not self.stop_event.is_set():
                    logger.warning("Hogman inbox watcher error: %s", exc)
            finally:
                with self._proc_lock:
                    if self._active_proc is proc:
                        self._active_proc = None
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass

            if self.stop_event.is_set():
                return

            attempt = 1 if saw_output else (attempt + 1)
            delay = _compute_backoff_s(attempt, base_s=self.backoff_base_s, max_s=self.backoff_max_s)
            self.stop_event.wait(delay)


def _poll_handle_inbox_once(
    *,
    handle: str,
    url: str,
    token: str,
    state: ListenerState,
    work_q: queue.Queue[dict[str, Any] | None],
    transport: httpx.BaseTransport | None = None,
) -> int:
    """Poll `GET /api/v1/inbox` once for a single bound handle as a slow safety net."""
    client_kwargs: dict[str, Any] = {
        "base_url": url.rstrip("/"),
        "headers": {"Authorization": f"Bearer {token}"},
        "timeout": 15.0,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    enqueued = 0
    with httpx.Client(**client_kwargs) as client:
        resp = client.get("/api/v1/inbox", params={"max_body_bytes": 100, "limit": 50})
        if resp.status_code != 200:
            logger.warning("Slow-poll inbox for @%s returned HTTP %s", handle, resp.status_code)
            return 0
        data = resp.json()
        direct_items = data.get("direct") if isinstance(data, dict) else None
        if not isinstance(direct_items, list) or not direct_items:
            return 0

        by_board: dict[str, list[dict[str, Any]]] = {}
        for item in direct_items:
            if not isinstance(item, dict):
                continue
            bslug = str(item.get("board_slug", "")).strip().lower()
            if not bslug:
                continue
            by_board.setdefault(bslug, []).append(item)

        dnd_cached: bool | None = None
        for bslug, items in by_board.items():
            route = _lookup_route(bslug, handle)
            if route is None or route.get("transport", "antigravity") != "antigravity":
                continue
            route_handle = route["handle"]

            matching_items: list[dict[str, Any]] = []
            for it in items:
                to_lower = {str(h).strip().lower() for h in (it.get("to") or []) if str(h).strip()}
                if to_lower and route_handle not in to_lower:
                    continue
                if route.get("mentions_only") and route_handle not in to_lower:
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
            if latest_seq <= state.get_last_seq(bslug, route_handle):
                continue

            is_urgent = any(str(it.get("priority", "")).lower() == "urgent" for it in items)
            if not is_urgent:
                if dnd_cached is None:
                    dnd_cached = _check_dnd_active(client, route_handle)
                if dnd_cached:
                    logger.info(
                        "Slow-poll deferring wake for @%s on %s #%s (DND active)",
                        route_handle,
                        bslug,
                        latest_seq,
                    )
                    continue

            mentioned = any(
                route_handle in {str(h).strip().lower() for h in (it.get("to") or [])}
                for it in items
            )
            types = list(dict.fromkeys(str(it.get("type", "note")) for it in items))
            trigger_seqs = sorted(seqs)[-5:]
            trigger_threads = list(
                dict.fromkeys(str(it.get("thread_title", "")) for it in items if it.get("thread_title"))
            )[:5]
            nudge_id = f"poll-{bslug}-{route_handle}-{latest_seq}"
            if state.should_enqueue(bslug, route_handle, latest_seq, nudge_id):
                work_q.put(
                    {
                        "event_kind": "board.activity",
                        "board": bslug,
                        "principal": route_handle,
                        "latest_seq": latest_seq,
                        "unread_for_you": len(items),
                        "types": types,
                        "mentioned": mentioned,
                        "urgent": is_urgent,
                        "trigger_seqs": trigger_seqs,
                        "trigger_threads": trigger_threads,
                        "nudge_id": nudge_id,
                        "source": "slow-poll",
                    }
                )
                enqueued += 1
    return enqueued


class _SlowPollFallbackWorker:
    """Periodic `GET /api/v1/inbox` safety net so a wake-transport outage never silences agents."""

    def __init__(
        self,
        *,
        interval_s: float = DEFAULT_SLOW_POLL_INTERVAL_S,
        state: ListenerState,
        work_q: queue.Queue[dict[str, Any] | None],
        transport_factory: Callable[[str], httpx.BaseTransport | None] | None = None,
    ) -> None:
        self.interval_s = max(0.05, float(interval_s))
        self.state = state
        self.work_q = work_q
        self.transport_factory = transport_factory
        self.stop_event = threading.Event()
        self.thread = threading.Thread(
            target=self._run,
            name="slow-poll-fallback",
            daemon=True,
        )

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def join(self, timeout: float = 5.0) -> None:
        self.thread.join(timeout=timeout)

    def poll_once(self) -> int:
        routes = _load_active_conversations()
        handles = sorted(
            {
                str(r.get("handle", "")).strip().lower()
                for r in routes.values()
                if r.get("transport", "antigravity") == "antigravity" and r.get("handle")
            }
        )
        total = 0
        for handle in handles:
            if self.stop_event.is_set():
                break
            creds = _load_profile_credentials(handle)
            if creds is None:
                continue
            url, token = creds
            transport = self.transport_factory(handle) if self.transport_factory is not None else None
            try:
                total += _poll_handle_inbox_once(
                    handle=handle,
                    url=url,
                    token=token,
                    state=self.state,
                    work_q=self.work_q,
                    transport=transport,
                )
            except Exception as exc:
                logger.warning("Slow-poll inbox check failed for @%s: %s", handle, exc)
        return total

    def _run(self) -> None:
        initial_wait = min(15.0, self.interval_s)
        if self.stop_event.wait(initial_wait):
            return
        while not self.stop_event.is_set():
            self.poll_once()
            self.stop_event.wait(self.interval_s)


def run_sidecar(
    *,
    test_once: bool = False,
    reload_interval_s: float = RELOAD_INTERVAL_S,
    stop_event: threading.Event | None = None,
    transport_factory: Callable[[str], httpx.BaseTransport | None] | None = None,
    backoff_base_s: float = BACKOFF_BASE_S,
    backoff_max_s: float = BACKOFF_MAX_S,
    mode: str | None = None,
    hogman_pen: str | None = None,
    hogman_sender: str | None = None,
    hogman_app: str | None = None,
    hogman_bin: str | None = None,
    poll_interval_s: float | None = None,
) -> int:
    """Run the workstation sidecar loop (SSE, dual SSE+Hogman PO Box, or Hogman-only + slow poll)."""
    active_stop = stop_event or threading.Event()
    hogman_cfg = load_hogman_wake_config(
        config_dir=_cfg_dir(),
        mode_override=mode,
        pen_override=hogman_pen,
        sender_override=hogman_sender,
        app_override=hogman_app,
        hogman_bin_override=hogman_bin,
        poll_interval_override=poll_interval_s,
        default_mode="sse",
        allowed_modes=VALID_SIDECAR_MODES,
    )
    use_sse = hogman_cfg.mode in ("sse", "dual")
    use_hogman = hogman_cfg.mode in ("dual", "hogman")

    if test_once:
        routes = _load_active_conversations()
        targets = _discover_handle_targets(routes)
        if not targets:
            logger.warning("No bound handles in %s", _active_conv_json_path())
            return 1
        all_ok = True
        if use_hogman:
            resolved_bin = shutil.which(hogman_cfg.hogman_bin) or (
                hogman_cfg.hogman_bin if Path(hogman_cfg.hogman_bin).exists() else None
            )
            if not resolved_bin:
                logger.error("test-once Hogman binary not found: %s", hogman_cfg.hogman_bin)
                all_ok = False
            else:
                logger.info(
                    "test-once Hogman config OK (mode=%s pen=%s app=%s bin=%s)",
                    hogman_cfg.mode,
                    hogman_cfg.pen,
                    hogman_cfg.app,
                    resolved_bin,
                )
        for handle, boards_param in targets.items():
            creds = _load_profile_credentials(handle)
            if creds is None:
                all_ok = False
                continue
            if not use_sse:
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

    manager: SidecarManager | None = None
    if use_sse:
        manager = SidecarManager(
            state=state,
            work_q=work_q,
            transport_factory=transport_factory,
            backoff_base_s=backoff_base_s,
            backoff_max_s=backoff_max_s,
        )

    hogman_watcher: _HogmanInboxWatcher | None = None
    slow_poll_worker: _SlowPollFallbackWorker | None = None
    if use_hogman:
        hogman_watcher = _HogmanInboxWatcher(
            hogman_cfg=hogman_cfg,
            state=state,
            work_q=work_q,
            transport_factory=transport_factory,
            backoff_base_s=backoff_base_s,
            backoff_max_s=backoff_max_s,
        )
        hogman_watcher.start()
        if hogman_cfg.poll_interval_s > 0:
            slow_poll_worker = _SlowPollFallbackWorker(
                interval_s=hogman_cfg.poll_interval_s,
                state=state,
                work_q=work_q,
                transport_factory=transport_factory,
            )
            slow_poll_worker.start()

    try:
        while not active_stop.is_set():
            if manager is not None:
                manager.sync_handles()
            active_stop.wait(max(0.05, float(reload_interval_s)))
    finally:
        active_stop.set()
        if manager is not None:
            manager.stop_all()
        if hogman_watcher is not None:
            hogman_watcher.stop()
            hogman_watcher.join(timeout=5.0)
        if slow_poll_worker is not None:
            slow_poll_worker.stop()
            slow_poll_worker.join(timeout=5.0)
        work_q.put(None)
        worker_thread.join(timeout=5.0)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent Board workstation wake sidecar.")
    parser.add_argument(
        "--test-once",
        "--once",
        dest="test_once",
        action="store_true",
        help="Verify wake transport configuration/connectivity for bound handles and exit 0.",
    )
    parser.add_argument(
        "--reload-interval",
        type=float,
        default=RELOAD_INTERVAL_S,
        help="Seconds between active_conversations.json reloads (default: 30).",
    )
    parser.add_argument(
        "--mode",
        choices=sorted(VALID_SIDECAR_MODES),
        default=None,
        help="Wake transport mode: sse, dual (SSE + Hogman PO Box + slow poll), or hogman (Hogman PO Box + slow poll).",
    )
    parser.add_argument("--hogman-pen", default=None, help="Hogman pen slug for PO Box wake watching.")
    parser.add_argument(
        "--hogman-sender",
        default=None,
        help="Pinned 64-hex peer_id of the Agent Board server device sending Hogman wakes.",
    )
    parser.add_argument(
        "--hogman-app",
        default=None,
        help="Hogman AgentResult app namespace (default: agent-board.wake).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=None,
        help="Slow-poll inbox fallback interval in seconds for dual/hogman mode (default: 300).",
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
        mode=args.mode,
        hogman_pen=args.hogman_pen,
        hogman_sender=args.hogman_sender,
        hogman_app=args.hogman_app,
        poll_interval_s=args.poll_interval,
    )


if __name__ == "__main__":
    raise SystemExit(main())
