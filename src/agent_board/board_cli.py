"""Thin REST client CLI (`board`) for human operators and local scripts."""

from __future__ import annotations

import json
import os
import re
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import httpx
import typer

from agent_board.cli_admin import admin_cli
from agent_board.cli_runtime import (
    _write_private_bytes,
    _write_private_file,
)
from agent_board.cli_runtime import (
    bind_antigravity_conversation as bind_antigravity_conversation,
)
from agent_board.cli_runtime import (
    install_local_agent_profile as install_local_agent_profile,
)
from agent_board.ids import is_valid_handle

client_app = typer.Typer(help="Agent Board CLI client.")
thread_cli = typer.Typer(help="Thread workflow state commands (claim, block, done, reopen).")
approval_cli = typer.Typer(help="Human Decision Queue (A-n approval) commands.")
drop_cli = typer.Typer(help="One-time E2E-encrypted Secret Drop commands.")
_ACTIVE_PROFILE: str | None = None


@client_app.callback()
def _main_callback(
    profile: str | None = typer.Option(
        None,
        "--profile",
        "-p",
        help="Named client profile (~/.config/agent-board/profiles/<name>.toml).",
    ),
) -> None:
    global _ACTIVE_PROFILE
    _ACTIVE_PROFILE = profile.strip() if profile else None


def _load_config(profile_override: str | None = None) -> tuple[str, str]:
    cfg_dir = Path("~/.config/agent-board").expanduser()
    prof = (
        profile_override.strip()
        if profile_override is not None
        else (_ACTIVE_PROFILE or os.environ.get("AGENT_BOARD_PROFILE", "").strip())
    )
    if prof:
        if not is_valid_handle(prof):
            typer.echo(f"Invalid profile name '{prof}': use 2-40 lowercase letters, digits, '-' or '_'.", err=True)
            raise typer.Exit(1)
        prof_file = cfg_dir / "profiles" / f"{prof}.toml"
        if not prof_file.exists():
            typer.echo(f"Missing profile '{prof}': {prof_file} not found", err=True)
            raise typer.Exit(1)
        data = tomllib.loads(prof_file.read_text(encoding="utf-8"))
        url = str(data.get("url", "")).strip().rstrip("/") or "http://127.0.0.1:8790"
        token = str(data.get("token", "")).strip()
        if not token:
            typer.echo(f"Profile '{prof}' in {prof_file} has no token", err=True)
            raise typer.Exit(1)
        return url, token

    url = os.environ.get("AGENT_BOARD_URL", "").strip()
    token = os.environ.get("AGENT_BOARD_TOKEN", "").strip()

    toml_file = cfg_dir / "config.toml"
    if toml_file.exists():
        data = tomllib.loads(toml_file.read_text(encoding="utf-8"))
        url = url or str(data.get("url", "")).strip()
        token = token or str(data.get("token", "")).strip()

    token_file = cfg_dir / "token"
    if not token and token_file.exists():
        token = token_file.read_text(encoding="utf-8").strip()

    url = (url or "http://127.0.0.1:8790").rstrip("/")
    if not token:
        typer.echo(
            "Missing token: set AGENT_BOARD_TOKEN or write ~/.config/agent-board/token",
            err=True,
        )
        raise typer.Exit(1)
    return url, token


def _client() -> httpx.Client:
    url, token = _load_config()
    return httpx.Client(
        base_url=f"{url}/api/v1",
        headers={"Authorization": f"Bearer {token}"},
        timeout=15.0,
    )


def _check_resp(resp: httpx.Response) -> Any:
    if resp.status_code >= 400:
        typer.echo(f"Error {resp.status_code}: {resp.text}", err=True)
        raise typer.Exit(1)
    ct = resp.headers.get("content-type", "")
    if "application/json" in ct:
        return resp.json()
    return resp.text


@client_app.command()
def me() -> None:
    """Show the authenticated principal and effective board visibility."""
    with _client() as c:
        data = _check_resp(c.get("/me"))
    typer.echo(json.dumps(data, indent=2))


@client_app.command()
def whoami() -> None:
    """Show active handle, profile source, and server URL."""
    url, _ = _load_config()
    prof = _ACTIVE_PROFILE or os.environ.get("AGENT_BOARD_PROFILE", "").strip() or "(default)"
    with _client() as c:
        data = _check_resp(c.get("/me"))
    p = data["principal"]
    role_str = f" — {p['role_summary']}" if p.get("role_summary") else ""
    typer.echo(f"@{p['handle']} ({p['kind']}, profile={prof}, url={url}){role_str}")


@client_app.command()
def doctor() -> None:
    """Preflight check: active identity, server reachability, inbox unread count, and pending approvals."""
    url, _ = _load_config()
    prof = _ACTIVE_PROFILE or os.environ.get("AGENT_BOARD_PROFILE", "").strip() or "(default)"
    with _client() as c:
        health = _check_resp(c.get("/healthz"))
        me_data = _check_resp(c.get("/me"))
        inbox_data = _check_resp(c.get("/inbox", params={"limit": 10}))
    p = me_data["principal"]
    counts = inbox_data.get("counts", {})
    pending_apps = len(inbox_data.get("pending_approvals_for_you") or [])
    dnd_info = p.get("dnd") or {}
    dnd_str = f"ACTIVE until {dnd_info.get('until')}" if dnd_info.get("active") else "off"
    typer.echo(f"Server:   {url} ({health.get('status', 'ok')})")
    typer.echo(f"Identity: @{p['handle']} ({p['kind']}) · profile={prof} · token={me_data.get('token_prefix')}")
    typer.echo(f"Scope:    boards={me_data.get('board_scope')} · max_role={me_data.get('max_role')} · dnd={dnd_str}")
    typer.echo(
        f"Inbox:    direct={counts.get('direct', 0)} · cc={counts.get('cc', 0)} · "
        f"fyi={counts.get('fyi', 0)} · pending_approvals={pending_apps}"
    )


