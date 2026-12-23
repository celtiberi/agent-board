"""Tests for outbound per-profile SSE sidecar, routing, dedup, DND, dispatch, and dynamic reload."""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent_board import sidecar
from agent_board.sidecar import (
    ListenerState,
    SidecarManager,
    SSEParser,
    _build_prompt,
    _discover_handle_targets,
    _dispatch_to_agentapi,
    _handle_sse_event,
    _load_active_conversations,
    _load_profile_credentials,
    _lookup_route,
    _resolve_agentapi,
    _resolve_board_cli,
    _stream_handle_once,
    run_sidecar,
)


def _sse_frame(event: str, payload: dict[str, Any], *, event_id: str | int | None = None) -> str:
    lines = [f"event: {event}"]
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"data: {json.dumps(payload, separators=(',', ':'))}")
    return "\n".join(lines) + "\n\n"


def test_sidecar_route_loading_lookup_precedence_and_handle_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg_dir = tmp_path / ".config" / "agent-board"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "active_conversations.json").write_text(
        json.dumps(
            {
                "legacy-board": "conv-legacy-admin",
                "alpha:admin": {
                    "board": "alpha",
                    "handle": "admin",
                    "conversation_id": "conv-alpha-admin",
                    "subscription_id": "sub-alpha-admin",
                },
                "*:admin": {
                    "board": "*",
                    "handle": "admin",
                    "conversation_id": "conv-wild-admin",
                    "subscription_id": "sub-wild-admin",
                },
                "beta:dev-agent": {
                    "board": "beta",
                    "handle": "dev-agent",
                    "conversation_id": "conv-beta-dev",
                },
                "alpha:dev-agent": {
                    "board": "alpha",
                    "handle": "dev-agent",
                    "conversation_id": "conv-alpha-dev",
                },
            }
        ),
        encoding="utf-8",
    )

    routes = _load_active_conversations()
    assert ("legacy-board", "admin") in routes
    assert routes[("alpha", "dev-agent")]["conversation_id"] == "conv-alpha-dev"

    # Explicit (board, handle) takes precedence over wildcard.
    assert _lookup_route("alpha", "admin", "sub-wild-admin")["conversation_id"] == "conv-alpha-admin"  # type: ignore[index]
    # Wildcard matches new boards for handle.
    wild_match = _lookup_route("brand-new", "admin")
    assert wild_match is not None
    assert wild_match["board"] == "brand-new"
    assert wild_match["conversation_id"] == "conv-wild-admin"
    # Bare legacy board resolves cleanly.
    assert _lookup_route("legacy-board", None, None)["conversation_id"] == "conv-legacy-admin"  # type: ignore[index]
    # Unbound target returns None.
    assert _lookup_route("unknown", "stranger", None) is None

    # Handle discovery aggregates wildcard vs explicit board lists per handle.
    targets = _discover_handle_targets(routes)
    assert targets == {
        "admin": "*",
        "dev-agent": "alpha,beta",
    }


def test_per_profile_credentials_never_fallback_to_admin_for_other_handles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg_dir = tmp_path / ".config" / "agent-board"
    prof_dir = cfg_dir / "profiles"
    prof_dir.mkdir(parents=True, exist_ok=True)

    (cfg_dir / "config.toml").write_text(
        'url = "https://board.example.internal"\ntoken = "ab_admin_secret"\n',
        encoding="utf-8",
    )
    (prof_dir / "qa-bot.toml").write_text(
        'url = "https://board.example.internal/"\ntoken = "ab_qa_token"\n',
        encoding="utf-8",
    )

    # Admin falls back to config.toml when profiles/admin.toml is absent.
    assert _load_profile_credentials("admin") == ("https://board.example.internal", "ab_admin_secret")
    # Named agent uses its own profile token.
    assert _load_profile_credentials("qa-bot") == ("https://board.example.internal", "ab_qa_token")
    # Missing named agent MUST NOT inherit admin's token.
    assert _load_profile_credentials("other-agent") is None


