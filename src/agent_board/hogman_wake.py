"""Shared Hogman PO Box wake transport helpers (URL validation, api.sock discovery, inbox watch/delete)."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

DEFAULT_HOGMAN_WAKE_APP = "agent-board.wake"
DEFAULT_SLOW_POLL_INTERVAL_S = 300.0
MAX_AGENT_RESULT_BODY_BYTES = 65_536
VALID_SIDECAR_MODES = frozenset({"sse", "dual", "hogman"})
VALID_CHANNEL_MODES = frozenset({"auto", "sse", "dual", "hogman", "socket"})

_HEX_64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX_32_RE = re.compile(r"^[0-9a-f]{32}$")
_PEN_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_APP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


def is_valid_peer_id(value: str) -> bool:
    """Return True iff value is a canonical 64-character lowercase hex Ed25519 peer ID."""
    return bool(_HEX_64_RE.fullmatch(value))


def is_valid_msg_id(value: str) -> bool:
    """Return True iff value is a canonical 32-character lowercase hex PO Box msg_id."""
    return bool(_HEX_32_RE.fullmatch(value))


def is_valid_pen_slug(value: str) -> bool:
    """Return True iff value is a safe Hogman pen slug or 64-hex GroupId."""
    return bool(_PEN_SLUG_RE.fullmatch(value))


def is_valid_app_name(value: str) -> bool:
    """Return True iff value is a safe Hogman AgentResult app namespace."""
    return bool(_APP_NAME_RE.fullmatch(value))


def is_hogman_url(url: str) -> bool:
    """Return True if a subscription URL targets the hogman:// PO Box transport."""
    return url.strip().lower().startswith("hogman://")


def parse_hogman_url(url: str) -> tuple[str, str]:
    """Validate and parse `hogman://<pen>/<64-lowercase-hex-peer_id>` into `(pen, peer_id)`."""
    raw = url.strip()
    parsed = urlparse(raw)
    if parsed.scheme != "hogman":
        raise ValueError("Hogman subscription URL must start with 'hogman://'")
    if parsed.username or parsed.password or parsed.port is not None:
        raise ValueError("Hogman subscription URL must not contain credentials or a port")
    if parsed.query or parsed.fragment or parsed.params:
        raise ValueError("Hogman subscription URL must not contain query parameters or fragments")

    pen = parsed.netloc
    if not is_valid_pen_slug(pen):
        raise ValueError("Hogman subscription URL pen must be a lowercase slug or 64-hex GroupId")

    if not parsed.path.startswith("/"):
        raise ValueError("Hogman subscription URL must include '/<64-hex-peer_id>'")
    segments = parsed.path[1:].split("/")
    if len(segments) != 1 or not is_valid_peer_id(segments[0]):
        raise ValueError(
            "Hogman subscription URL path must be strictly '/<64-lowercase-hex-peer_id>'"
        )
    return pen, segments[0]


def format_hogman_url(pen: str, peer_id: str) -> str:
    """Format and validate a canonical `hogman://<pen>/<peer_id>` subscription target."""
    clean_pen = pen.strip().lower()
    clean_peer = peer_id.strip().lower()
    candidate = f"hogman://{clean_pen}/{clean_peer}"
    parsed_pen, parsed_peer = parse_hogman_url(candidate)
    return f"hogman://{parsed_pen}/{parsed_peer}"


def discover_hogman_api_sock(explicit: str | Path | None = None) -> Path:
    """Resolve Hogman's local developer API Unix socket using canonical discovery order."""
    if explicit is not None and str(explicit).strip():
        return Path(str(explicit).strip()).expanduser()

    api_dir = os.environ.get("HOGMAN_API_DIR", "").strip()
    if api_dir:
        return Path(api_dir).expanduser() / "api.sock"

    state_dir = os.environ.get("HOGMAN_STATE_DIR", "").strip()
    if state_dir:
        return Path(state_dir).expanduser() / "api" / "api.sock"

    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg_state:
        return Path(xdg_state).expanduser() / "hogman" / "api" / "api.sock"

    return Path.home() / ".hogman" / "api" / "api.sock"