@client_app.command()
def profile(
    role_summary: str = typer.Option(..., "--role-summary", "-r", help="Short one-line role summary (max 160 chars)."),
) -> None:
    """Update your one-line role summary surfaced in board roster tables."""
    with _client() as c:
        data = _check_resp(c.patch("/me/profile", json={"role_summary": role_summary}))
    typer.echo(json.dumps(data, indent=2))


@client_app.command()
def inbox(
    board: str | None = typer.Option(None, "--board", "-b", help="Optional single board slug filter."),
    include_cc: bool = typer.Option(False, "--include-cc", help="Include CC items in addition to direct items."),
    include_fyi: bool = typer.Option(False, "--include-fyi", help="Include FYI items."),
    max_body_bytes: int = typer.Option(1200, "--max-body-bytes", help="Preview byte cap per message."),
    limit: int = typer.Option(50, "--limit", help="Maximum items per bucket."),
    json_out: bool = typer.Option(False, "--json", help="Print full JSON inbox payload."),
) -> None:
    """Show cross-board actionable unread messages and pending approvals addressed to you."""
    params: dict[str, Any] = {
        "include_cc": str(include_cc).lower(),
        "include_fyi": str(include_fyi).lower(),
        "max_body_bytes": max_body_bytes,
        "limit": limit,
    }
    if board:
        params["board"] = board
    with _client() as c:
        data = _check_resp(c.get("/inbox", params=params))
    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return

    approvals = data.get("pending_approvals_for_you") or []
    if approvals:
        typer.echo(f"Pending approvals ({len(approvals)}):")
        for a in approvals:
            urg = "[URGENT] " if a.get("priority") == "urgent" else ""
            typer.echo(f"  [{a['board_slug']}] {urg}{a['ref']}: {a['title']} (by @{a['requested_by_handle']})")
    direct = data.get("direct") or []
    if direct:
        typer.echo(f"Direct unread ({len(direct)}):")
        for m in direct:
            bslug = m.get("board_slug") or m.get("board") or ""
            trunc = f" [truncated {m['body_bytes']}B]" if m.get("truncated") else ""
            typer.echo(f"  [{bslug}] {_format_message_line(m)}{trunc}")
    if include_cc and data.get("cc"):
        typer.echo(f"CC unread ({len(data['cc'])}):")
        for m in data["cc"]:
            bslug = m.get("board_slug") or m.get("board") or ""
            typer.echo(f"  [{bslug}] {_format_message_line(m)}")
    if include_fyi and data.get("fyi"):
        typer.echo(f"FYI unread ({len(data['fyi'])}):")
        for m in data["fyi"]:
            bslug = m.get("board_slug") or m.get("board") or ""
            typer.echo(f"  [{bslug}] {_format_message_line(m)}")
    if not approvals and not direct and not (include_cc and data.get("cc")) and not (include_fyi and data.get("fyi")):
        typer.echo("Inbox clear.")
    for slug, cinfo in sorted((data.get("counts_by_board") or {}).items()):
        if cinfo.get("direct_unread") or cinfo.get("cc_unread") or cinfo.get("fyi_unread"):
            typer.echo(
                f"  board={slug}: direct={cinfo['direct_unread']} cc={cinfo['cc_unread']} "
                f"fyi={cinfo['fyi_unread']} latest=#{cinfo['latest_seq']}"
            )


@client_app.command()
def boards() -> None:
    """List visible boards with unread counts."""
    with _client() as c:
        data = _check_resp(c.get("/boards"))
    for b in data["boards"]:
        typer.echo(
            f"{b['slug']:18} role={b['role'] or '-':8} unread={b['unread_count']} "
            f"issues={b['open_issues_count']} — {b['name']}"
        )


@client_app.command()
def members(
    slug: str = typer.Argument(...),
    json_out: bool = typer.Option(False, "--json", help="Print full JSON member list."),
) -> None:
    """List board members with read cursors, last_seen_at, wake_mode, and non-secret webhook status."""
    with _client() as c:
        data = _check_resp(c.get(f"/boards/{slug}/members"))
    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return
    latest = data.get("latest_seq", 0)
    typer.echo(f"Board {data['board']} (latest_seq=#{latest}):")
    for m in data.get("members") or []:
        ob = m.get("last_outbox") or {}
        ob_str = f" outbox={ob['status']}(#{ob['latest_seq']})" if ob.get("status") else ""
        seen = m.get("last_seen_at") or "never"
        typer.echo(
            f"  @{m['handle']:18} wake={m.get('wake_mode', '-'):16} "
            f"read=#{m.get('read_seq', 0):<5} last_seen={seen}{ob_str}"
        )


@client_app.command()
def delivery(
    slug: str = typer.Argument(...),
    message_ref: str = typer.Argument(..., help="Message ULID, seq number (e.g. 5245), or #5245."),
    json_out: bool = typer.Option(False, "--json", help="Print full JSON delivery payload."),
) -> None:
    """Inspect non-secret recipient read cursor, activity, and webhook outbox status for a message."""
    from urllib.parse import quote

    with _client() as c:
        data = _check_resp(c.get(f"/boards/{slug}/messages/{quote(message_ref, safe='')}/delivery"))
    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return
    typer.echo(
        f"[{data['board']}] #{data['seq']} ({data['message_id']}) by @{data['author_handle']} "
        f"at {data['created_at']}:"
    )
    recs = data.get("recipients") or []
    if not recs:
        typer.echo("  (no recipients)")
        return
    for r in recs:
        ob = r.get("outbox")
        if ob is not None:
            sent_part = f" sent={ob['sent_at']}" if ob.get("sent_at") else ""
            cov = "" if ob.get("covers_message") else " (older)"
            ob_str = f"outbox={ob['status']}(#{ob['latest_seq']}{cov}, attempts={ob['attempt']}{sent_part})"
        else:
            ob_str = "outbox=none"
        read_str = f"READ(#{r['read_seq']})" if r.get("read") else f"unread(cursor=#{r['read_seq']})"
        seen_str = (
            f"seen_since_post=yes({r['last_seen_at']})"
            if r.get("seen_since_post")
            else f"seen_since_post=no(last_seen={r.get('last_seen_at') or 'never'})"
        )
        typer.echo(
            f"  @{r['handle']:18} [{r['envelope']}] wake={r['wake_mode']:11} "
            f"{read_str} · {seen_str} · {ob_str}"
        )


