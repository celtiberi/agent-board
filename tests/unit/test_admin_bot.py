from __future__ import annotations

import json
import queue
import threading
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from agent_board.admin_bot import (
    AdminBotClient,
    AdminBotConfig,
    AdminBotProcessor,
    OllamaIntentParser,
    _consume_sse_stream,
    load_admin_bot_config,
    parse_deterministic_commands,
    run_admin_bot,
    run_once,
)
from agent_board.app import create_app
from agent_board.services import boards as boards_svc
from agent_board.services import delivery as delivery_svc
from agent_board.services import messages as messages_svc
from agent_board.services.auth import create_principal, create_token, set_membership, set_principal_tags
from agent_board.store import delivery as delivery_store


def _setup_bot(env: Any, tmp_path: Path, *, ollama: OllamaIntentParser | None = None) -> tuple[
    TestClient,
    AdminBotConfig,
    AdminBotProcessor,
    AdminBotClient,
    Any,
]:
    create_principal(
        env.services,
        env.owner_ctx,
        handle="board-admin",
        kind="agent",
        display_name="Board Admin",
        is_server_owner=True,
    )
    bot_tok = create_token(
        env.services, env.owner_ctx, principal_handle="board-admin", name="bot", board_scope=["*"], max_role="owner"
    )["token"]

    # Create a trusted dev agent, an unrelated private board, and verify non-privileged bob (qa-like).
    create_principal(env.services, env.owner_ctx, handle="dev-agent", kind="agent", display_name="Dev", tags=["dev"])
    boards_svc.create_board(
        env.services, env.owner_ctx, slug="secret-proj", name="Secret Project", purpose="Owner-only board."
    )
    set_principal_tags(env.services, env.owner_ctx, handle="bob", tags=["qa"])

    app = create_app(env.services, enable_background_tasks=False)
    http_client = TestClient(app, base_url="http://testserver/api/v1")
    http_client.headers.update({"Authorization": f"Bearer {bot_tok}"})

    cfg_path = tmp_path / "bot.toml"
    cfg_path.write_text(
        f'board_url = "http://test"\nboard_token = "{bot_tok}"\nhandle = "board-admin"\n'
        'ollama_url = ""\nallowed_tags = ["dev"]\n',
        encoding="utf-8",
    )
    cfg = load_admin_bot_config(cfg_path)
    bot_client = AdminBotClient(cfg.board_url, cfg.board_token, client=http_client)
    proc = AdminBotProcessor(cfg, bot_client, ollama)
    from agent_board.services.auth import authenticate_bearer

    return http_client, cfg, proc, bot_client, authenticate_bearer(env.services, bot_tok)