def resolve_hogman_bin(explicit: str | None = None) -> str:
    """Locate the local `hogman` CLI binary."""
    for candidate in (
        (explicit or "").strip(),
        os.environ.get("AGENT_BOARD_HOGMAN_BIN", "").strip(),
        shutil.which("hogman") or "",
    ):
        if candidate:
            return candidate
    for fallback in (Path("/opt/homebrew/bin/hogman"), Path.home() / ".local" / "bin" / "hogman"):
        if fallback.exists():
            return str(fallback)
    return "hogman"


@dataclass(frozen=True, slots=True)
class HogmanWakeClientConfig:
    """Workstation wake transport configuration loaded from `hogman_wake.toml` and overrides."""

    mode: str = "sse"
    pen: str = ""
    expected_sender_peer_id: str = ""
    app: str = DEFAULT_HOGMAN_WAKE_APP
    hogman_bin: str = "hogman"
    poll_interval_s: float = DEFAULT_SLOW_POLL_INTERVAL_S
    config_found: bool = False

    def validate_for_hogman(self) -> None:
        """Fail closed unless Hogman pen, pinned sender peer ID, and app namespace are valid."""
        if not is_valid_pen_slug(self.pen):
            raise ValueError(
                f"Invalid or missing Hogman pen slug {self.pen!r} for wake mode {self.mode!r}"
            )
        if not is_valid_peer_id(self.expected_sender_peer_id):
            raise ValueError(
                "expected_sender_peer_id must be a 64-character lowercase hex peer ID "
                f"for wake mode {self.mode!r} (refusing unauthenticated wake watcher)"
            )
        if not is_valid_app_name(self.app):
            raise ValueError(f"Invalid Hogman wake app namespace {self.app!r}")
        if self.poll_interval_s < 0:
            raise ValueError("poll_interval_s must be >= 0")


def hogman_wake_config_path(config_dir: Path | None = None) -> Path:
    """Return the path to `hogman_wake.toml` under config_dir (default ~/.config/agent-board)."""
    base = (config_dir or Path("~/.config/agent-board").expanduser()).expanduser()
    return base / "hogman_wake.toml"


def load_hogman_wake_config(
    *,
    config_dir: Path | None = None,
    mode_override: str | None = None,
    pen_override: str | None = None,
    sender_override: str | None = None,
    app_override: str | None = None,
    hogman_bin_override: str | None = None,
    poll_interval_override: float | None = None,
    default_mode: str = "sse",
    allowed_modes: frozenset[str] = VALID_SIDECAR_MODES,
) -> HogmanWakeClientConfig:
    """Load workstation Hogman wake config from `hogman_wake.toml`, env vars, and CLI overrides."""
    raw: dict[str, Any] = {}
    cfg_path = hogman_wake_config_path(config_dir)
    config_found = cfg_path.exists()
    if config_found:
        raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))

    def _pick_str(override: str | None, env_key: str, toml_key: str, default: str) -> str:
        if override is not None and override.strip():
            return override.strip()
        env_val = os.environ.get(env_key, "").strip()
        if env_val:
            return env_val
        file_val = raw.get(toml_key)
        if file_val is not None and str(file_val).strip():
            return str(file_val).strip()
        return default

    mode = _pick_str(mode_override, "AGENT_BOARD_WAKE_MODE", "mode", default_mode).lower()
    if mode not in allowed_modes:
        raise ValueError(f"Invalid wake mode {mode!r}; expected one of {sorted(allowed_modes)}")

    pen = _pick_str(pen_override, "AGENT_BOARD_HOGMAN_PEN", "pen", "").lower()
    sender = _pick_str(sender_override, "AGENT_BOARD_HOGMAN_SENDER", "expected_sender_peer_id", "").lower()
    app = _pick_str(app_override, "AGENT_BOARD_HOGMAN_APP", "app", DEFAULT_HOGMAN_WAKE_APP)
    hogman_bin = resolve_hogman_bin(
        hogman_bin_override
        if (hogman_bin_override is not None and hogman_bin_override.strip())
        else str(raw.get("hogman_bin", "") or "")
    )

    if poll_interval_override is not None:
        poll_interval_s = float(poll_interval_override)
    elif os.environ.get("AGENT_BOARD_SLOW_POLL_S", "").strip():
        poll_interval_s = float(os.environ["AGENT_BOARD_SLOW_POLL_S"].strip())
    elif "poll_interval_s" in raw and raw["poll_interval_s"] is not None:
        poll_interval_s = float(raw["poll_interval_s"])
    else:
        poll_interval_s = DEFAULT_SLOW_POLL_INTERVAL_S

    cfg = HogmanWakeClientConfig(
        mode=mode,
        pen=pen,
        expected_sender_peer_id=sender,
        app=app,
        hogman_bin=hogman_bin,
        poll_interval_s=poll_interval_s,
        config_found=config_found,
    )
    if mode in ("dual", "hogman"):
        cfg.validate_for_hogman()
    return cfg