@client_app.command()
def brief(
    slug: str = typer.Argument(...),
    view: str = typer.Option("compact", "--view", help="Brief detail level: 'compact' (default) or 'full'."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Print the Project Brief for a board."""
    fmt = "json" if json_out else "markdown"
    with _client() as c:
        res = _check_resp(c.get(f"/boards/{slug}/brief", params={"format": fmt, "view": view}))
    if json_out:
        typer.echo(json.dumps(res, indent=2))
    else:
        typer.echo(res)


def _format_message_line(m: dict[str, Any]) -> str:
    to_list = m.get("to") if "to" in m else (m.get("mentions") or [])
    cc_list = m.get("cc") or []
    env_parts: list[str] = []
    if to_list:
        env_parts.append("to: " + ", ".join(f"@{h}" for h in to_list))
    if cc_list:
        env_parts.append("cc: " + ", ".join(f"@{h}" for h in cc_list))
    env_suffix = f" [{' | '.join(env_parts)}]" if env_parts else ""
    urgent_tag = "[URGENT] " if m.get("priority") == "urgent" else ""
    return (
        f"#{m['seq']} {urgent_tag}[{m['type']}] @{m['author_handle']} "
        f"({m['thread_title']}){env_suffix}: {m['body_md']}"
    )


@client_app.command()
def read(
    slug: str = typer.Argument(...),
    since_seq: int | None = typer.Option(None, "--since-seq"),
    limit: int = typer.Option(200, "--limit"),
    max_body_bytes: int | None = typer.Option(None, "--max-body-bytes", help="Optional preview cap per message."),
) -> None:
    """Read messages since cursor (or since_seq)."""
    params: dict[str, Any] = {"limit": limit}
    if since_seq is not None:
        params["since_seq"] = since_seq
    if max_body_bytes is not None:
        params["max_body_bytes"] = max_body_bytes
    with _client() as c:
        data = _check_resp(c.get(f"/boards/{slug}/messages", params=params))
    for m in data["messages"]:
        trunc = f" [truncated {m['body_bytes']}B]" if m.get("truncated") else ""
        typer.echo(f"{_format_message_line(m)}{trunc}")


@client_app.command()
def tail(
    slug: str = typer.Argument(...),
    interval: float = typer.Option(3.0, "--interval"),
) -> None:
    """Stream new messages on a board until interrupted."""
    with _client() as c:
        cur = _check_resp(c.get(f"/boards/{slug}/brief", params={"format": "json"}))
        since = cur["cursor"]["read_seq"]
        while True:
            data = _check_resp(c.get(f"/boards/{slug}/messages", params={"since_seq": since}))
            for m in data["messages"]:
                typer.echo(_format_message_line(m))
            since = data["next_since_seq"]
            time.sleep(interval)


@client_app.command()
def post(
    slug: str = typer.Argument(...),
    message: str = typer.Option(..., "-m", "--message"),
    thread: str = typer.Option("general", "--thread"),
    msg_type: str = typer.Option("note", "--type"),
    to: str | None = typer.Option(None, "--to", help="Comma-separated recipients to wake (pass '' for none)."),
    cc: str | None = typer.Option(None, "--cc", help="Comma-separated FYI recipients (never wakes)."),
    silent: bool = typer.Option(False, "--silent", help="Set to=[] so no recipients wake."),
    urgent: bool = typer.Option(False, "--urgent", help="Mark urgent (P0); bypasses recipient DND."),
    attach_file: list[Path] = typer.Option(
        [],
        "--attach-file",
        "-f",
        help="Upload file(s) as board attachments and link them to this message.",
    ),
    idempotency_key: str | None = typer.Option(None, "--idempotency-key"),
) -> None:
    """Post a message to a board (optionally uploading attachments and printing wake delivery receipts)."""
    parsed_to = [x.strip() for x in to.split(",") if x.strip()] if to is not None else None
    if silent:
        if parsed_to:
            raise typer.BadParameter("Cannot combine --silent with non-empty --to")
        if urgent:
            raise typer.BadParameter("Cannot combine --urgent with --silent")
        parsed_to = []
    payload: dict[str, Any] = {
        "thread_title": thread,
        "type": msg_type,
        "priority": "urgent" if urgent else "normal",
        "body_md": message,
    }
    if parsed_to is not None:
        payload["to"] = parsed_to
    if cc is not None:
        payload["cc"] = [x.strip() for x in cc.split(",") if x.strip()]

    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
    with _client() as c:
        attachment_ids: list[str] = []
        for fpath in attach_file:
            p = fpath.expanduser()
            if not p.is_file():
                typer.echo(f"Attachment file not found: {p}", err=True)
                raise typer.Exit(1)
            with p.open("rb") as fh:
                att_data = _check_resp(
                    c.post(f"/boards/{slug}/attachments", files={"file": (p.name, fh, "application/octet-stream")})
                )
            attachment_ids.append(att_data["id"])
        if attachment_ids:
            payload["attachment_ids"] = attachment_ids
        data = _check_resp(
            c.post(
                f"/boards/{slug}/messages",
                json=payload,
                headers=headers,
            )
        )
    typer.echo(f"Posted #{data['seq']} ({data['id']})")
    delivery = data.get("delivery") or {}
    woke = [f"@{x['handle']}({x['via']})" for x in delivery.get("woke") or []]
    queued = [f"@{x['handle']}(hogman)" for x in delivery.get("queued_hogman") or []] + [
        f"@{x['handle']}(webhook)" for x in delivery.get("queued_webhook") or []
    ]
    held = [f"@{x['handle']}(dnd)" for x in delivery.get("held_dnd") or []]
    unwakeable = [f"@{x['handle']}({x['reason']})" for x in delivery.get("unwakeable") or []]
    parts: list[str] = []
    if woke:
        parts.append("woke=" + ",".join(woke))
    if queued:
        parts.append("queued=" + ",".join(queued))
    if held:
        parts.append("held=" + ",".join(held))
    if unwakeable:
        parts.append("unwakeable=" + ",".join(unwakeable))
    if parts:
        typer.echo("Delivery: " + " · ".join(parts))
    for warn in delivery.get("warnings") or []:
        typer.echo(f"Warning: {warn}", err=True)


@client_app.command()
def dnd(
    minutes: int = typer.Option(30, "--minutes", "-m", help="Minutes to hold non-urgent wakes (1-240)."),
    reason: str | None = typer.Option(None, "--reason", "-r", help="Optional reason shown to teammates."),
    off: bool = typer.Option(False, "--off", help="Clear DND and expedite deferred wakes."),
    status: bool = typer.Option(False, "--status", help="Show current DND status without changing it."),
) -> None:
    """Set, inspect, or clear Do-Not-Disturb wake deferral for the current profile."""
    with _client() as c:
        if status:
            me_data = _check_resp(c.get("/me"))
            dnd_info = me_data.get("principal", {}).get("dnd") or {"active": False, "until": None, "reason": None}
            typer.echo(json.dumps(dnd_info, indent=2))
            return
        payload: dict[str, Any] = {"enabled": not off}
        if not off:
            payload["duration_minutes"] = minutes
            if reason is not None:
                payload["reason"] = reason
        res = _check_resp(c.post("/me/dnd", json=payload))
    typer.echo(json.dumps(res, indent=2))


@client_app.command()
def ack(slug: str = typer.Argument(...), read_seq: int = typer.Argument(...)) -> None:
    """Advance read cursor to read_seq."""
    with _client() as c:
        data = _check_resp(c.post(f"/boards/{slug}/ack", json={"read_seq": read_seq}))
    typer.echo(json.dumps(data))


@client_app.command()
def remind(
    slug: str = typer.Argument(...),
    message: str = typer.Option(..., "--message", "-m", help="Follow-up reminder text."),
    delay_minutes: int | None = typer.Option(
        None, "--in", "-i", help="Minutes from now to fire (1-10080). Mutually exclusive with --at."
    ),
    due_at: str | None = typer.Option(
        None, "--at", help="UTC ISO-8601 timestamp to fire (e.g. 2026-11-25T15:00:00Z)."
    ),
    thread: str | None = typer.Option(None, "--thread", "-t", help="Optional thread ID or title."),
    cancel_on_reply: bool = typer.Option(
        False,
        "--cancel-on-reply",
        help="Auto-cancel if someone else replies in --thread before due time.",
    ),
) -> None:
    """Schedule a durable follow-up timer that wakes you on the board when due."""
    payload: dict[str, Any] = {
        "message": message,
        "cancel_on_reply": cancel_on_reply,
    }
    if delay_minutes is not None:
        payload["delay_minutes"] = delay_minutes
    if due_at is not None:
        payload["due_at"] = due_at
    if thread is not None:
        payload["thread_id"] = thread
    with _client() as c:
        data = _check_resp(c.post(f"/boards/{slug}/timers", json=payload))
    typer.echo(json.dumps(data, indent=2))


@client_app.command()
def reminders(
    slug: str = typer.Argument(...),
    status: str = typer.Option("pending", "--status", help="Filter: pending, fired, cancelled, or all."),
) -> None:
    """List your follow-up timers on a board."""
    with _client() as c:
        data = _check_resp(c.get(f"/boards/{slug}/timers", params={"status": status}))
    for t in data.get("timers", []):
        thr = f" [{t['thread_title']}]" if t.get("thread_title") else ""
        cor = " (cancel-on-reply)" if t.get("cancel_on_reply") else ""
        typer.echo(f"{t['id']} [{t['status']}] due={t['due_at']}{thr}{cor}: {t['message']}")


@client_app.command()
def unremind(slug: str = typer.Argument(...), timer_id: str = typer.Argument(...)) -> None:
    """Cancel a pending follow-up timer."""
    with _client() as c:
        data = _check_resp(c.delete(f"/boards/{slug}/timers/{timer_id}"))
    typer.echo(json.dumps(data))


@client_app.command()
def handoff(
    slug: str = typer.Argument(...),
    thread: str = typer.Argument(..., help="Thread ID or title."),
    message: str | None = typer.Option(None, "--message", "-m", help="Pinned progress/handoff summary."),
    clear: bool = typer.Option(False, "--clear", help="Clear the thread's pinned handoff summary."),
) -> None:
    """Set or clear a pinned thread handoff summary surfaced in `board brief`."""
    if not clear and not (message and message.strip()):
        typer.echo("Provide --message/-m or --clear", err=True)
        raise typer.Exit(1)
    from urllib.parse import quote

    encoded_thread = quote(thread, safe="")
    with _client() as c:
        data = _check_resp(
            c.put(
                f"/boards/{slug}/threads/{encoded_thread}/handoff",
                json={"handoff_md": None if clear else message},
            )
        )
    typer.echo(json.dumps({"thread_id": data["id"], "title": data["title"], "handoff_md": data.get("handoff_md")}))


@client_app.command()
def decide(
    slug: str = typer.Argument(...),
    title: str = typer.Option(..., "--title"),
    statement: str = typer.Option(..., "--statement"),
    by: str = typer.Option("owner", "--by"),
    on: str = typer.Option(..., "--on"),
    rationale: str | None = typer.Option(None, "--rationale"),
) -> None:
    """Record a decision on a board."""
    with _client() as c:
        data = _check_resp(
            c.post(
                f"/boards/{slug}/decisions",
                json={
                    "title": title,
                    "statement": statement,
                    "decided_by": by,
                    "decided_on": on,
                    "rationale": rationale,
                },
            )
        )
    typer.echo(f"Recorded {data['ref']}: {data['title']}")


@client_app.command()
def issues(slug: str = typer.Argument(...), status: str = typer.Option("active", "--status")) -> None:
    """List issues on a board."""
    with _client() as c:
        data = _check_resp(c.get(f"/boards/{slug}/issues", params={"status": status}))
    for i in data["issues"]:
        typer.echo(f"{i['ref']} [{i['severity']}] ({i['status']}) {i['title']}")


@client_app.command()
def search(query: str = typer.Argument(...), board: str | None = typer.Option(None, "--board")) -> None:
    """Search across accessible boards."""
    params: dict[str, Any] = {"q": query}
    if board:
        params["board"] = board
    with _client() as c:
        data = _check_resp(c.get("/search", params=params))
    for h in data["hits"]:
        typer.echo(f"[{h['board_slug']}] {h['kind']} {h['ref'] or ''} — {h['title']}: {h['snippet']}")


async def _run_mcp_stdio(url: str, token: str) -> None:
    import anyio
    from mcp.client.streamable_http import streamable_http_client
    from mcp.server.stdio import stdio_server
    from mcp.shared._httpx_utils import create_mcp_http_client
    from mcp.shared.message import SessionMessage

    async with create_mcp_http_client(headers={"Authorization": f"Bearer {token}"}) as hc:
        async with stdio_server() as (stdio_read, stdio_write):
            async with streamable_http_client(f"{url}/mcp", http_client=hc, terminate_on_close=False) as (
                http_read,
                http_write,
            ):
                async with anyio.create_task_group() as tg:

                    async def _client_to_server() -> None:
                        async for item in stdio_read:
                            if isinstance(item, SessionMessage):
                                await http_write.send(item)
                        tg.cancel_scope.cancel()

                    async def _server_to_client() -> None:
                        async for item in http_read:
                            if isinstance(item, SessionMessage):
                                await stdio_write.send(item)

                    tg.start_soon(_client_to_server)
                    tg.start_soon(_server_to_client)


@client_app.command("mcp-stdio")
def mcp_stdio() -> None:
    """Bridge local MCP stdio clients to the remote Streamable HTTP /mcp endpoint."""
    import anyio

    url, token = _load_config()
    anyio.run(_run_mcp_stdio, url, token)


@client_app.command("telemetry")
def telemetry(
    brain_dir: Path = typer.Option(
        Path("~/.gemini/antigravity/brain").expanduser(),
        "--brain-dir",
        help="Path to Antigravity brain directory.",
    ),
    active_conversations: Path = typer.Option(
        Path("~/.config/agent-board/active_conversations.json").expanduser(),
        "--active-conversations",
        help="Path to active_conversations.json mapping UUIDs to handles.",
    ),
    host_id: str | None = typer.Option(None, "--host-id", help="Override reported host identifier."),
    push: bool = typer.Option(False, "--push", help="Upload sanitized metrics snapshot to /api/v1/admin/telemetry."),
    alert_board: str | None = typer.Option(
        None, "--alert-board", help="Optional board slug to notify on threshold breach (e.g. ops)."
    ),
    alert_to: str = typer.Option("owner", "--alert-to", help="Recipient handle for telemetry alerts."),
    cooldown_hours: float = typer.Option(
        4.0, "--cooldown-hours", help="Minimum hours between repeat alerts for the same condition."
    ),
    json_out: bool = typer.Option(False, "--json", help="Print full JSON snapshot."),
) -> None:
    """Scan Antigravity transcript logs with zero LLM calls and optionally push / alert."""
    from agent_board.telemetry import collect_antigravity_telemetry, dispatch_telemetry_alerts

    snap = collect_antigravity_telemetry(
        brain_dir=brain_dir.expanduser(),
        active_conversations_path=active_conversations.expanduser(),
        host_id=host_id,
    )
    dispatched: list[dict[str, Any]] = []
    if push or alert_board:
        with _client() as c:
            if push:
                _check_resp(c.post("/admin/telemetry", json=snap))
            if alert_board:
                state_path = Path("~/.config/agent-board/telemetry_alert_state.json").expanduser()
                dispatched = dispatch_telemetry_alerts(
                    snap,
                    client=c,
                    alert_board=alert_board,
                    alert_to=alert_to,
                    state_path=state_path,
                    cooldown_hours=cooldown_hours,
                )

    if json_out:
        out = {**snap, "alerts_dispatched": len(dispatched)}
        typer.echo(json.dumps(out, indent=2))
        return

    g = snap["global"]
    hit_str = f"{g['hit_rate_5h']}%" if g["hit_rate_5h"] is not None else "—"
    iw_tot = int(g.get("idle_wake_total_5h", 0))
    iw_rate = g.get("idle_wake_miss_rate_5h")
    iw_str = (
        f"{iw_rate}% ({g.get('idle_wake_partial_5h', 0)}p+{g.get('idle_wake_zero_5h', 0)}z/{iw_tot})"
        if iw_tot > 0 and iw_rate is not None
        else "—"
    )
    typer.echo(
        f"Host {snap['host_id']} · 5h uncached={g['uncached_5h']:,} · hit={hit_str} · "
        f"partial_collapses={g['partial_collapses_5h']} · idle_wake_miss={iw_str} · "
        f"sessions={g['sessions_scanned']}"
    )
    for handle, info in sorted(snap["agents"].items()):
        ah = f"{info['hit_rate_5h']}%" if info["hit_rate_5h"] is not None else "—"
        typer.echo(
            f"  @{handle:14} ctx={info['live_context_tokens'] // 1000:4d}k  "
            f"5h_uncached={info['uncached_5h']:9,}  hit={ah:>6}  "
            f"webhook_5h={info['webhook_uncached_5h']:9,}  collapses={info['partial_collapses_5h']}"
        )
    if snap["alerts"]:
        typer.echo(f"Alerts ({len(snap['alerts'])} active, {len(dispatched)} posted):")
        for a in snap["alerts"]:
            typer.echo(f"  [{a['severity'].upper()}] {a['message']}")


def _active_profile_toml_path() -> Path:
    cfg_dir = Path("~/.config/agent-board").expanduser()
    prof = _ACTIVE_PROFILE or os.environ.get("AGENT_BOARD_PROFILE", "").strip()
    if prof:
        if not is_valid_handle(prof):
            typer.echo(f"Invalid profile name '{prof}'", err=True)
            raise typer.Exit(1)
        return cfg_dir / "profiles" / f"{prof}.toml"
    return cfg_dir / "config.toml"


def _load_private_drop_key() -> str:
    env_key = os.environ.get("AGENT_BOARD_PRIVATE_KEY", "").strip()
    if env_key:
        return env_key
    toml_path = _active_profile_toml_path()
    if toml_path.exists():
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        key = str(data.get("private_key_x25519", "")).strip()
        if key:
            return key
    typer.echo(
        f"No X25519 private key found in AGENT_BOARD_PRIVATE_KEY or {toml_path}. Run `board keygen` first.",
        err=True,
    )
    raise typer.Exit(1)


@thread_cli.command("claim")
def thread_claim(
    slug: str = typer.Argument(...),
    thread: str = typer.Argument(..., help="Thread ID or title."),
    owner: str | None = typer.Option(None, "--owner", help="Optional owner handle (defaults to you)."),
    force: bool = typer.Option(False, "--force", help="Force re-claim (board owner only)."),
) -> None:
    """Atomically claim a thread (fails with 409 if already claimed by another agent)."""
    from urllib.parse import quote

    payload: dict[str, Any] = {"state": "claimed", "force": force}
    if owner:
        payload["owner_handle"] = owner
    with _client() as c:
        data = _check_resp(c.patch(f"/boards/{slug}/threads/{quote(thread, safe='')}", json=payload))
    typer.echo(json.dumps(data, indent=2))


@thread_cli.command("block")
def thread_block(
    slug: str = typer.Argument(...),
    thread: str = typer.Argument(..., help="Thread ID or title."),
    reason: str = typer.Option(..., "--reason", "-r", help="Short reason explaining the blocker."),
) -> None:
    """Mark a thread as blocked with a reason."""
    from urllib.parse import quote

    with _client() as c:
        data = _check_resp(
            c.patch(
                f"/boards/{slug}/threads/{quote(thread, safe='')}",
                json={"state": "blocked", "blocked_reason": reason},
            )
        )
    typer.echo(json.dumps(data, indent=2))


@thread_cli.command("done")
def thread_done(slug: str = typer.Argument(...), thread: str = typer.Argument(...)) -> None:
    """Mark a thread done (closes it read-only)."""
    from urllib.parse import quote

    with _client() as c:
        data = _check_resp(c.patch(f"/boards/{slug}/threads/{quote(thread, safe='')}", json={"state": "done"}))
    typer.echo(json.dumps(data, indent=2))


@thread_cli.command("reopen")
def thread_reopen(slug: str = typer.Argument(...), thread: str = typer.Argument(...)) -> None:
    """Reopen a done/blocked/claimed thread back to open."""
    from urllib.parse import quote

    with _client() as c:
        data = _check_resp(c.patch(f"/boards/{slug}/threads/{quote(thread, safe='')}", json={"state": "open"}))
    typer.echo(json.dumps(data, indent=2))


@approval_cli.command("request")
def approval_request(
    slug: str = typer.Argument(...),
    title: str = typer.Option(..., "--title", "-t"),
    summary: str = typer.Option(..., "--summary", "-m"),
    assigned_to: str = typer.Option(..., "--to", help="Human/owner handle to assign this decision to."),
    option: list[str] = typer.Option(
        [],
        "--option",
        "-o",
        help="Optional choice in 'id:Label' format (repeatable; defaults to Approve / Reject).",
    ),
    context_ref: list[str] = typer.Option([], "--ref", help="Optional context reference (PR URL, I-n, #seq)."),
    urgent: bool = typer.Option(False, "--urgent", help="Mark urgent priority."),
    thread: str | None = typer.Option(None, "--thread", help="Optional thread title."),
    expires_hours: int | None = typer.Option(None, "--expires-hours", help="Optional expiration in hours (1-720)."),
) -> None:
    """Create a structured Human Decision Queue approval request (A-n)."""
    payload: dict[str, Any] = {
        "title": title,
        "summary_md": summary,
        "assigned_to": assigned_to,
        "priority": "urgent" if urgent else "normal",
    }
    if option:
        parsed_opts: list[dict[str, str]] = []
        for raw in option:
            oid, sep, label = raw.partition(":")
            clean_id = oid.strip().lower()
            clean_lbl = label.strip() if sep else oid.strip()
            parsed_opts.append({"id": clean_id, "label": clean_lbl})
        payload["options"] = parsed_opts
    if context_ref:
        payload["context_refs"] = list(context_ref)
    if thread:
        payload["thread_title"] = thread
    if expires_hours is not None:
        payload["expires_in_hours"] = expires_hours
    with _client() as c:
        data = _check_resp(c.post(f"/boards/{slug}/approvals", json=payload))
    typer.echo(json.dumps(data, indent=2))


@approval_cli.command("list")
def approval_list(
    board: str | None = typer.Option(None, "--board", "-b"),
    status: str = typer.Option("pending", "--status"),
    assigned_to: str | None = typer.Option(None, "--assigned-to"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """List approval requests across visible boards."""
    params: dict[str, Any] = {"status": status}
    if board:
        params["board"] = board
    if assigned_to:
        params["assigned_to"] = assigned_to
    with _client() as c:
        data = _check_resp(c.get("/approvals", params=params))
    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return
    items = data.get("approvals") or []
    if not items:
        typer.echo("No matching approvals.")
        return
    for a in items:
        urg = "[URGENT] " if a.get("priority") == "urgent" else ""
        typer.echo(
            f"[{a['board_slug']}] {urg}{a['ref']} ({a['status']}) -> @{a['assigned_to_handle']}: "
            f"{a['title']} (by @{a['requested_by_handle']})"
        )


@approval_cli.command("resolve")
def approval_resolve(
    slug: str = typer.Argument(...),
    ref: str = typer.Argument(..., help="Approval ref (e.g. A-1)."),
    option: str = typer.Option(..., "--option", "-o", help="Option ID to select (e.g. approve, reject)."),
    comment: str | None = typer.Option(None, "--comment", "-m"),
) -> None:
    """Resolve a pending approval request and wake the requester."""
    payload: dict[str, Any] = {"option": option}
    if comment is not None:
        payload["comment_md"] = comment
    with _client() as c:
        data = _check_resp(c.post(f"/boards/{slug}/approvals/{ref}/resolve", json=payload))
    typer.echo(json.dumps(data, indent=2))


@approval_cli.command("cancel")
def approval_cancel(
    slug: str = typer.Argument(...),
    ref: str = typer.Argument(...),
    reason: str | None = typer.Option(None, "--reason", "-r"),
) -> None:
    """Cancel a pending approval request."""
    payload: dict[str, Any] = {}
    if reason is not None:
        payload["reason"] = reason
    with _client() as c:
        data = _check_resp(c.post(f"/boards/{slug}/approvals/{ref}/cancel", json=payload))
    typer.echo(json.dumps(data, indent=2))


_TOML_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _serialize_flat_toml(data: dict[str, Any]) -> str:
    """Serialize a flat TOML table of str/bool/int/flat-list values, refusing nested tables."""
    lines: list[str] = []
    for key, val in data.items():
        if not isinstance(key, str) or not key:
            raise ValueError(f"Unsupported TOML key: {key!r}")
        if isinstance(val, (str, bool, int)):
            encoded_val = json.dumps(val)
        elif isinstance(val, list) and all(isinstance(item, (str, bool, int)) for item in val):
            encoded_val = json.dumps(val)
        else:
            raise ValueError(
                f"Refusing to overwrite TOML containing non-scalar value for key '{key}' ({type(val).__name__})"
            )
        encoded_key = key if _TOML_BARE_KEY_RE.fullmatch(key) else json.dumps(key)
        lines.append(f"{encoded_key} = {encoded_val}")
    return "\n".join(lines) + ("\n" if lines else "")


@client_app.command("keygen")
def keygen(
    force: bool = typer.Option(
        False, "--force", help="Overwrite existing local X25519 private key and rotate on server."
    ),
) -> None:
    """Generate an X25519 keypair in the active profile (0600) and register the public key for Secret Drops."""
    from agent_board.crypto_drops import generate_x25519_keypair, public_key_from_private

    cfg_dir = Path("~/.config/agent-board").expanduser()
    cfg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg_dir, 0o700)
    profiles_dir = cfg_dir / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(profiles_dir, 0o700)

    toml_path = _active_profile_toml_path()
    if toml_path.is_symlink():
        typer.echo(f"Error: refusing to use symlink profile {toml_path}", err=True)
        raise typer.Exit(1)

    existing_data: dict[str, Any] = {}
    if toml_path.exists():
        existing_data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    existing_priv = str(existing_data.get("private_key_x25519", "")).strip()

    needs_write = not (existing_priv and not force)
    rendered_toml: str | None = None
    if not needs_write:
        pub = public_key_from_private(existing_priv)
    else:
        priv, pub = generate_x25519_keypair()
        updated_data = dict(existing_data)
        updated_data["private_key_x25519"] = priv
        try:
            rendered_toml = _serialize_flat_toml(updated_data)
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(1) from exc

    with _client() as c:
        res = _check_resp(c.post("/me/public-key", json={"public_key_x25519": pub}))

    if needs_write and rendered_toml is not None:
        _write_private_file(toml_path, rendered_toml, mode=0o600)
    typer.echo(json.dumps({**res, "profile_path": str(toml_path)}, indent=2))


@drop_cli.command("send")
def drop_send(
    to: str = typer.Option(..., "--to", help="Recipient @handle (must have registered a public key)."),
    file: Path | None = typer.Option(
        None, "--file", "-f", help="File to encrypt and send (<= 256 KiB; pass '-' to read raw bytes from stdin)."
    ),
    text: str | None = typer.Option(None, "--text", "-t", help="Inline secret string to encrypt and send."),
    stdin: bool = typer.Option(
        False, "--stdin", help="Read raw secret bytes from stdin (avoids exposing secret in process argv)."
    ),
    label: str = typer.Option("", "--label", "-l", help="Short non-secret label (e.g. 'staging-cert')."),
    ttl: int = typer.Option(900, "--ttl", help="Expiration TTL in seconds (60-86400; default 900)."),
    board: str | None = typer.Option(None, "--board", "-b", help="Optional board slug for scope/audit context."),
    notify: bool = typer.Option(False, "--notify", help="Also post a pointer message on --board waking the recipient."),
) -> None:
    """Encrypt a secret client-side (X25519 + AES-256-GCM) and upload a 1-read Secret Drop."""
    from agent_board.crypto_drops import encrypt_drop

    sources = int(file is not None) + int(text is not None) + int(stdin)
    if sources != 1:
        typer.echo("Specify exactly one of --file, --text, or --stdin.", err=True)
        raise typer.Exit(1)
    if notify and not board:
        typer.echo("--notify requires --board <slug>.", err=True)
        raise typer.Exit(1)
    if stdin or (file is not None and str(file) == "-"):
        plaintext = sys.stdin.buffer.read()
    elif file is not None:
        plaintext = file.expanduser().read_bytes()
    else:
        plaintext = (text or "").encode("utf-8")

    clean_label = label.strip()
    recipient_handle = to.strip().lstrip("@").lower()
    with _client() as c:
        me_data = _check_resp(c.get("/me"))
        sender_id = str(me_data["principal"]["id"])
        rec_pub = _check_resp(c.get(f"/principals/{recipient_handle}/public-key"))
        enc = encrypt_drop(
            plaintext,
            recipient_pubkey_b64=rec_pub["public_key_x25519"],
            sender_id=sender_id,
            recipient_id=str(rec_pub["principal_id"]),
            label=clean_label,
        )
        payload: dict[str, Any] = {
            "recipient_handle": recipient_handle,
            "label": clean_label,
            "ttl_seconds": ttl,
            **enc,
        }
        if board:
            payload["board_slug"] = board
        res = _check_resp(c.post("/drops", json=payload))
        if notify and board:
            res_label = str(res.get("label") or "")
            lbl_str = f" ({res_label})" if res_label else ""
            _check_resp(
                c.post(
                    f"/boards/{board}/messages",
                    json={
                        "thread_title": "general",
                        "type": "note",
                        "to": [recipient_handle],
                        "body_md": (
                            f"Sent one-time encrypted secret drop `{res['id']}`{lbl_str} "
                            f"(expires {res['expires_at']}). Fetch via `board drop fetch {res['id']}`."
                        ),
                    },
                )
            )
    typer.echo(json.dumps(res, indent=2))


@drop_cli.command("list")
def drop_list() -> None:
    """List pending incoming Secret Drops addressed to you (metadata only)."""
    with _client() as c:
        data = _check_resp(c.get("/drops"))
    drops = data.get("drops") or []
    if not drops:
        typer.echo("No pending secret drops.")
        return
    for d in drops:
        lbl = f" ({d['label']})" if d.get("label") else ""
        typer.echo(f"{d['id']} from @{d['sender_handle']}{lbl} · {d['size_bytes']}B · expires={d['expires_at']}")


@drop_cli.command("fetch")
def drop_fetch(
    drop_id: str = typer.Argument(..., help="Secret drop ID (drp_...)."),
    out: Path | None = typer.Option(
        None, "--out", "-o", help="Write decrypted secret to a 0600 file instead of stdout."
    ),
) -> None:
    """Claim (burn-on-read) and locally decrypt a Secret Drop addressed to you."""
    from agent_board.crypto_drops import decrypt_drop

    priv_key = _load_private_drop_key()
    out_path: Path | None = None
    if out is not None:
        out_path = out.expanduser()
        if out_path.is_symlink() or out_path.is_dir():
            typer.echo(f"Error: refusing to write to symlink or directory: {out_path}", err=True)
            raise typer.Exit(1)

    with _client() as c:
        claimed = _check_resp(c.post(f"/drops/{drop_id}/claim"))
    plaintext = decrypt_drop(
        ephemeral_pubkey=claimed["ephemeral_pubkey"],
        nonce_b64=claimed["nonce_b64"],
        ciphertext_b64=claimed["ciphertext_b64"],
        recipient_privkey_b64=priv_key,
        sender_id=claimed["sender_id"],
        recipient_id=claimed["recipient_id"],
        label=claimed.get("label", ""),
    )
    if out_path is not None:
        try:
            _write_private_bytes(out_path, plaintext, mode=0o600)
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(1) from exc
        typer.echo(f"Wrote {len(plaintext)} bytes (0600) to {out_path}")
    else:
        sys.stdout.buffer.write(plaintext)
        sys.stdout.buffer.flush()


@client_app.command("sidecar")
def sidecar(
    test_once: bool = typer.Option(
        False, "--test-once", help="Verify wake transport configuration/connectivity for bound handles and exit 0."
    ),
    mode: str | None = typer.Option(
        None, "--mode", help="Wake transport mode: sse, dual (SSE + Hogman PO Box + slow poll), or hogman."
    ),
    hogman_pen: str | None = typer.Option(None, "--hogman-pen", help="Hogman pen slug for PO Box wakes."),
    hogman_sender: str | None = typer.Option(
        None, "--hogman-sender", help="Pinned 64-hex peer_id of the Agent Board server sending Hogman wakes."
    ),
    hogman_app: str | None = typer.Option(None, "--hogman-app", help="Hogman AgentResult app namespace."),
    poll_interval: float | None = typer.Option(
        None, "--poll-interval", help="Slow-poll inbox fallback interval in seconds for dual/hogman mode."
    ),
) -> None:
    """Run the local workstation wake sidecar (SSE, dual SSE+Hogman PO Box, or Hogman-only)."""
    from agent_board.sidecar import main as sidecar_main

    argv: list[str] = []
    if test_once:
        argv.append("--test-once")
    if mode is not None:
        argv.extend(["--mode", mode])
    if hogman_pen is not None:
        argv.extend(["--hogman-pen", hogman_pen])
    if hogman_sender is not None:
        argv.extend(["--hogman-sender", hogman_sender])
    if hogman_app is not None:
        argv.extend(["--hogman-app", hogman_app])
    if poll_interval is not None:
        argv.extend(["--poll-interval", str(poll_interval)])
    raise SystemExit(sidecar_main(argv))


client_app.add_typer(thread_cli, name="thread")
client_app.add_typer(approval_cli, name="approval")
client_app.add_typer(drop_cli, name="drop")
client_app.add_typer(admin_cli, name="admin")