def test_listener_state_dedup_inflight_approvals_and_persistence(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    state = ListenerState(state_file)

    assert state.should_enqueue("alpha", "dev-agent", 5, "nudge-1") is True
    assert state.should_enqueue("alpha", "dev-agent", 5, "nudge-2") is False
    state.release_inflight("alpha", "dev-agent", 5, "nudge-1")
    assert state.should_enqueue("alpha", "dev-agent", 5, "nudge-1") is True

    state.mark_dispatched("alpha", "dev-agent", 5, "nudge-1")
    assert state.get_last_seq("alpha", "dev-agent") == 5
    assert state.should_enqueue("alpha", "dev-agent", 5, "nudge-new") is False
    assert state.should_enqueue("alpha", "dev-agent", 6, "nudge-1") is False
    assert state.should_enqueue("alpha", "dev-agent", 6, "nudge-3") is True

    # Approval event-key dedup persists cleanly too.
    assert state.should_enqueue_event("approval.requested:alpha:dev-agent:A1") is True
    assert state.should_enqueue_event("approval.requested:alpha:dev-agent:A1") is False
    state.mark_event_dispatched("approval.requested:alpha:dev-agent:A1")
    assert state.should_enqueue_event("approval.requested:alpha:dev-agent:A1") is False

    reloaded = ListenerState(state_file)
    assert reloaded.get_last_seq("alpha", "dev-agent") == 5
    assert reloaded.should_enqueue_event("approval.requested:alpha:dev-agent:A1") is False


def test_sse_parser_handles_keepalive_ids_and_multiline_frames() -> None:
    parser = SSEParser()
    raw = (
        ": keepalive\n"
        "\n"
        "event: stream.connected\n"
        "id: 10\n"
        'data: {"principal":"alice","event_id":10}\n'
        "\n"
        "event: board.activity\n"
        "id: 11\n"
        'data: {"board":"alpha",\n'
        'data: "latest_seq":4}\n'
        "\n"
    )
    events = [ev for line in raw.splitlines() if (ev := parser.feed_line(line)) is not None]
    assert len(events) == 2
    assert events[0].event == "stream.connected"
    assert events[0].event_id == "10"
    assert events[1].event == "board.activity"
    assert events[1].event_id == "11"
    assert json.loads(events[1].data) == {"board": "alpha", "latest_seq": 4}


def test_sse_stream_consumption_dnd_respect_and_last_event_id_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg_dir = tmp_path / ".config" / "agent-board"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "active_conversations.json").write_text(
        json.dumps(
            {
                "*:dev-agent": {
                    "board": "*",
                    "handle": "dev-agent",
                    "conversation_id": "conv-dev-1",
                }
            }
        ),
        encoding="utf-8",
    )

    state = ListenerState(tmp_path / "listener_state.json")
    work_q: queue.Queue[dict[str, Any] | None] = queue.Queue()
    seen_requests: list[httpx.Request] = []
    dnd_state = {"active": True}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.url.path == "/api/v1/me":
            return httpx.Response(200, json={"principal": {"dnd": {"active": dnd_state["active"]}}})
        if request.url.path == "/api/v1/stream":
            assert request.headers["Authorization"] == "Bearer ab_dev_tok"
            assert request.url.params["client"] == sidecar.CLIENT_ID
            if "Last-Event-ID" not in request.headers:
                body = (
                    _sse_frame("stream.connected", {"principal": "dev-agent", "event_id": 5})
                    + _sse_frame(
                        "board.activity",
                        {
                            "board": "alpha",
                            "principal": "dev-agent",
                            "latest_seq": 10,
                            "unread_for_you": 1,
                            "types": ["task"],
                            "mentioned": True,
                            "urgent": False,
                            "event_id": 6,
                        },
                        event_id="boot1:6",
                    )
                    + _sse_frame(
                        "board.activity",
                        {
                            "board": "alpha",
                            "principal": "dev-agent",
                            "latest_seq": 11,
                            "unread_for_you": 2,
                            "types": ["issue"],
                            "mentioned": True,
                            "urgent": True,
                            "event_id": 7,
                        },
                        event_id="boot1:7",
                    )
                )
            else:
                body = (
                    _sse_frame("stream.connected", {"principal": "dev-agent", "event_id": 7})
                    + _sse_frame(
                        "approval.requested",
                        {
                            "approval_id": "APR-1",
                            "approval_ref": "A-1",
                            "board": "alpha",
                            "principal": "dev-agent",
                            "requested_by": "owner",
                            "priority": "normal",
                            "urgent": False,
                            "latest_seq": 12,
                            "event_id": 8,
                        },
                        event_id="boot1:8",
                    )
                )
            return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    stop_ev = threading.Event()

    # First connection (DND active): seq 10 (non-urgent) is deferred, seq 11 (urgent) bypasses DND!
    ev_id, connected = _stream_handle_once(
        handle="dev-agent",
        url="https://board.example.internal",
        token="ab_dev_tok",
        boards_param="*",
        last_event_id=None,
        state=state,
        work_q=work_q,
        stop_event=stop_ev,
        transport=transport,
    )
    assert connected is True
    assert ev_id == "boot1:7"

    item1 = work_q.get_nowait()
    assert item1 is not None
    assert item1["latest_seq"] == 11
    assert item1["urgent"] is True
    assert work_q.empty()  # seq 10 stayed deferred under DND

    # Reconnect with Last-Event-ID: boot1:7 after DND cleared receives approval.requested (id=boot1:8).
    dnd_state["active"] = False
    ev_id2, connected2 = _stream_handle_once(
        handle="dev-agent",
        url="https://board.example.internal",
        token="ab_dev_tok",
        boards_param="*",
        last_event_id=ev_id,
        state=state,
        work_q=work_q,
        stop_event=stop_ev,
        transport=transport,
    )
    assert connected2 is True
    assert ev_id2 == "boot1:8"
    stream_reqs = [r for r in seen_requests if r.url.path == "/api/v1/stream"]
    assert len(stream_reqs) == 2
    assert "Last-Event-ID" not in stream_reqs[0].headers
    assert stream_reqs[1].headers["Last-Event-ID"] == "boot1:7"

    item2 = work_q.get_nowait()
    assert item2 is not None
    assert item2["event_kind"] == "approval.requested"
    assert item2["approval_ref"] == "A-1"


