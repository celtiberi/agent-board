"""Tests for non-secret agent-visible delivery/read status and board inbox CLI formatting."""

from __future__ import annotations

import json
from urllib.parse import quote

import httpx
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from agent_board.app import create_app
from agent_board.board_cli import client_app
from agent_board.services import boards as boards_svc
from agent_board.services import delivery as delivery_svc
from agent_board.services import messages as messages_svc
from agent_board.store import delivery as delivery_store
from tests.conftest import BoardTestEnv


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_message_delivery_and_enriched_members_non_secret_visibility(env: BoardTestEnv) -> None:
    app = create_app(env.services, enable_background_tasks=False)
    client = TestClient(app)

    # Give bob a webhook subscription with sensitive URL/auth/HMAC and an error containing URL
    bob_sub = delivery_svc.create_subscription(
        env.services,
        env.bob_ctx,
        url="https://hooks.secret-vendor.example/super-secret-path",
        boards=["*"],
        auth_header="Bearer top-secret-bearer-123",
        hmac_secret="top-secret-hmac-456",
        min_interval_s=0,
        debounce_s=0,
    )

    # Post message from @mac-dev-ai to @bob with cc @viewer
    posted = messages_svc.post_message(
        env.services,
        env.dev_ctx,
        board_slug="alpha",
        msg_type="task",
        thread_title="delivery-check",
        body_md="Please verify deployment.",
        to=["bob"],
        cc=["viewer"],
    )
    seq = posted["seq"]

    # Mark bob's outbox row sent with a timestamp and embed a secret URL in a disabled_reason on a second sub
    with env.services.db.write_tx() as conn:
        ob = conn.execute(
            "SELECT id FROM outbox WHERE subscription_id = ? ORDER BY created_at DESC LIMIT 1",
            (bob_sub["id"],),
        ).fetchone()
        assert ob is not None
        delivery_store.mark_outbox_sent(
            conn,
            outbox_id=str(ob["id"]),
            subscription_id=bob_sub["id"],
            now_iso="2026-12-23T23:08:13Z",
        )
        conn.execute(
            "UPDATE tokens SET last_used_at = ? WHERE principal_id = ?",
            ("2026-12-18T07:40:30Z", env.bob_ctx.principal_id),
        )
        conn.execute(
            "UPDATE subscriptions SET disabled_reason = ? WHERE id = ?",
            ("Failed calling https://hooks.secret-vendor.example/super-secret-path timeout", bob_sub["id"]),
        )

    # Any regular board member (@mac-dev-ai or readonly @viewer) can inspect delivery by seq, #seq, or ULID
    for ref in (str(seq), f"#{seq}", posted["id"]):
        resp = client.get(
            f"/api/v1/boards/alpha/messages/{quote(ref, safe='')}/delivery",
            headers=_auth(env.dev_token),
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["seq"] == seq
        assert data["message_id"] == posted["id"]
        by_handle = {r["handle"]: r for r in data["recipients"]}
        assert set(by_handle.keys()) == {"bob", "viewer"}

        bob_rec = by_handle["bob"]
        assert bob_rec["envelope"] == "to"
        assert bob_rec["read"] is False
        assert bob_rec["read_seq"] == 0
        assert bob_rec["last_seen_at"] == "2026-12-18T07:40:30Z"
        assert bob_rec["seen_since_post"] is False
        assert bob_rec["outbox"]["status"] == "sent"
        assert bob_rec["outbox"]["latest_seq"] == seq
        assert bob_rec["outbox"]["covers_message"] is True
        assert bob_rec["outbox"]["sent_at"] == "2026-12-23T23:08:13Z"

        viewer_rec = by_handle["viewer"]
        assert viewer_rec["envelope"] == "cc"
        assert viewer_rec["read"] is False

        # Strictly zero secret leakage
        raw = resp.text
        for secret in (
            "secret-vendor.example",
            "super-secret-path",
            "top-secret-bearer",
            "top-secret-hmac",
            bob_sub["id"],
        ):
            assert secret not in raw

    # Readonly member can also call delivery & enriched /members
    mem_resp = client.get("/api/v1/boards/alpha/members", headers=_auth(env.ro_token))
    assert mem_resp.status_code == 200
    mem_raw = mem_resp.text
    for secret in ("secret-vendor.example", "super-secret-path", "top-secret-bearer", "top-secret-hmac"):
        assert secret not in mem_raw
    mem_by_h = {m["handle"]: m for m in mem_resp.json()["members"]}
    assert mem_by_h["bob"]["last_seen_at"] == "2026-12-18T07:40:30Z"
    assert mem_by_h["bob"]["last_outbox"]["status"] == "sent"
    assert mem_by_h["bob"]["last_outbox"]["latest_seq"] == seq

    # After @bob acks seq, delivery reflects read=True and seen_since_post=True
    ack_resp = client.post("/api/v1/boards/alpha/ack", headers=_auth(env.bob_token), json={"read_seq": seq})
    assert ack_resp.status_code == 200
    after = client.get(f"/api/v1/boards/alpha/messages/{seq}/delivery", headers=_auth(env.dev_token)).json()
    bob_after = next(r for r in after["recipients"] if r["handle"] == "bob")
    assert bob_after["read"] is True
    assert bob_after["read_seq"] == seq
    assert bob_after["seen_since_post"] is True

    # Board isolation: non-member cannot query delivery on another board
    boards_svc.create_board(env.services, env.owner_ctx, slug="private-b", name="Private", purpose="Private board")
    priv_msg = messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="private-b",
        msg_type="note",
        body_md="Private post",
    )
    denied = client.get(
        f"/api/v1/boards/private-b/messages/{priv_msg['seq']}/delivery",
        headers=_auth(env.bob_token),
    )
    assert denied.status_code in (403, 404)


