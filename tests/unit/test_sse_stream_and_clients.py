"""Tests for outbound SSE (`GET /api/v1/stream`), catch-up, replay, DND, and multi-client presence."""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import socket
import sqlite3
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from datetime import timedelta
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from agent_board.app import create_app
from agent_board.cli import _GracefulServer
from agent_board.http import routes_stream
from agent_board.ids import new_ulid, utc_now, utc_now_iso
from agent_board.nudger.worker import NudgeWorker
from agent_board.services import approvals as approvals_svc
from agent_board.services import boards as boards_svc
from agent_board.services import delivery as delivery_svc
from agent_board.services import messages as messages_svc
from agent_board.services.auth import create_token, revoke_token, set_membership
from agent_board.services.event_bus import EventBus
from agent_board.sidecar import SSEEvent, SSEParser


def _build_stream_app(services: Any) -> Any:
    asgi_app = create_app(services, enable_background_tasks=False)
    fastapi_app = asgi_app.app
    paths = {getattr(r, "path", None) for r in fastapi_app.routes}
    if "/api/v1/stream" not in paths:
        fastapi_app.include_router(routes_stream.router, prefix="/api/v1")
    return asgi_app


@asynccontextmanager
async def _live_asgi_server(app: Any) -> AsyncIterator[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(64)
    port = sock.getsockname()[1]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    serve_task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(serve_task, timeout=3.0)
        except TimeoutError:
            serve_task.cancel()
        sock.close()


def _parse_sse_text(raw_text: str) -> list[SSEEvent]:
    parser = SSEParser()
    events: list[SSEEvent] = []
    for line in raw_text.splitlines():
        ev = parser.feed_line(line)
        if ev is not None:
            events.append(ev)
    return events


def test_stream_auth_board_scope_and_query_validation(env: Any) -> None:
    boards_svc.create_board(
        env.services,
        env.owner_ctx,
        slug="secret",
        name="Secret Board",
        purpose="Owner only board.",
    )
    scoped_tok = create_token(
        env.services,
        env.owner_ctx,
        principal_handle="bob",
        name="bob-alpha-only",
        board_scope=["alpha"],
        max_role="agent",
    )["token"]

    app = _build_stream_app(env.services)
    with TestClient(app) as client:
        # Missing / invalid Bearer -> 401
        assert client.get("/api/v1/stream?once=true").status_code == 401
        assert client.get("/api/v1/stream?once=true", headers={"Authorization": "Bearer ab_bogus"}).status_code == 401

        # Unauthorized board slug (not a member) -> 403
        resp_forbidden = client.get(
            "/api/v1/stream?boards=secret&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}"},
        )
        assert resp_forbidden.status_code == 403

        # Narrow token board_scope rejects out-of-scope board -> 403
        resp_scope = client.get(
            "/api/v1/stream?boards=ops&once=true",
            headers={"Authorization": f"Bearer {scoped_tok}"},
        )
        assert resp_scope.status_code == 403

        # Missing board -> 404
        resp_missing = client.get(
            "/api/v1/stream?boards=does-not-exist&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}"},
        )
        assert resp_missing.status_code == 404

        # Invalid message type -> 400
        resp_bad_type = client.get(
            "/api/v1/stream?types=not_valid&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}"},
        )
        assert resp_bad_type.status_code == 400

        # Valid connect emits headers and stream.connected frame
        ok = client.get(
            "/api/v1/stream?boards=alpha&client=test-client/0.8&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}"},
        )
        assert ok.status_code == 200
        assert ok.headers["content-type"].startswith("text/event-stream")
        assert ok.headers["cache-control"] == "no-cache"
        assert ok.headers["x-accel-buffering"] == "no"

        events = _parse_sse_text(ok.text)
        assert len(events) == 1
        assert events[0].event == "stream.connected"
        assert events[0].event_id is None
        payload = json.loads(events[0].data)
        assert payload["principal"] == "bob"
        assert isinstance(payload["event_id"], int)
        assert "server_time" in payload