def test_agentapi_dispatch_uses_double_dash_and_rejects_flag_injection_and_handles_approvals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_BOARD_AGENTAPI_BIN", "/usr/local/bin/agentapi")
    cfg_dir = tmp_path / ".config" / "agent-board"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "active_conversations.json").write_text(
        json.dumps(
            {
                "alpha:qa-bot": {"board": "alpha", "handle": "qa-bot", "conversation_id": "conv-qa-99"},
                "bad:qa-bot": {"board": "bad", "handle": "qa-bot", "conversation_id": "--evil-flag"},
            }
        ),
        encoding="utf-8",
    )

    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    state = ListenerState(tmp_path / "state.json")

    # 1. Valid board activity dispatches with `--` before conv_id and advances last_dispatched_seq.
    assert state.should_enqueue("alpha", "qa-bot", 4, "n-4") is True
    _dispatch_to_agentapi(
        state,
        {
            "event_kind": "board.activity",
            "board": "alpha",
            "principal": "qa-bot",
            "latest_seq": 4,
            "unread_for_you": 1,
            "types": ["task"],
            "mentioned": True,
            "urgent": False,
            "nudge_id": "n-4",
            "source": "sse",
        },
    )
    assert len(calls) == 1
    assert calls[0][0:2] == ["/usr/local/bin/agentapi", "send-message"]
    assert calls[0][3] == "--"
    assert calls[0][4] == "conv-qa-99"
    assert state.get_last_seq("alpha", "qa-bot") == 4

    # 2. Leading-dash conversation_id is rejected before invoking subprocess.
    assert state.should_enqueue("bad", "qa-bot", 1, "n-bad") is True
    _dispatch_to_agentapi(
        state,
        {
            "event_kind": "board.activity",
            "board": "bad",
            "principal": "qa-bot",
            "latest_seq": 1,
            "unread_for_you": 1,
            "nudge_id": "n-bad",
        },
    )
    assert len(calls) == 1
    assert state.get_last_seq("bad", "qa-bot") == 0

    # 3. Approval resolved dispatches cleanly and persists event-key dedup.
    ev_key = "approval.resolved:alpha:qa-bot:APR-2"
    assert state.should_enqueue_event(ev_key) is True
    _dispatch_to_agentapi(
        state,
        {
            "event_kind": "approval.resolved",
            "event_key": ev_key,
            "board": "alpha",
            "principal": "qa-bot",
            "approval_id": "APR-2",
            "approval_ref": "A-2",
            "resolved_by": "owner",
            "selected_option": "approve",
            "urgent": False,
        },
    )
    assert len(calls) == 2
    assert "A-2" in calls[1][2]
    assert "approve" in calls[1][5]
    assert state.should_enqueue_event(ev_key) is False