@dataclass(frozen=True, slots=True)
class HogmanWakeMessage:
    """Verified Hogman PO Box `AgentResult` wake message emitted by `hogman inbox --watch --json`."""

    pen: str
    msg_id: str
    sender_peer_id: str
    app: str
    cursor: str
    body: dict[str, Any]


def parse_hogman_inbox_line(
    raw_line: str,
    *,
    expected_sender_peer_id: str,
    expected_app: str = DEFAULT_HOGMAN_WAKE_APP,
    expected_pen: str | None = None,
) -> HogmanWakeMessage | None:
    """Parse and authenticate one NDJSON line from `hogman inbox --watch --json`.

    Returns `None` for non-matching, malformed, invalid-envelope, or untrusted-sender items.
    Raises `ValueError` if `expected_sender_peer_id` is not a valid 64-hex peer ID (fail closed).
    """
    clean_expected = expected_sender_peer_id.strip().lower()
    if not is_valid_peer_id(clean_expected):
        raise ValueError("expected_sender_peer_id must be a valid 64-character lowercase hex peer ID")

    clean_expected_pen = expected_pen.strip().lower() if expected_pen is not None else None
    if clean_expected_pen is not None and not is_valid_pen_slug(clean_expected_pen):
        raise ValueError(f"Invalid expected_pen {expected_pen!r}")

    line = raw_line.strip()
    if not line:
        return None
    try:
        item = json.loads(line)
    except json.JSONDecodeError as exc:
        logger.warning("Ignoring malformed Hogman inbox JSON line: %s", exc)
        return None
    if not isinstance(item, dict):
        return None

    if item.get("kind") != "agent_result":
        return None
    if item.get("envelope_valid") is not True:
        logger.warning("Dropping Hogman agent_result with envelope_valid=%r", item.get("envelope_valid"))
        return None

    app = str(item.get("app") or "").strip()
    if app != expected_app:
        return None

    msg_id = str(item.get("msg_id") or "").strip().lower()
    sender_peer_id = str(item.get("sender_peer_id") or "").strip().lower()
    pen = str(item.get("pen") or "").strip().lower()
    cursor = str(item.get("cursor") or "").strip()

    if clean_expected_pen is not None and pen != clean_expected_pen:
        logger.warning("Dropping Hogman agent_result from unexpected pen %r (expected %r)", pen, clean_expected_pen)
        return None

    if not is_valid_msg_id(msg_id) or not is_valid_peer_id(sender_peer_id):
        logger.warning("Dropping Hogman agent_result with invalid msg_id or sender_peer_id")
        return None
    if not hmac.compare_digest(sender_peer_id, clean_expected):
        logger.warning(
            "Rejecting Hogman wake from untrusted sender %s (expected %s)",
            sender_peer_id[:16],
            clean_expected[:16],
        )
        return None

    raw_body = item.get("body")
    body_obj: dict[str, Any] | None = None
    if isinstance(raw_body, dict):
        body_obj = raw_body
    elif raw_body is None and isinstance(item.get("body_b64"), str):
        try:
            decoded = base64.b64decode(item["body_b64"], validate=True)
            if len(decoded) > MAX_AGENT_RESULT_BODY_BYTES:
                logger.warning("Dropping oversized Hogman wake body (%d bytes)", len(decoded))
                return None
            parsed = json.loads(decoded.decode("utf-8"))
            if isinstance(parsed, dict):
                body_obj = parsed
        except Exception as exc:
            logger.warning("Dropping Hogman wake with invalid base64 JSON body: %s", exc)
            return None

    if body_obj is None:
        logger.warning("Dropping Hogman wake %s without a JSON object body", msg_id)
        return None

    return HogmanWakeMessage(
        pen=pen,
        msg_id=msg_id,
        sender_peer_id=sender_peer_id,
        app=app,
        cursor=cursor,
        body=body_obj,
    )