def test_stream_cursor_catchup_filters_silent_self_mentions_types_approvals_and_no_prose(env: Any) -> None:
    secret_prose_1 = "TOP_SECRET_MESSAGE_PROSE_NEVER_LEAK_111"
    secret_prose_2 = "CONFIDENTIAL_TASK_BODY_NEVER_LEAK_222"
    secret_approval_prose = "PRIVATE_APPROVAL_RATIONALE_NEVER_LEAK_333"

    # 1. Self-authored message by bob (must be excluded from bob's catch-up).
    messages_svc.post_message(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        msg_type="task",
        body_md="Bob talking to himself",
    )
    # 2. Silent closure by owner (to=[] marks silent=True; must be excluded).
    messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="status",
        body_md="Quiet closure",
        to=[],
    )
    # 3. Unmentioned question by owner.
    msg_question = messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="question",
        body_md=secret_prose_1,
    )
    # 4. Directed task to bob.
    msg_task = messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="task",
        body_md=secret_prose_2,
        to=["bob"],
    )

    # Insert a pending approval assigned to bob directly into SQLite to verify approval catch-up.
    board_row = env.services.db.read_conn().execute("SELECT id FROM boards WHERE slug = 'alpha'").fetchone()
    assert board_row is not None
    approval_id = new_ulid()
    with env.services.db.write_tx() as conn:
        conn.execute(
            """
            INSERT INTO approvals (
                id, board_id, number, title, summary_md, options_json, context_refs_json,
                requested_by, assigned_to, priority, status, thread_id, request_message_id, created_at
            )
            VALUES (?, ?, 1, 'Deploy release', ?, '["approve","reject"]', '[]', ?, ?, 'normal', 'pending', ?, ?, ?)
            """,
            (
                approval_id,
                board_row["id"],
                secret_approval_prose,
                env.owner_ctx.principal_id,
                env.bob_ctx.principal_id,
                msg_task["thread_id"],
                msg_task["id"],
                utc_now_iso(),
            ),
        )

    app = _build_stream_app(env.services)
    with TestClient(app) as client:
        # Full catch-up (boards=*)
        resp = client.get(
            "/api/v1/stream?boards=*&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}"},
        )
        assert resp.status_code == 200
        # Metadata-only invariant: message/approval prose NEVER appears in SSE bytes.
        assert secret_prose_1 not in resp.text
        assert secret_prose_2 not in resp.text
        assert secret_approval_prose not in resp.text
        assert "Deploy release" not in resp.text

        events = _parse_sse_text(resp.text)
        assert events[0].event == "stream.connected"
        assert events[0].event_id is None
        assert events[1].event_id is None
        expected_sync_id = env.services.event_bus.format_sse_id(json.loads(events[0].data)["event_id"])
        assert events[-1].event_id == expected_sync_id
        by_type = {ev.event: json.loads(ev.data) for ev in events}
        assert "stream.connected" in by_type
        assert "board.catchup" in by_type
        assert "approval.requested" in by_type

        catchup = by_type["board.catchup"]
        assert catchup["board"] == "alpha"
        assert catchup["principal"] == "bob"
        assert catchup["latest_seq"] == msg_task["seq"]
        assert catchup["mentioned"] is True
        assert catchup["urgent"] is False
        assert catchup["reason"] == "catchup"
        assert msg_question["seq"] in catchup["trigger_seqs"]
        assert msg_task["seq"] in catchup["trigger_seqs"]
        assert 1 not in catchup["trigger_seqs"]  # self-authored excluded
        assert 2 not in catchup["trigger_seqs"]  # silent excluded

        appr = by_type["approval.requested"]
        assert appr["approval_id"] == approval_id
        assert appr["approval_ref"] == "A-1"
        assert appr["board"] == "alpha"
        assert appr["requested_by"] == env.owner_ctx.handle
        assert "summary_md" not in appr
        assert "title" not in appr

        # mentions_only=true excludes the unmentioned question and keeps only the directed task.
        resp_m = client.get(
            "/api/v1/stream?boards=alpha&mentions_only=true&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}"},
        )
        catchup_m = [json.loads(ev.data) for ev in _parse_sse_text(resp_m.text) if ev.event == "board.catchup"]
        assert len(catchup_m) == 1
        assert catchup_m[0]["trigger_seqs"] == [msg_task["seq"]]

        # types=status excludes unmentioned question (keeps directed task because direct `to` wakes).
        resp_t = client.get(
            "/api/v1/stream?boards=alpha&types=status&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}"},
        )
        catchup_t = [json.loads(ev.data) for ev in _parse_sse_text(resp_t.text) if ev.event == "board.catchup"]
        assert len(catchup_t) == 1
        assert msg_question["seq"] not in catchup_t[0]["trigger_seqs"]
        assert msg_task["seq"] in catchup_t[0]["trigger_seqs"]

        # Acking cursor suppresses board.catchup completely.
        delivery_svc.ack_cursor(env.services, env.bob_ctx, board_slug="alpha", read_seq=msg_task["seq"])
        resp_acked = client.get(
            "/api/v1/stream?boards=alpha&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}"},
        )
        assert not [ev for ev in _parse_sse_text(resp_acked.text) if ev.event == "board.catchup"]