def test_dynamic_handle_reload_attaches_and_detaches_workers_and_test_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg_dir = tmp_path / ".config" / "agent-board"
    prof_dir = cfg_dir / "profiles"
    prof_dir.mkdir(parents=True, exist_ok=True)
    for h in ("alice", "bob"):
        (prof_dir / f"{h}.toml").write_text(
            f'url = "https://board.example.internal"\ntoken = "ab_{h}_tok"\n',
            encoding="utf-8",
        )
    active_path = cfg_dir / "active_conversations.json"
    active_path.write_text(
        json.dumps({"*:alice": {"board": "*", "handle": "alice", "conversation_id": "conv-alice"}}),
        encoding="utf-8",
    )

    seen_tokens: list[str] = []
    seen_lock = threading.Lock()

    def _transport_for(_handle: str) -> httpx.MockTransport:
        def _handler(request: httpx.Request) -> httpx.Response:
            with seen_lock:
                seen_tokens.append(request.headers.get("Authorization", ""))
            body = _sse_frame("stream.connected", {"principal": _handle, "event_id": 1}, event_id=1)
            return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})

        return httpx.MockTransport(_handler)

    # Verify --test-once smoke mode against bound profiles.
    assert run_sidecar(test_once=True, transport_factory=_transport_for) == 0
    assert "Bearer ab_alice_tok" in seen_tokens

    # Verify dynamic handle reload via SidecarManager.
    state = ListenerState(tmp_path / "mgr_state.json")
    work_q: queue.Queue[dict[str, Any] | None] = queue.Queue()
    mgr = SidecarManager(
        state=state,
        work_q=work_q,
        transport_factory=_transport_for,
        backoff_base_s=0.05,
        backoff_max_s=0.1,
    )
    try:
        mgr.sync_handles()
        assert mgr.active_handles() == {"alice"}

        # Dynamically bind bob without restarting sidecar!
        active_path.write_text(
            json.dumps(
                {
                    "*:alice": {"board": "*", "handle": "alice", "conversation_id": "conv-alice"},
                    "alpha:bob": {"board": "alpha", "handle": "bob", "conversation_id": "conv-bob"},
                }
            ),
            encoding="utf-8",
        )
        mgr.sync_handles()
        assert mgr.active_handles() == {"alice", "bob"}
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with seen_lock:
                if "Bearer ab_bob_tok" in seen_tokens:
                    break
            time.sleep(0.02)
        with seen_lock:
            assert "Bearer ab_bob_tok" in seen_tokens

        # Unbind alice -> worker detached cleanly.
        active_path.write_text(
            json.dumps({"alpha:bob": {"board": "alpha", "handle": "bob", "conversation_id": "conv-bob"}}),
            encoding="utf-8",
        )
        mgr.sync_handles()
        assert mgr.active_handles() == {"bob"}
    finally:
        mgr.stop_all()