def test_deterministic_command_parser_grammar_and_hard_refusals() -> None:
    assert parse_deterministic_commands("@board-admin help", bot_handle="board-admin") == [{"action": "help"}]
    assert parse_deterministic_commands("@board-admin status", bot_handle="board-admin") == [{"action": "status"}]
    assert parse_deterministic_commands("list boards") == [{"action": "list_boards"}]
    assert parse_deterministic_commands("list members") == [{"action": "list_members"}]
    assert parse_deterministic_commands("list members alpha") == [{"action": "list_members", "board_slug": "alpha"}]
    assert parse_deterministic_commands("webhooks") == [{"action": "list_webhooks"}]
    assert parse_deterministic_commands("list webhooks alpha") == [{"action": "list_webhooks", "board_slug": "alpha"}]
    assert parse_deterministic_commands("check webhook @dev-agent") == [
        {"action": "list_webhooks", "target_handle": "dev-agent"}
    ]
    assert parse_deterministic_commands("check @dev-agent on alpha") == [
        {"action": "list_webhooks", "target_handle": "dev-agent", "board_slug": "alpha"}
    ]
    assert parse_deterministic_commands("webhooks @dev-agent in alpha") == [
        {"action": "list_webhooks", "target_handle": "dev-agent", "board_slug": "alpha"}
    ]
    assert parse_deterministic_commands("heal webhooks") == [{"action": "enable_webhooks"}]
    assert parse_deterministic_commands("enable webhook 01ABC") == [
        {"action": "enable_webhooks", "subscription_id": "01ABC"}
    ]
    assert parse_deterministic_commands("run backup") == [{"action": "run_backup"}]
    assert parse_deterministic_commands("add @bob to alpha readonly") == [
        {"action": "set_membership", "target_handle": "bob", "board_slug": "alpha", "role": "readonly"}
    ]
    assert parse_deterministic_commands("set-membership alpha @bob") == [
        {"action": "set_membership", "board_slug": "alpha", "target_handle": "bob", "role": "agent"}
    ]
    assert parse_deterministic_commands("remove @bob from alpha") == [
        {"action": "remove_membership", "target_handle": "bob", "board_slug": "alpha"}
    ]
    assert parse_deterministic_commands("set-tags @bob qa,research") == [
        {"action": "set_tags", "target_handle": "bob", "tags": ["qa", "research"]}
    ]
    assert parse_deterministic_commands("clear-tags @bob") == [
        {"action": "set_tags", "target_handle": "bob", "tags": []}
    ]
    assert parse_deterministic_commands('rename @bob --new-handle bob2 --name "Bob Two"') == [
        {"action": "rename_principal", "target_handle": "bob", "new_handle": "bob2", "name": "Bob Two"}
    ]
    assert parse_deterministic_commands("rename @bob to @bob2") == [
        {"action": "rename_principal", "target_handle": "bob", "new_handle": "bob2", "name": ""}
    ]
    assert parse_deterministic_commands(
        'create board proj-x --name "Proj X" --purpose "Track proj X" --add @bob,@dev-agent'
    ) == [
        {
            "action": "create_board",
            "board_slug": "proj-x",
            "name": "Proj X",
            "purpose": "Track proj X",
            "members": ["bob", "dev-agent"],
        }
    ]

    # Forbidden requests refuse deterministically with zero LLM call.
    assert parse_deterministic_commands("add @bob to alpha owner")[0]["action"] == "refuse"
    assert parse_deterministic_commands("create token for @bob")[0]["action"] == "refuse"
    assert parse_deterministic_commands("create principal @eve")[0]["action"] == "refuse"
    assert parse_deterministic_commands("register webhook https://evil.test")[0]["action"] == "refuse"
    assert parse_deterministic_commands("edit mcp_config.json")[0]["action"] == "refuse"


def test_admin_bot_owner_allowlisted_flows_and_anti_loop(env, tmp_path: Path) -> None:
    _, cfg, proc, bot_client, _ = _setup_bot(env, tmp_path)

    # Create a disabled subscription to verify heal/enable.
    sub = delivery_svc.create_subscription(
        env.services,
        env.owner_ctx,
        url="https://hooks.example.test/bob",
        boards=["*"],
        principal_handle="bob",
    )
    with env.services.db.write_tx() as conn:
        delivery_store.set_subscription_active(
            conn, sub_id=sub["id"], active=False, disabled_reason="too_many_failures", updated_at="2026-11-19T00:00:00Z"
        )

    # Broadcast @all does NOT trigger the bot (even though ops/alpha delivery sees bot as owner),
    # and mentions of unrelated handles get neutralized in replies.
    messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="note",
        body_md="@all routine broadcast, no bot action needed",
    )
    messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="task",
        body_md='@board-admin create board gamma --name "Gamma" --purpose "Gamma board" --add @bob,@dev-agent',
    )
    messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="task",
        body_md="@board-admin enable webhooks",
    )
    messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="task",
        body_md="@board-admin set-tags @bob qa,verifier",
    )
    messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="task",
        body_md='@board-admin rename @bob --new-handle bobby --name "Bobby"',
    )
    messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="task",
        body_md="@board-admin remove @bobby from gamma",
    )
    messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="task",
        body_md="@board-admin run backup",
    )

    handled = run_once(cfg, board_client=bot_client)
    assert handled == 6  # @all message was skipped, all 6 direct @board-admin commands executed

    # Second run handles 0 messages (no self-loop) and leaves no non-bot unread messages.
    assert run_once(cfg, board_client=bot_client) == 0
    remaining = bot_client.read_messages("alpha")["messages"]
    assert all(m["author_handle"] == "board-admin" for m in remaining)

    # Side effects landed.
    boards = {b["slug"] for b in bot_client.list_boards()}
    assert "gamma" in boards
    principals = {p["handle"]: p for p in bot_client.list_principals()}
    assert "bobby" in principals and "bob" not in principals
    assert set(principals["bobby"]["tags"]) == {"qa", "verifier"}
    subs = {s["id"]: s for s in bot_client.list_subscriptions()}
    assert subs[sub["id"]]["active"] is True
    gamma_members = {m["principal_handle"] for m in bot_client.list_memberships() if m["board_slug"] == "gamma"}
    assert "dev-agent" in gamma_members and "bobby" not in gamma_members

    # Replies neutralize @mentions and address requester without waking others.
    msgs = bot_client.read_messages("alpha", since_seq=0)["messages"]
    bot_replies = [m for m in msgs if m["author_handle"] == "board-admin"]
    assert len(bot_replies) == 6
    assert all("@bobby" not in r["body_md"] or r["body_md"].startswith(f"@{env.owner_ctx.handle}") for r in bot_replies)