def test_stream_dnd_suppresses_non_urgent_and_allows_urgent_bypass(env: Any) -> None:
    delivery_svc.set_dnd(env.services, env.bob_ctx, enabled=True, duration_minutes=30, reason="focus")
    messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="task",
        body_md="Non-urgent task during DND",
        to=["bob"],
    )

    app = _build_stream_app(env.services)
    with TestClient(app) as client:
        resp_dnd = client.get(
            "/api/v1/stream?boards=alpha&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}"},
        )
        events_dnd = _parse_sse_text(resp_dnd.text)
        assert [ev.event for ev in events_dnd] == ["stream.connected"]

        # Urgent P0 message bypasses DND!
        urgent_msg = messages_svc.post_message(
            env.services,
            env.owner_ctx,
            board_slug="alpha",
            msg_type="task",
            priority="urgent",
            body_md="P0 outage",
            to=["bob"],
        )
        resp_urgent = client.get(
            "/api/v1/stream?boards=alpha&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}"},
        )
        catchups = [json.loads(ev.data) for ev in _parse_sse_text(resp_urgent.text) if ev.event == "board.catchup"]
        assert len(catchups) == 1
        assert catchups[0]["urgent"] is True
        assert catchups[0]["latest_seq"] == urgent_msg["seq"]

        # Clearing DND restores normal catch-up.
        delivery_svc.ack_cursor(env.services, env.bob_ctx, board_slug="alpha", read_seq=urgent_msg["seq"])
        normal_after = messages_svc.post_message(
            env.services,
            env.owner_ctx,
            board_slug="alpha",
            msg_type="task",
            body_md="Normal follow-up",
            to=["bob"],
        )
        delivery_svc.set_dnd(env.services, env.bob_ctx, enabled=False)
        resp_clear = client.get(
            "/api/v1/stream?boards=alpha&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}"},
        )
        catchups_clear = [
            json.loads(ev.data) for ev in _parse_sse_text(resp_clear.text) if ev.event == "board.catchup"
        ]
        assert len(catchups_clear) == 1
        assert catchups_clear[0]["latest_seq"] == normal_after["seq"]
        assert catchups_clear[0]["urgent"] is False