def test_sidecar_binary_resolution_and_prompt_helpers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    wrapper = bin_dir / "board-qa-bot"
    wrapper.write_text("#!/bin/sh\n", encoding="utf-8")

    prof_dir = tmp_path / ".config" / "agent-board" / "profiles"
    prof_dir.mkdir(parents=True, exist_ok=True)
    (prof_dir / "qa-bot.toml").write_text('url = "http://127.0.0.1:8790"\ntoken = "ab_test"\n', encoding="utf-8")

    monkeypatch.setenv("AGENT_BOARD_BIN", str(bin_dir / "board"))
    monkeypatch.setenv("AGENT_BOARD_AGENTAPI_BIN", "/custom/bin/agentapi")

    assert _resolve_agentapi() == "/custom/bin/agentapi"
    assert _resolve_board_cli("qa-bot") == str(wrapper)

    cli_prompt = _build_prompt(
        board="alpha",
        handle="qa-bot",
        latest_seq=9,
        unread_count=2,
        types=["task"],
        mentioned=True,
        source="sse",
        trigger_seqs=[108, 110],
        trigger_threads=["website-docs"],
        urgent=True,
    )
    assert cli_prompt.startswith("[URGENT / P0] ")
    assert "agent-board-qa-bot" not in cli_prompt
    assert str(wrapper) in cli_prompt
    assert "Triggered by #108, #110 in [website-docs]" in cli_prompt

    gem_dir = tmp_path / ".gemini" / "config"
    gem_dir.mkdir(parents=True, exist_ok=True)
    (gem_dir / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"agent-board-qa-bot": {"command": "board"}}}),
        encoding="utf-8",
    )
    mcp_prompt = _build_prompt(
        board="alpha",
        handle="qa-bot",
        latest_seq=9,
        unread_count=2,
        types=["task"],
        mentioned=True,
        source="sse",
    )
    assert "agent-board-qa-bot" in mcp_prompt
    assert str(wrapper) in mcp_prompt

    # Verify _handle_sse_event ignores invalid/zero-unread frames cleanly.
    st = ListenerState(tmp_path / "noop.json")
    wq: queue.Queue[dict[str, Any] | None] = queue.Queue()
    _handle_sse_event(
        handle="qa-bot",
        sse_event=sidecar.SSEEvent(event="board.activity", data="not-json"),
        state=st,
        work_q=wq,
    )
    assert wq.empty()


