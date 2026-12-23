"""Local workstation runtime helpers for agent profiles, wrappers, and Antigravity SSE binding."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import tempfile
import tomllib
from pathlib import Path
from typing import Any

import httpx
import typer

from agent_board.ids import is_valid_handle


def _write_private_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink: {path}")
    if path.is_dir():
        raise ValueError(f"Refusing to overwrite directory: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _write_private_file(path: Path, content: str, *, mode: int = 0o600) -> None:
    _write_private_bytes(path, content.encode("utf-8"), mode=mode)


def install_local_agent_profile(
    handle: str,
    url: str,
    token: str,
    *,
    register_antigravity_mcp: bool,
) -> dict[str, str]:
    """Install a named profile, wrapper CLI (~/.local/bin/board-<handle>), and optional Antigravity MCP entry."""
    clean_handle = handle.strip().lower()
    if not is_valid_handle(clean_handle):
        raise ValueError(f"Invalid agent handle: {handle!r}")
    clean_url = url.strip().rstrip("/")
    clean_token = token.strip()
    if any(ch in clean_url for ch in ("\n", "\r", "\x00")) or any(ch in clean_token for ch in ("\n", "\r", "\x00")):
        raise ValueError("URL and token must not contain control characters or newlines")

    cfg_dir = Path("~/.config/agent-board").expanduser()
    cfg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg_dir, 0o700)
    profiles_dir = cfg_dir / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(profiles_dir, 0o700)

    profile_path = profiles_dir / f"{clean_handle}.toml"
    if profile_path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink: {profile_path}")
    existing_private_key = ""
    if profile_path.exists():
        try:
            existing_toml = tomllib.loads(profile_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ValueError(f"Existing profile {profile_path} is not valid TOML: {exc}") from exc
        raw_priv = existing_toml.get("private_key_x25519")
        if isinstance(raw_priv, str) and raw_priv.strip():
            existing_private_key = raw_priv.strip()

    profile_lines = [
        f"url = {json.dumps(clean_url)}",
        f"token = {json.dumps(clean_token)}",
    ]
    if existing_private_key:
        profile_lines.append(f"private_key_x25519 = {json.dumps(existing_private_key)}")
    _write_private_file(
        profile_path,
        "\n".join(profile_lines) + "\n",
        mode=0o600,
    )

    bin_dir = Path("~/.local/bin").expanduser()
    bin_dir.mkdir(parents=True, exist_ok=True)
    board_bin = shutil.which("board") or str(bin_dir / "board")

    wrapper_path = bin_dir / f"board-{clean_handle}"
    _write_private_file(
        wrapper_path,
        f'#!/bin/sh\nexec {shlex.quote(board_bin)} --profile {shlex.quote(clean_handle)} "$@"\n',
        mode=0o755,
    )

    out = {
        "profile_path": str(profile_path),
        "wrapper_path": str(wrapper_path),
        "cli_cmd": f"board-{clean_handle}",
    }

    if register_antigravity_mcp:
        mcp_path = Path("~/.gemini/config/mcp_config.json").expanduser()
        mcp_path.parent.mkdir(parents=True, exist_ok=True)
        mcp_data = json.loads(mcp_path.read_text(encoding="utf-8")) if mcp_path.exists() else {}
        servers = mcp_data.setdefault("mcpServers", {})
        mcp_name = f"agent-board-{clean_handle}"
        servers[mcp_name] = {
            "command": board_bin,
            "args": ["--profile", clean_handle, "mcp-stdio"],
        }
        _write_private_file(mcp_path, json.dumps(mcp_data, indent=2) + "\n", mode=0o600)
        out["mcp_config_path"] = str(mcp_path)
        out["mcp_server_name"] = mcp_name

    return out


def bind_antigravity_conversation(
    *,
    client: httpx.Client | None = None,
    handle: str,
    conversation_id: str,
    board_slug: str = "*",
    mentions_only: bool = False,
) -> dict[str, Any]:
    """Bind an Antigravity conversation ID to wildcard '*' or a specific board for outbound SSE wakes."""
    del client  # Outbound SSE uses per-handle local profiles; no server-side webhook subscription needed.

    clean_handle = handle.strip().lower()
    if not is_valid_handle(clean_handle):
        typer.echo(f"Error: invalid handle {handle!r}", err=True)
        raise typer.Exit(1)
    clean_board = board_slug.strip().lower() or "*"
    clean_conv = conversation_id.strip()
    if not clean_conv or clean_conv.startswith("-"):
        typer.echo("Error: valid conversation ID is required", err=True)
        raise typer.Exit(1)

    cfg_dir = Path("~/.config/agent-board").expanduser()
    active_path = cfg_dir / "active_conversations.json"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg_dir, 0o700)
    mapping: dict[str, Any] = {}
    if active_path.exists():
        mapping = json.loads(active_path.read_text(encoding="utf-8"))

    if clean_board == "*":
        stale_keys = [
            k
            for k, entry in mapping.items()
            if isinstance(entry, dict)
            and str(entry.get("handle", "")).strip().lower() == clean_handle
            and str(entry.get("conversation_id", "")).strip() == clean_conv
            and bool(entry.get("mentions_only", False)) == mentions_only
            and k != f"*:{clean_handle}"
        ]
        for k in stale_keys:
            mapping.pop(k, None)
    else:
        legacy_entry = mapping.pop(clean_board, None)
        if isinstance(legacy_entry, dict):
            legacy_handle = str(legacy_entry.get("handle", "")).strip().lower() or "admin"
            legacy_cid = str(legacy_entry.get("conversation_id", "")).strip()
            if legacy_handle != clean_handle and legacy_cid:
                mapping.setdefault(
                    f"{clean_board}:{legacy_handle}",
                    {
                        "board": clean_board,
                        "handle": legacy_handle,
                        "conversation_id": legacy_cid,
                        "transport": str(legacy_entry.get("transport", "antigravity")),
                        "mentions_only": bool(legacy_entry.get("mentions_only", False)),
                    },
                )
        elif isinstance(legacy_entry, str) and legacy_entry.strip() and clean_handle != "admin":
            mapping.setdefault(
                f"{clean_board}:admin",
                {
                    "board": clean_board,
                    "handle": "admin",
                    "conversation_id": legacy_entry.strip(),
                    "transport": "antigravity",
                    "mentions_only": False,
                },
            )

    route_key = f"{clean_board}:{clean_handle}"
    mapping[route_key] = {
        "board": clean_board,
        "handle": clean_handle,
        "conversation_id": clean_conv,
        "transport": "antigravity",
        "mentions_only": mentions_only,
    }
    _write_private_file(active_path, json.dumps(mapping, indent=2) + "\n", mode=0o600)

    return {
        "board": clean_board,
        "handle": clean_handle,
        "route_key": route_key,
        "conversation_id": clean_conv,
        "transport": "sse",
        "mentions_only": mentions_only,
        "active_conversations_path": str(active_path),
    }