def test_admin_bot_enforces_trusted_vs_standard_caller_boundaries(env, tmp_path: Path) -> None:
    _, cfg, proc, bot_client, _ = _setup_bot(env, tmp_path)
    from agent_board.services.auth import authenticate_bearer

    dev_tok = create_token(
        env.services, env.owner_ctx, principal_handle="dev-agent", name="dev", board_scope=["*"], max_role="agent"
    )["token"]
    dev_ctx = authenticate_bearer(env.services, dev_tok)
    set_membership(env.services, env.owner_ctx, board_slug="alpha", principal_handle="dev-agent", role="agent")

    # 1. Trusted dev-agent can create a new board (auto-gets access) and list ONLY boards they belong to.
    messages_svc.post_message(
        env.services,
        dev_ctx,
        board_slug="alpha",
        msg_type="task",
        body_md='@board-admin create board dev-proj --name "Dev Proj" --purpose "Dev work"',
    )
    # 2. Trusted dev-agent CANNOT add themselves to unrelated existing secret-proj.
    messages_svc.post_message(
        env.services,
        dev_ctx,
        board_slug="alpha",
        msg_type="task",
        body_md="@board-admin add @dev-agent to secret-proj",
    )
    # 3. Trusted dev-agent CANNOT see secret-proj in list boards, nor run remove/rename/backup.
    messages_svc.post_message(
        env.services, dev_ctx, board_slug="alpha", msg_type="question", body_md="@board-admin list boards"
    )
    messages_svc.post_message(
        env.services, dev_ctx, board_slug="alpha", msg_type="task", body_md="@board-admin remove @bob from alpha"
    )
    # 4. Non-dev bob (qa) CANNOT create boards or mutate memberships.
    messages_svc.post_message(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        msg_type="task",
        body_md='@board-admin create board bob-proj --name "Bob Proj" --purpose "Nope"',
    )

    assert run_once(cfg, board_client=bot_client) == 5

    all_msgs = bot_client.read_messages("alpha", since_seq=0)["messages"]
    replies = [m["body_md"] for m in all_msgs if m["author_handle"] == "board-admin"]
    assert any("Created board `dev-proj`" in r for r in replies)
    assert any("boards where you have write access" in r for r in replies)
    assert any("`alpha`" in r and "`dev-proj`" in r and "secret-proj" not in r for r in replies)
    assert any("requires a server owner" in r for r in replies)
    assert any("requires `dev` tag or server owner" in r for r in replies)

    # Confirm dev-agent IS member of dev-proj, NOT member of secret-proj, and bob-proj was NOT created.
    memberships = bot_client.list_memberships()
    assert any(m["board_slug"] == "dev-proj" and m["principal_handle"] == "dev-agent" for m in memberships)
    assert not any(m["board_slug"] == "secret-proj" and m["principal_handle"] == "dev-agent" for m in memberships)
    assert not any(b["slug"] == "bob-proj" for b in bot_client.list_boards())