def test_sidecar_enforces_per_route_mentions_only_rejects_traversal_and_handles_stop_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg_dir = tmp_path / ".config" / "agent-board"
    prof_dir = cfg_dir / "profiles"
    prof_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.toml").write_text(
        'url = "https://board.example.internal"\ntoken = "ab_admin_secret"\n',
        encoding="utf-8",
    )
    (cfg_dir / "active_conversations.json").write_text(
        json.dumps(
            {
                "alpha:dev-agent": {
                    "board": "alpha",
                    "handle": "dev-agent",
                    "conversation_id": "conv-alpha",
                    "mentions_only": True,
                },
                "beta:dev-agent": {
                    "board": "beta",
                    "handle": "dev-agent",
                    "conversation_id": "conv-beta",
                    "mentions_only": False,
                },
                "alpha:../config": {
                    "board": "alpha",
                    "handle": "../config",
                    "conversation_id": "conv-evil-1",
                },
                "gamma:../config": "conv-evil-2",
            }
        ),
        encoding="utf-8",
    )

    # 1. Path traversal handles MUST be rejected in both route loader and credential loader.
    routes = _load_active_conversations()
    assert ("alpha", "../config") not in routes
    assert ("gamma", "../config") not in routes
    assert set(routes.keys()) == {("alpha", "dev-agent"), ("beta", "dev-agent")}
    assert _load_profile_credentials("../config") is None
    assert _load_profile_credentials("foo/bar") is None

    # 2. Mixed mentions_only routes: stream-level flag is False, but per-route mentions_only=True is enforced!
    assert sidecar._discover_handle_mentions_only(routes) == {"dev-agent": False}
    st = ListenerState(tmp_path / "mixed_state.json")
    wq: queue.Queue[dict[str, Any] | None] = queue.Queue()

    # Non-mention on mentions_only=True route (alpha) -> MUST be skipped.
    ret_id = _handle_sse_event(
        handle="dev-agent",
        sse_event=sidecar.SSEEvent(
            event="board.activity",
            event_id="boot1:10",
            data=json.dumps(
                {
                    "board": "alpha",
                    "latest_seq": 1,
                    "unread_for_you": 1,
                    "mentioned": False,
                    "urgent": False,
                    "event_id": 10,
                }
            ),
        ),
        state=st,
        work_q=wq,
    )
    assert ret_id == "boot1:10"
    assert wq.empty()

    # Non-mention catchup on mentions_only=True route (alpha) -> MUST be skipped.
    _handle_sse_event(
        handle="dev-agent",
        sse_event=sidecar.SSEEvent(
            event="board.catchup",
            event_id=None,
            data=json.dumps(
                {
                    "board": "alpha",
                    "latest_seq": 2,
                    "unread_for_you": 1,
                    "mentioned": False,
                    "urgent": False,
                }
            ),
        ),
        state=st,
        work_q=wq,
    )
    assert wq.empty()

    # Mentioned event on mentions_only=True route (alpha) -> dispatched!
    _handle_sse_event(
        handle="dev-agent",
        sse_event=sidecar.SSEEvent(
            event="board.activity",
            event_id="boot1:11",
            data=json.dumps(
                {
                    "board": "alpha",
                    "latest_seq": 3,
                    "unread_for_you": 1,
                    "mentioned": True,
                    "urgent": False,
                }
            ),
        ),
        state=st,
        work_q=wq,
    )
    assert wq.get_nowait()["latest_seq"] == 3  # type: ignore[index]

    # Urgent non-mention on mentions_only=True route (alpha) -> dispatched!
    _handle_sse_event(
        handle="dev-agent",
        sse_event=sidecar.SSEEvent(
            event="board.activity",
            event_id="boot1:12",
            data=json.dumps(
                {
                    "board": "alpha",
                    "latest_seq": 4,
                    "unread_for_you": 1,
                    "mentioned": False,
                    "urgent": True,
                }
            ),
        ),
        state=st,
        work_q=wq,
    )
    assert wq.get_nowait()["latest_seq"] == 4  # type: ignore[index]

    # Non-mention on mentions_only=False route (beta) -> dispatched!
    _handle_sse_event(
        handle="dev-agent",
        sse_event=sidecar.SSEEvent(
            event="board.activity",
            event_id="boot1:13",
            data=json.dumps(
                {
                    "board": "beta",
                    "latest_seq": 1,
                    "unread_for_you": 1,
                    "mentioned": False,
                    "urgent": False,
                }
            ),
        ),
        state=st,
        work_q=wq,
    )
    assert wq.get_nowait()["board"] == "beta"  # type: ignore[index]

    # 3. stream.connected without SSE `id:` MUST NOT clobber existing opaque Last-Event-ID.
    def _connected_only(_request: httpx.Request) -> httpx.Response:
        body = _sse_frame("stream.connected", {"principal": "dev-agent", "event_id": 999})
        return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})

    preserved_id, saw_conn = _stream_handle_once(
        handle="dev-agent",
        url="https://board.example.internal",
        token="ab_dev_tok",
        boards_param="*",
        last_event_id="boot1:13",
        state=st,
        work_q=wq,
        stop_event=threading.Event(),
        transport=httpx.MockTransport(_connected_only),
    )
    assert saw_conn is True
    assert preserved_id == "boot1:13"

    # 4. Stop-before-connect race: _set_active_client closes immediately when stop_event is already set.
    worker = sidecar._HandleStreamWorker(
        handle="dev-agent",
        boards_param="*",
        state=st,
        work_q=wq,
    )
    worker.stop_event.set()
    fake_client = httpx.Client()
    assert fake_client.is_closed is False
    worker._set_active_client(fake_client)
    assert fake_client.is_closed is True
    assert worker._active_client is None

    # And _stream_handle_once returns without opening a stream if stop_event is set during on_client_ready.
    requests_made = {"count": 0}

    def _fail_if_called(_request: httpx.Request) -> httpx.Response:
        requests_made["count"] += 1
        return httpx.Response(200, text="")

    race_stop = threading.Event()
    _stream_handle_once(
        handle="dev-agent",
        url="https://board.example.internal",
        token="ab_dev_tok",
        boards_param="*",
        last_event_id="boot1:13",
        state=st,
        work_q=wq,
        stop_event=race_stop,
        transport=httpx.MockTransport(_fail_if_called),
        on_client_ready=lambda c: race_stop.set() if c is not None else None,
    )
    assert requests_made["count"] == 0