@pytest.mark.asyncio
async def test_stream_live_publish_keepalive_metadata_sanitization_and_disconnect(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(routes_stream, "KEEPALIVE_INTERVAL_S", 0.05)
    app = _build_stream_app(env.services)

    async with _live_asgi_server(app) as base_url:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            async with client.stream(
                "GET",
                "/api/v1/stream?boards=alpha&client=antigravity-sidecar/0.8",
                headers={"Authorization": f"Bearer {env.bob_token}"},
            ) as resp:
                assert resp.status_code == 200
                parser = SSEParser()
                line_iter = resp.aiter_lines()

                # 1. Receive initial stream.connected frame.
                connected_ev: SSEEvent | None = None
                while connected_ev is None:
                    line = await asyncio.wait_for(anext(line_iter), timeout=2.0)
                    connected_ev = parser.feed_line(line)
                assert connected_ev.event == "stream.connected"
                assert connected_ev.event_id is None

                # Verify presence registered immediately.
                assert env.services.event_bus.is_online(env.bob_ctx.principal_id, board="alpha") is True
                pres = env.services.event_bus.get_presence(env.bob_ctx.principal_id)
                assert pres["online"] is True
                assert pres["connections"] == 1
                assert pres["clients"] == ["antigravity-sidecar/0.8"]

                # 2. Publish a live event (including disallowed prose field to verify sanitization).
                woken = env.services.event_bus.publish(
                    env.bob_ctx.principal_id,
                    "board.activity",
                    {
                        "event": "board.activity",
                        "board": "alpha",
                        "principal": "bob",
                        "latest_seq": 7,
                        "unread_for_you": 2,
                        "types": ["task"],
                        "mentioned": True,
                        "urgent": False,
                        "body_md": "SUPER_SECRET_PROSE_MUST_NOT_PASS",
                    },
                    board="alpha",
                )
                assert woken == 1

                live_ev: SSEEvent | None = None
                raw_seen: list[str] = []
                while live_ev is None:
                    line = await asyncio.wait_for(anext(line_iter), timeout=2.0)
                    raw_seen.append(line)
                    live_ev = parser.feed_line(line)
                assert live_ev.event == "board.activity"
                live_payload = json.loads(live_ev.data)
                assert live_ev.event_id == env.services.event_bus.format_sse_id(live_payload["event_id"])
                assert live_payload["board"] == "alpha"
                assert live_payload["latest_seq"] == 7
                assert "body_md" not in live_payload
                assert "SUPER_SECRET_PROSE_MUST_NOT_PASS" not in "\n".join(raw_seen)

                # 3. Wait for keepalive comment frame.
                saw_keepalive = False
                for _ in range(10):
                    line = await asyncio.wait_for(anext(line_iter), timeout=1.0)
                    if line.startswith(": keepalive"):
                        saw_keepalive = True
                        break
                assert saw_keepalive is True

        # 4. Closing the response stream MUST cleanly unsubscribe from EventBus.
        for _ in range(50):
            if not env.services.event_bus.is_online(env.bob_ctx.principal_id):
                break
            await asyncio.sleep(0.02)
        assert env.services.event_bus.is_online(env.bob_ctx.principal_id) is False
        after_pres = env.services.event_bus.get_presence(env.bob_ctx.principal_id)
        assert after_pres["online"] is False
        assert after_pres["connections"] == 0
        assert after_pres["last_seen_at"] is not None


def test_stream_last_event_id_ring_replay_scope_isolation_and_rolled_catchup(env: Any) -> None:
    boards_svc.create_board(
        env.services,
        env.owner_ctx,
        slug="beta",
        name="Beta",
        purpose="Second member board",
    )
    set_membership(env.services, env.owner_ctx, board_slug="beta", principal_handle="bob", role="agent")
    boards_svc.create_board(
        env.services,
        env.owner_ctx,
        slug="secret",
        name="Secret",
        purpose="Private board",
    )
    scoped_tok = create_token(
        env.services,
        env.owner_ctx,
        principal_handle="bob",
        name="bob-alpha-only",
        board_scope=["alpha"],
        max_role="agent",
    )["token"]

    # Publish 4 ring events for bob (1 on alpha, 2 on alpha, 3 on beta, 4 on secret where bob is NOT a member).
    bus = env.services.event_bus
    bus.publish(
        env.bob_ctx.principal_id,
        "board.activity",
        {"board": "alpha", "latest_seq": 1, "unread_for_you": 1, "mentioned": True, "urgent": False},
        board="alpha",
    )
    bus.publish(
        env.bob_ctx.principal_id,
        "board.activity",
        {"board": "alpha", "latest_seq": 2, "unread_for_you": 2, "mentioned": True, "urgent": False},
        board="alpha",
    )
    bus.publish(
        env.bob_ctx.principal_id,
        "board.activity",
        {"board": "beta", "latest_seq": 9, "unread_for_you": 1, "mentioned": True, "urgent": False},
        board="beta",
    )
    bus.publish(
        env.bob_ctx.principal_id,
        "board.activity",
        {"board": "secret", "latest_seq": 10, "unread_for_you": 1, "mentioned": True, "urgent": False},
        board="secret",
    )

    app = _build_stream_app(env.services)
    with TestClient(app) as client:
        # Full-scope token reconnecting with boot-scoped Last-Event-ID receives 2 and 3 (not 1, and never non-member 4).
        resp = client.get(
            "/api/v1/stream?boards=*&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}", "Last-Event-ID": bus.format_sse_id(1)},
        )
        assert resp.status_code == 200
        events = _parse_sse_text(resp.text)
        activity = [ev for ev in events if ev.event == "board.activity"]
        assert [ev.event_id for ev in activity] == [bus.format_sse_id(2), bus.format_sse_id(3)]
        assert not [ev for ev in events if ev.event == "board.catchup"]

        # Narrow token scoped to ["alpha"] connecting with boards=* MUST NOT see beta event 3.
        resp_scoped = client.get(
            "/api/v1/stream?boards=*&once=true",
            headers={"Authorization": f"Bearer {scoped_tok}", "Last-Event-ID": bus.format_sse_id(1)},
        )
        scoped_activity = [ev for ev in _parse_sse_text(resp_scoped.text) if ev.event == "board.activity"]
        assert [ev.event_id for ev in scoped_activity] == [bus.format_sse_id(2)]

        # Persist a real message so we can verify DB cursor catch-up fallback cases.
        msg = messages_svc.post_message(
            env.services,
            env.owner_ctx,
            board_slug="alpha",
            msg_type="task",
            body_md="Task persisted while disconnected",
            to=["bob"],
        )

        # Prior-boot Last-Event-ID (different boot_id) MUST fall back to DB cursor catch-up instead of dropping events!
        resp_prior_boot = client.get(
            "/api/v1/stream?boards=alpha&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}", "Last-Event-ID": "oldboot1:15"},
        )
        catchups_prior = [
            json.loads(ev.data) for ev in _parse_sse_text(resp_prior_boot.text) if ev.event == "board.catchup"
        ]
        assert len(catchups_prior) == 1
        assert catchups_prior[0]["latest_seq"] == msg["seq"]

        # Bare integer Last-Event-ID without boot epoch also falls back to DB cursor catch-up!
        resp_bare = client.get(
            "/api/v1/stream?boards=alpha&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}", "Last-Event-ID": "15"},
        )
        catchups_bare = [json.loads(ev.data) for ev in _parse_sse_text(resp_bare.text) if ev.event == "board.catchup"]
        assert len(catchups_bare) == 1
        assert catchups_bare[0]["latest_seq"] == msg["seq"]

        # Rolled ring buffer on the current boot falls back to SQLite catch-up.
        new_bus = EventBus(max_ring_events=2)
        env.services.event_bus = new_bus
        for i in range(4):
            new_bus.publish(
                env.bob_ctx.principal_id,
                "board.activity",
                {"board": "alpha", "latest_seq": i + 10, "unread_for_you": 1},
                board="alpha",
            )
        # Oldest in ring is now 3; requesting current-boot Last-Event-ID for 1 triggers SQLite catch-up.
        resp_rolled = client.get(
            "/api/v1/stream?boards=alpha&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}", "Last-Event-ID": new_bus.format_sse_id(1)},
        )
        catchups = [json.loads(ev.data) for ev in _parse_sse_text(resp_rolled.text) if ev.event == "board.catchup"]
        assert len(catchups) == 1
        assert catchups[0]["latest_seq"] == msg["seq"]

        # Same-boot Last-Event-ID higher than server's current_event_id triggers catch-up cleanly.
        resp_future = client.get(
            "/api/v1/stream?boards=alpha&once=true",
            headers={"Authorization": f"Bearer {env.bob_token}", "Last-Event-ID": new_bus.format_sse_id(9999)},
        )
        catchups_future = [
            json.loads(ev.data) for ev in _parse_sse_text(resp_future.text) if ev.event == "board.catchup"
        ]
        assert len(catchups_future) == 1
        assert catchups_future[0]["latest_seq"] == msg["seq"]