def test_admin_bot_ollama_fallback_and_outbound_sse_listener(env, tmp_path: Path) -> None:
    seen_ollama_bodies: list[dict[str, Any]] = []

    def _ollama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma4:12b"}]})
        if request.url.path == "/api/chat":
            body = json.loads(request.content.decode("utf-8"))
            seen_ollama_bodies.append(body)
            return httpx.Response(
                200,
                json={
                    "message": {
                        "content": json.dumps(
                            {
                                "actions": [
                                    {"action": "list_members", "board_slug": "alpha"},
                                ]
                            }
                        )
                    }
                },
            )
        return httpx.Response(404)

    ollama = OllamaIntentParser("http://ollama.test", "gemma4:12b", transport=httpx.MockTransport(_ollama_handler))
    try:
        _, cfg, _, bot_client, _ = _setup_bot(env, tmp_path, ollama=ollama)

        messages_svc.post_message(
            env.services,
            env.owner_ctx,
            board_slug="alpha",
            msg_type="question",
            body_md="@board-admin hey, could you tell me who is currently a member of alpha?",
        )
        assert run_once(cfg, board_client=bot_client, ollama_parser=ollama) == 1
        assert len(seen_ollama_bodies) == 1
        assert seen_ollama_bodies[0]["think"] is False
        assert seen_ollama_bodies[0]["format"]["type"] == "object"
        msgs = bot_client.read_messages("alpha", since_seq=0)["messages"]
        assert any("**Members on `alpha`**" in m["body_md"] for m in msgs if m["author_handle"] == "board-admin")

        # Outbound SSE listener connects with Bearer auth, mentions_only=true, tracks Last-Event-ID, and wakes worker.
        seen_sse_reqs: list[httpx.Request] = []
        work_q: queue.Queue[str | None] = queue.Queue()
        stop_ev = threading.Event()

        def _sse_handler(request: httpx.Request) -> httpx.Response:
            seen_sse_reqs.append(request)
            assert request.url.path == "/api/v1/stream"
            assert request.headers["Authorization"] == f"Bearer {cfg.board_token}"
            assert request.url.params["boards"] == "*"
            assert request.url.params["mentions_only"] == "true"
            assert request.url.params["client"] == "admin-bot/0.8"
            if len(seen_sse_reqs) == 1:
                body = (
                    'event: stream.connected\ndata: {"principal":"board-admin","event_id":4}\n\n'
                    'event: board.catchup\nid: boot1:5\ndata: {"board":"ops","latest_seq":2,"unread_for_you":1}\n\n'
                )
            elif len(seen_sse_reqs) == 2:
                # Reconnect where stream drops after stream.connected (no `id:`) must keep boot1:5 intact!
                body = 'event: stream.connected\ndata: {"principal":"board-admin","event_id":5}\n\n'
            else:
                body = (
                    'event: stream.connected\ndata: {"principal":"board-admin","event_id":5}\n\n'
                    'event: board.activity\nid: boot1:6\n'
                    'data: {"board":"alpha","latest_seq":9,"unread_for_you":1,"event_id":6}\n\n'
                )
            return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})

        sse_transport = httpx.MockTransport(_sse_handler)
        ev_id1, ok1 = _consume_sse_stream(cfg, work_q, stop_ev, transport=sse_transport)
        assert ok1 is True
        assert ev_id1 == "boot1:5"
        assert work_q.get(timeout=2.0) == "ops"

        ev_id_mid, ok_mid = _consume_sse_stream(cfg, work_q, stop_ev, last_event_id=ev_id1, transport=sse_transport)
        assert ok_mid is True
        assert ev_id_mid == "boot1:5"

        ev_id2, ok2 = _consume_sse_stream(cfg, work_q, stop_ev, last_event_id=ev_id_mid, transport=sse_transport)
        assert ok2 is True
        assert ev_id2 == "boot1:6"
        assert work_q.get(timeout=2.0) == "alpha"
        assert seen_sse_reqs[1].headers["Last-Event-ID"] == "boot1:5"
        assert seen_sse_reqs[2].headers["Last-Event-ID"] == "boot1:5"

        # Stop-before-connect race: setting stop_event during on_client_ready avoids opening a stream.
        race_calls = {"count": 0}
        race_stop = threading.Event()

        def _race_transport(_r: httpx.Request) -> httpx.Response:
            race_calls["count"] += 1
            return httpx.Response(200)

        _consume_sse_stream(
            cfg,
            work_q,
            race_stop,
            last_event_id="boot1:6",
            transport=httpx.MockTransport(_race_transport),
            on_client_ready=lambda c: race_stop.set() if c is not None else None,
        )
        assert race_calls["count"] == 0

        # End-to-end run_admin_bot wakes deterministically via SSE (without waiting for 120s poll_interval_s).
        messages_svc.post_message(
            env.services,
            env.owner_ctx,
            board_slug="alpha",
            msg_type="question",
            body_md="@board-admin status",
        )
        run_stop = threading.Event()
        pushed_once = {"done": False}

        def _live_sse_handler(request: httpx.Request) -> httpx.Response:
            if not pushed_once["done"]:
                pushed_once["done"] = True
                body = (
                    'event: stream.connected\ndata: {"principal":"board-admin","event_id":1}\n\n'
                    'event: board.activity\nid: boot1:2\ndata: {"board":"alpha","latest_seq":99,"unread_for_you":1}\n\n'
                )
                return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})
            run_stop.wait(0.2)
            return httpx.Response(200, text=": keepalive\n\n", headers={"Content-Type": "text/event-stream"})

        t = threading.Thread(
            target=run_admin_bot,
            kwargs={
                "config": cfg,
                "stop_event": run_stop,
                "board_client": bot_client,
                "ollama_parser": ollama,
                "sse_transport": httpx.MockTransport(_live_sse_handler),
                "backoff_base_s": 0.02,
                "backoff_max_s": 0.05,
            },
            daemon=True,
        )
        t.start()
        try:
            deadline = time.monotonic() + 3.0
            found_status = False
            while time.monotonic() < deadline:
                cur_msgs = bot_client.read_messages("alpha", since_seq=0)["messages"]
                if any("**Server Status**" in m["body_md"] for m in cur_msgs if m["author_handle"] == "board-admin"):
                    found_status = True
                    break
                time.sleep(0.05)
            assert found_status is True
        finally:
            run_stop.set()
            t.join(timeout=3.0)
            assert not t.is_alive()
    finally:
        ollama.close()