def test_board_cli_inbox_members_and_delivery_commands(env: BoardTestEnv, monkeypatch) -> None:
    app = create_app(env.services, enable_background_tasks=False)
    posted = messages_svc.post_message(
        env.services,
        env.dev_ctx,
        board_slug="alpha",
        msg_type="question",
        thread_title="cli-check",
        body_md="Can you read this in inbox CLI?",
        to=["bob"],
    )

    with TestClient(app) as test_client:

        def _dispatch(request: httpx.Request) -> httpx.Response:
            resp = test_client.request(
                request.method,
                str(request.url.raw_path.decode("ascii")),
                headers=dict(request.headers),
                content=request.content,
            )
            return httpx.Response(resp.status_code, headers=dict(resp.headers), content=resp.content)

        def _fake_client() -> httpx.Client:
            return httpx.Client(
                base_url="http://testserver/api/v1",
                headers=_auth(env.bob_token),
                transport=httpx.MockTransport(_dispatch),
            )

        monkeypatch.setattr("agent_board.board_cli._client", _fake_client)
        runner = CliRunner()

        # 1. `board inbox` must render cleanly without KeyError: 'board'
        res_inbox = runner.invoke(client_app, ["inbox", "--board", "alpha"])
        assert res_inbox.exit_code == 0, res_inbox.output
        assert "[alpha]" in res_inbox.output
        assert "Can you read this in inbox CLI?" in res_inbox.output

        # 2. `board members alpha` renders cursors & last_seen
        res_mem = runner.invoke(client_app, ["members", "alpha"])
        assert res_mem.exit_code == 0, res_mem.output
        assert "@bob" in res_mem.output
        assert "read=#" in res_mem.output

        # 3. `board delivery alpha <seq>` renders delivery status
        res_del = runner.invoke(client_app, ["delivery", "alpha", str(posted["seq"])])
        assert res_del.exit_code == 0, res_del.output
        assert "@bob" in res_del.output
        assert "unread(cursor=#0)" in res_del.output

        # 4. `--json` works cleanly too
        res_del_json = runner.invoke(client_app, ["delivery", "alpha", str(posted["seq"]), "--json"])
        assert res_del_json.exit_code == 0
        parsed = json.loads(res_del_json.output)
        assert parsed["seq"] == posted["seq"]