@pytest.mark.asyncio
async def test_multi_client_sse_presence_tracking(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes_stream, "KEEPALIVE_INTERVAL_S", 0.05)
    app = _build_stream_app(env.services)
    bus = env.services.event_bus
    bob_id = env.bob_ctx.principal_id
    dev_id = env.dev_ctx.principal_id

    async def _read_connected(resp: httpx.Response) -> Any:
        parser = SSEParser()
        line_iter = resp.aiter_lines()
        while True:
            line = await anext(line_iter)
            ev = parser.feed_line(line)
            if ev is not None and ev.event == "stream.connected":
                return line_iter

    async with _live_asgi_server(app) as base_url:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            async with client.stream(
                "GET",
                "/api/v1/stream?boards=alpha&client=antigravity-sidecar/0.8",
                headers={"Authorization": f"Bearer {env.bob_token}"},
            ) as r_bob_1:
                _it1 = await asyncio.wait_for(_read_connected(r_bob_1), timeout=2.0)

                async with client.stream(
                    "GET",
                    "/api/v1/stream?boards=*&client=claude-channel/0.8",
                    headers={"Authorization": f"Bearer {env.bob_token}"},
                ) as r_bob_2:
                    _it2 = await asyncio.wait_for(_read_connected(r_bob_2), timeout=2.0)

                    async with client.stream(
                        "GET",
                        "/api/v1/stream?boards=alpha&client=admin-bot/0.8",
                        headers={"Authorization": f"Bearer {env.dev_token}"},
                    ) as r_dev:
                        _it3 = await asyncio.wait_for(_read_connected(r_dev), timeout=2.0)

                        assert bus.is_online(bob_id) is True
                        assert bus.is_online(bob_id, board="alpha") is True
                        assert bus.is_online(bob_id, board="ops") is True
                        assert bus.is_online(dev_id, board="alpha") is True
                        assert bus.is_online(dev_id, board="ops") is False

                        bob_pres = bus.get_presence(bob_id)
                        assert bob_pres["online"] is True
                        assert bob_pres["connections"] == 2
                        assert set(bob_pres["clients"]) == {"antigravity-sidecar/0.8", "claude-channel/0.8"}

                        all_pres = bus.all_presence()
                        assert bob_id in all_pres and dev_id in all_pres
                        assert all_pres[dev_id]["connections"] == 1
                        assert all_pres[dev_id]["clients"] == ["admin-bot/0.8"]

                # Second bob stream closed; first bob stream still active.
                for _ in range(50):
                    if bus.get_presence(bob_id)["connections"] == 1:
                        break
                    await asyncio.sleep(0.02)
                bob_pres_mid = bus.get_presence(bob_id)
                assert bob_pres_mid["online"] is True
                assert bob_pres_mid["connections"] == 1
                assert bob_pres_mid["clients"] == ["antigravity-sidecar/0.8"]

        for _ in range(50):
            if not bus.is_online(bob_id) and not bus.is_online(dev_id):
                break
            await asyncio.sleep(0.02)
        assert bus.is_online(bob_id) is False
        assert bus.is_online(dev_id) is False
        final_all = bus.all_presence()
        assert final_all[bob_id]["online"] is False
        assert final_all[bob_id]["last_seen_at"] is not None
        assert final_all[dev_id]["online"] is False
        assert final_all[dev_id]["last_seen_at"] is not None