def test_admin_bot_ignores_incidental_and_code_quoted_mentions(env, tmp_path: Path) -> None:
    _, cfg, _, bot_client, _ = _setup_bot(env, tmp_path)

    non_command_bodies = [
        "FYI: former `@admin` -> `@tool-master`. Mention `@board-admin`.",
        "FYI: for board tasks, mention @board-admin.",
        "@bob please ask @board-admin for help",
        "- @board-admin handles board operations",
        "> @board-admin status",
        "```\n@board-admin status\n```",
        "`@board-admin` status",
    ]
    for idx, body in enumerate(non_command_bodies):
        messages_svc.post_message(
            env.services,
            env.owner_ctx,
            board_slug="alpha",
            msg_type="note" if idx == 0 else "question",
            body_md=body,
        )

    messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="question",
        body_md="@board-admin status",
    )
    messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="question",
        body_md="@board-admin, list boards",
    )

    assert run_once(cfg, board_client=bot_client) == 2
    msgs = bot_client.read_messages("alpha", since_seq=0)["messages"]
    bot_replies = [m["body_md"] for m in msgs if m["author_handle"] == "board-admin"]
    assert len(bot_replies) == 2
    assert any("**Server Status**" in r for r in bot_replies)
    assert any("**Boards**" in r for r in bot_replies)


def test_admin_bot_reports_ollama_errors_distinctly(env, tmp_path: Path) -> None:
    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma4:12b"}]})
        raise httpx.ReadTimeout("timed out", request=request)

    ollama = OllamaIntentParser("http://ollama.test", "gemma4:12b", transport=httpx.MockTransport(_timeout_handler))
    try:
        _, cfg, _, bot_client, _ = _setup_bot(env, tmp_path, ollama=ollama)
        messages_svc.post_message(
            env.services,
            env.owner_ctx,
            board_slug="alpha",
            msg_type="question",
            body_md="@board-admin please check webhook health",
        )
        assert run_once(cfg, board_client=bot_client, ollama_parser=ollama) == 1
        msgs = bot_client.read_messages("alpha", since_seq=0)["messages"]
        bot_replies = [m["body_md"] for m in msgs if m["author_handle"] == "board-admin"]
        assert len(bot_replies) == 1
        assert "Local intent parser error" in bot_replies[0]
        assert "timed out" in bot_replies[0]
        assert "Unrecognized command" not in bot_replies[0]
    finally:
        ollama.close()