def build_inbox_watch_cmd(cfg: HogmanWakeClientConfig, *, since: str | None = None) -> list[str]:
    """Build the argv for `hogman inbox --watch --json`."""
    cfg.validate_for_hogman()
    cmd = [
        cfg.hogman_bin,
        "inbox",
        "--watch",
        "--json",
        "--pen",
        cfg.pen,
        "--app",
        cfg.app,
    ]
    if since and since.strip():
        cmd.extend(["--since", since.strip()])
    else:
        cmd.append("--from-start")
    return cmd


def build_inbox_delete_cmd(
    cfg: HogmanWakeClientConfig,
    *,
    sender_peer_id: str,
    msg_id: str,
) -> list[str]:
    """Build the argv for `hogman inbox delete` after validating all identifiers."""
    cfg.validate_for_hogman()
    clean_sender = sender_peer_id.strip().lower()
    clean_msg_id = msg_id.strip().lower()
    if not is_valid_peer_id(clean_sender):
        raise ValueError(f"Invalid sender_peer_id for inbox delete: {sender_peer_id!r}")
    if not is_valid_msg_id(clean_msg_id):
        raise ValueError(f"Invalid msg_id for inbox delete: {msg_id!r}")
    return [
        cfg.hogman_bin,
        "inbox",
        "delete",
        "--pen",
        cfg.pen,
        "--sender",
        clean_sender,
        "--json",
        "--",
        clean_msg_id,
    ]


def delete_hogman_result_sync(
    cfg: HogmanWakeClientConfig,
    *,
    sender_peer_id: str,
    msg_id: str,
    timeout_s: float = 10.0,
) -> bool:
    """Zero-wipe and delete a consumed local Hogman `AgentResult` synchronously."""
    try:
        cmd = build_inbox_delete_cmd(cfg, sender_peer_id=sender_peer_id, msg_id=msg_id)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
        if proc.returncode != 0:
            logger.debug("hogman inbox delete %s returned rc=%s", msg_id, proc.returncode)
            return False
        return True
    except Exception as exc:
        logger.debug("hogman inbox delete %s failed (%s)", msg_id, type(exc).__name__)
        return False


async def delete_hogman_result_async(
    cfg: HogmanWakeClientConfig,
    *,
    sender_peer_id: str,
    msg_id: str,
    timeout_s: float = 10.0,
) -> bool:
    """Zero-wipe and delete a consumed local Hogman `AgentResult` asynchronously."""
    try:
        cmd = build_inbox_delete_cmd(cfg, sender_peer_id=sender_peer_id, msg_id=msg_id)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return False
        if proc.returncode != 0:
            logger.debug("hogman inbox delete %s returned rc=%s", msg_id, proc.returncode)
            return False
        return True
    except Exception as exc:
        logger.debug("hogman inbox delete %s failed (%s)", msg_id, type(exc).__name__)
        return False