@pytest.mark.asyncio
async def test_stream_live_token_revocation_terminates_active_stream(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Part 1: Calling revoke_token() terminates an active SSE stream immediately even with long keepalive.
    monkeypatch.setattr(routes_stream, "KEEPALIVE_INTERVAL_S", 25.0)
    tok1 = create_token(
        env.services,
        env.owner_ctx,
        principal_handle="bob",
        name="bob-sse-revoke-instant",
        board_scope=["*"],
        max_role="agent",
    )
    tok2 = create_token(
        env.services,
        env.owner_ctx,
        principal_handle="bob",
        name="bob-sse-expire-live",
        board_scope=["*"],
        max_role="agent",
    )
    app = _build_stream_app(env.services)

    async with _live_asgi_server(app) as base_url:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            async with client.stream(
                "GET",
                "/api/v1/stream?boards=alpha&client=revoke-test-1",
                headers={"Authorization": f"Bearer {tok1['token']}"},
            ) as resp:
                assert resp.status_code == 200
                parser = SSEParser()
                line_iter = resp.aiter_lines()
                ev: SSEEvent | None = None
                while ev is None:
                    ev = parser.feed_line(await asyncio.wait_for(anext(line_iter), timeout=2.0))
                assert ev.event == "stream.connected"
                assert env.services.event_bus.is_online(env.bob_ctx.principal_id) is True

                # Revoking the token immediately disconnects its active SSE stream via EventBus.disconnect_token.
                revoke_token(env.services, env.owner_ctx, token_id=tok1["id"])

                # Stream MUST terminate immediately with EOF.
                remaining_lines = [line async for line in line_iter]
                assert remaining_lines == []

        # Part 2: Even without disconnect_token (e.g. token expiry), live auth re-check blocks events & closes stream.
        monkeypatch.setattr(routes_stream, "KEEPALIVE_INTERVAL_S", 0.05)
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            async with client.stream(
                "GET",
                "/api/v1/stream?boards=alpha&client=expire-test-2",
                headers={"Authorization": f"Bearer {tok2['token']}"},
            ) as resp2:
                assert resp2.status_code == 200
                parser2 = SSEParser()
                line_iter2 = resp2.aiter_lines()
                ev2: SSEEvent | None = None
                while ev2 is None:
                    ev2 = parser2.feed_line(await asyncio.wait_for(anext(line_iter2), timeout=2.0))
                assert ev2.event == "stream.connected"

                with env.services.db.write_tx() as conn:
                    conn.execute("UPDATE tokens SET expires_at = '2020-01-01T00:00:00Z' WHERE id = ?", (tok2["id"],))
                env.services.event_bus.publish(
                    env.bob_ctx.principal_id,
                    "board.activity",
                    {"board": "alpha", "latest_seq": 99, "unread_for_you": 1, "mentioned": True},
                    board="alpha",
                )
                trailing = [line async for line in line_iter2]
                assert not any("board.activity" in line for line in trailing)


@pytest.mark.asyncio
async def test_stream_post_subscribe_race_and_unscoped_drop_scope(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Events published after subscribe() during DB catch-up MUST NOT be dropped; unscoped drops check scope."""
    monkeypatch.setattr(routes_stream, "KEEPALIVE_INTERVAL_S", 0.05)
    orig_collect = routes_stream._collect_catchup_frames
    injected = {"done": False}

    def _collect_with_concurrent_publish(*args: Any, **kwargs: Any) -> Any:
        result = orig_collect(*args, **kwargs)
        if not injected["done"]:
            injected["done"] = True
            # Simulate an approval.resolved + unscoped drop.created landing after subscribe() during catch-up!
            env.services.event_bus.publish(
                env.bob_ctx.principal_id,
                "approval.resolved",
                {
                    "board": "alpha",
                    "approval_id": "APR-RACE",
                    "approval_ref": "A-9",
                    "selected_option": "approve",
                    "resolved_by": "owner",
                    "mentioned": True,
                },
                board="alpha",
            )
            env.services.event_bus.publish(
                env.bob_ctx.principal_id,
                "drop.created",
                {
                    "drop_id": "drp_RACE1",
                    "sender": "owner",
                    "size_bytes": 64,
                },
                board="",
            )
        return result

    monkeypatch.setattr(routes_stream, "_collect_catchup_frames", _collect_with_concurrent_publish)
    app = _build_stream_app(env.services)

    async with _live_asgi_server(app) as base_url:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as client:
            async with client.stream(
                "GET",
                "/api/v1/stream?boards=*&client=race-test",
                headers={"Authorization": f"Bearer {env.bob_token}"},
            ) as resp:
                assert resp.status_code == 200
                parser = SSEParser()
                seen: list[SSEEvent] = []
                async for line in resp.aiter_lines():
                    ev = parser.feed_line(line)
                    if ev is not None:
                        seen.append(ev)
                        if len(seen) >= 3:
                            break
                assert [ev.event for ev in seen] == ["stream.connected", "approval.resolved", "drop.created"]
                assert seen[0].event_id is None
                assert seen[1].event_id is not None and ":" in seen[1].event_id
                assert seen[2].event_id is not None and ":" in seen[2].event_id


@pytest.mark.asyncio
async def test_event_bus_subscribe_on_closed_bus_and_graceful_shutdown(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Subscribing on an already-closed EventBus MUST immediately receive None (never hang).
    bus = EventBus()
    bus.shutdown()
    sub = bus.subscribe("principal-1", client_info="late-client")
    assert bus.is_online("principal-1") is False
    sentinel = await asyncio.wait_for(sub.queue.get(), timeout=1.0)
    assert sentinel is None

    # 2. _GracefulServer.handle_exit shuts down EventBus and terminates open SSE streams quickly.
    from sse_starlette.sse import AppStatus

    prev_should_exit = AppStatus.should_exit
    monkeypatch.setattr(routes_stream, "KEEPALIVE_INTERVAL_S", 25.0)
    app = _build_stream_app(env.services)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = sock.getsockname()[1]
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        lifespan="on",
        timeout_graceful_shutdown=5,
    )
    server = _GracefulServer(config, services=env.services)
    server.capture_signals = nullcontext  # type: ignore[method-assign]
    serve_task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            await asyncio.sleep(0.01)

        connected_evt = asyncio.Event()

        async def _hold_sse() -> list[str]:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5.0) as client:
                async with client.stream(
                    "GET",
                    "/api/v1/stream?boards=alpha&client=shutdown-test",
                    headers={"Authorization": f"Bearer {env.bob_token}"},
                ) as resp:
                    lines: list[str] = []
                    async for line in resp.aiter_lines():
                        lines.append(line)
                        if "stream.connected" in line:
                            connected_evt.set()
                    return lines

        sse_task = asyncio.create_task(_hold_sse())
        await asyncio.wait_for(connected_evt.wait(), timeout=2.0)

        # Trigger handle_exit -> EventBus shuts down -> SSE stream exits -> uvicorn finishes cleanly!
        server.handle_exit(signal.SIGTERM, None)
        await asyncio.wait_for(sse_task, timeout=2.0)
        await asyncio.wait_for(serve_task, timeout=2.0)
        assert env.services.event_bus._closed is True
    finally:
        AppStatus.should_exit = prev_should_exit
        sock.close()

    # 3. app.py lifespan teardown ALWAYS shuts down event_bus even when own_services=False.
    fresh_bus = EventBus()
    env.services.event_bus = fresh_bus
    app2 = _build_stream_app(env.services)
    with TestClient(app2):
        assert fresh_bus._closed is False
    assert fresh_bus._closed is True


@pytest.mark.asyncio
async def test_nudge_worker_expires_overdue_approval_without_error(env: Any) -> None:
    approval = approvals_svc.request_approval(
        env.services,
        env.dev_ctx,
        board_slug="alpha",
        title="Approve deployment",
        summary_md="Ready to roll out.",
        assigned_to="owner",
        expires_in_hours=1,
    )
    assert approval["status"] == "pending"

    worker = NudgeWorker(env.services)
    await worker.process_due_once(now=utc_now() + timedelta(hours=2))

    after = approvals_svc.get_approval(env.services, env.owner_ctx, board_slug="alpha", ref=approval["ref"])
    assert after["status"] == "expired"


def test_database_nested_savepoint_rollback_preserves_outer_hooks_and_unlocks_after_commit(
    env: Any, caplog: pytest.LogCaptureFixture
) -> None:
    db = env.services.db
    ran: list[str] = []

    # 1. Nested savepoint rollback (exception in inner block) preserves outer hooks and discards inner hooks.
    with db.write_tx():
        db.after_commit(lambda: ran.append("outer-1"))
        with pytest.raises(RuntimeError, match="inner boom"):
            with db.write_tx():
                db.after_commit(lambda: ran.append("inner-discarded"))
                raise RuntimeError("inner boom")
        db.after_commit(lambda: ran.append("outer-2"))

    assert ran == ["outer-1", "outer-2"]

    # 2. Inner savepoint failure in `else:` (RELEASE SAVEPOINT error) preserves outer hooks and rolls back inner.
    ran.clear()
    with db.write_tx() as outer_conn:
        db.after_commit(lambda: ran.append("outer-survives"))
        with pytest.raises(sqlite3.OperationalError):
            with db.write_tx() as inner_conn:
                db.after_commit(lambda: ran.append("inner-else-discarded"))
                # Prematurely release savepoint so the context manager's RELEASE SAVEPOINT raises OperationalError.
                inner_conn.execute("RELEASE SAVEPOINT sp_1;")
        assert outer_conn.in_transaction

    assert ran == ["outer-survives"]

    # 3. Calling after_commit outside write_tx MUST release _write_lock before invoking the callback.
    lock_free_in_callback = {"ok": False}

    def _check_lock_from_other_thread() -> None:
        acquired = db._write_lock.acquire(blocking=False)
        if acquired:
            lock_free_in_callback["ok"] = True
            db._write_lock.release()

    def _callback_outside_tx() -> None:
        t = threading.Thread(target=_check_lock_from_other_thread)
        t.start()
        t.join(timeout=2.0)

    db.after_commit(_callback_outside_tx)
    assert lock_free_in_callback["ok"] is True

    # 4. Failing post-commit hook is logged (not silently swallowed) and subsequent hooks still run.
    ran.clear()
    with caplog.at_level(logging.ERROR, logger="agent_board.store.db"):
        with db.write_tx():
            db.after_commit(lambda: (_ for _ in ()).throw(ValueError("hook failure")))
            db.after_commit(lambda: ran.append("after-failed-hook"))

    assert ran == ["after-failed-hook"]
    assert any("Post-commit hook failed" in rec.message for rec in caplog.records)