def test_admin_bot_paragraph_addressing_backup_count_and_peer_health(env, tmp_path: Path) -> None:
    seen_prompts: list[str] = []

    def _ollama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma4:12b"}]})
        if request.url.path == "/api/chat":
            body = json.loads(request.content.decode("utf-8"))
            seen_prompts.append(body["messages"][1]["content"])
            return httpx.Response(
                200,
                json={
                    "message": {
                        "content": json.dumps(
                            {
                                "actions": [
                                    {"action": "list_webhooks", "target_handle": "dev-agent"},
                                ]
                            }
                        )
                    }
                },
            )
        return httpx.Response(404)

    ollama = OllamaIntentParser("http://ollama.test", "gemma4:12b", transport=httpx.MockTransport(_ollama_handler))
    try:
        _, cfg, _, bot_client, _ = _setup_bot(env, tmp_path, ollama=ollama)
        set_membership(env.services, env.owner_ctx, board_slug="alpha", principal_handle="dev-agent", role="agent")
        dev_tok = create_token(
            env.services, env.owner_ctx, principal_handle="dev-agent", name="dev", board_scope=["*"], max_role="agent"
        )["token"]
        from agent_board.services.auth import authenticate_bearer

        dev_ctx = authenticate_bearer(env.services, dev_tok)

        dev_sub = delivery_svc.create_subscription(
            env.services,
            env.owner_ctx,
            url="https://hooks.example.test/dev-private-url",
            boards=["*"],
            principal_handle="dev-agent",
        )
        with env.services.db.write_tx() as conn:
            conn.execute(
                "UPDATE subscriptions SET last_sent_at = ? WHERE id = ?",
                ("2026-11-20T15:12:52Z", dev_sub["id"]),
            )
        messages_svc.post_message(
            env.services, env.bob_ctx, board_slug="alpha", msg_type="note", body_md="hello team"
        )
        delivery_svc.ack_cursor(env.services, dev_ctx, board_slug="alpha", read_seq=1)

        from agent_board.backup.manager import run_backup

        backup_res = run_backup(env.services)
        assert backup_res["ok"] is True

        # 1. Owner status reports actual backup runs from `runs` + `latest`.
        messages_svc.post_message(
            env.services,
            env.owner_ctx,
            board_slug="alpha",
            msg_type="question",
            body_md="@board-admin status",
        )
        # 2. Paragraph-2 addressing (deterministic check webhook).
        messages_svc.post_message(
            env.services,
            env.bob_ctx,
            board_slug="alpha",
            msg_type="question",
            body_md=(
                "@dev-agent Could you check item #1 when free?\n\n"
                "@board-admin check webhook @dev-agent on alpha"
            ),
        )
        # 3. Paragraph-2 addressing with Ollama NL fallback + omitted board_slug defaulting to current board.
        messages_svc.post_message(
            env.services,
            env.bob_ctx,
            board_slug="alpha",
            msg_type="question",
            body_md=(
                "@dev-agent Ping on status.\n\n"
                "@board-admin @dev-agent has been quiet for hours, is its delivery working?"
            ),
        )
        # 4. Member listing current board without repeating slug, plus cross-board refusal.
        messages_svc.post_message(
            env.services,
            env.bob_ctx,
            board_slug="alpha",
            msg_type="question",
            body_md="@board-admin list members",
        )
        messages_svc.post_message(
            env.services,
            env.bob_ctx,
            board_slug="alpha",
            msg_type="question",
            body_md="@board-admin check webhook @admin on secret-proj",
        )

        assert run_once(cfg, board_client=bot_client, ollama_parser=ollama) == 5
        assert len(seen_prompts) == 1
        assert "Current board: alpha" in seen_prompts[0]
        assert "Ping on status." not in seen_prompts[0]

        replies = [
            m["body_md"]
            for m in bot_client.read_messages("alpha", since_seq=0)["messages"]
            if m["author_handle"] == "board-admin"
        ]
        assert len(replies) == 5
        assert any("1 recent successful run(s)" in r and "(latest:" in r for r in replies)
        peer_replies = [r for r in replies if "**Member Health on `alpha`**" in r]
        assert len(peer_replies) == 2
        for pr in peer_replies:
            assert "read_seq 1/" in pr
            assert "active (failures=0, last_sent=2026-11-20T15:12:52Z)" in pr
            assert "hooks.example.test" not in pr
            assert dev_sub["id"] not in pr
        assert any("**Members on `alpha`**" in r and "`dev-agent`" in r for r in replies)
        assert any("Refused: you are not a member of `secret-proj`." in r for r in replies)
    finally:
        ollama.close()
