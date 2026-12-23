"""End-to-end integration tests for Agent Board v0.8.0 across live HTTP, SSE, MCP, Web UI, and Drops."""

from __future__ import annotations

import asyncio
import json
import socket

import httpx
import httpx2
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from agent_board.app import create_app
from agent_board.crypto_drops import decrypt_drop, encrypt_drop, generate_x25519_keypair
from agent_board.services.auth import set_human_password
from tests.conftest import BoardTestEnv


async def test_v08_full_stack_inbox_sse_approvals_mcp_and_drops(env: BoardTestEnv) -> None:
    """Verify every v0.8.0 route, live TCP SSE stream, MCP tool, Web UI page, and sealed drop via uvicorn."""
    set_human_password(env.services, handle="owner", password="owner-v08-password-123")
    app = create_app(env.services, enable_background_tasks=False)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = sock.getsockname()[1]

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve(sockets=[sock]))

    base_url = f"http://127.0.0.1:{port}"
    try:
        # Wait deterministically until uvicorn is accepting connections
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as probe:
            for _ in range(50):
                try:
                    r = await probe.get("/healthz")
                    if r.status_code == 200:
                        break
                except httpx.HTTPError:
                    await asyncio.sleep(0.05)

        async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
            # 1. API v1 index advertises all new endpoints
            idx = (await client.get("/api/v1")).json()
            for key in ("inbox", "stream", "approvals", "drops", "public_key", "me_profile", "thread_state"):
                assert key in idx["endpoints"]

            # 2. Live TCP SSE connection for @bob receives real post-commit board.activity + approval.resolved
            bob_headers = {"Authorization": f"Bearer {env.bob_token}"}
            dev_headers = {"Authorization": f"Bearer {env.dev_token}"}
            owner_headers = {"Authorization": f"Bearer {env.owner_token}"}

            received_events: list[tuple[str, dict]] = []
            connected_evt = asyncio.Event()

            async def _bob_sse_reader() -> None:
                async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as sse_client:
                    async with sse_client.stream(
                        "GET",
                        "/api/v1/stream",
                        params={"boards": "*", "client": "e2e-test"},
                        headers=bob_headers,
                    ) as resp:
                        assert resp.status_code == 200
                        cur_event = ""
                        async for line in resp.aiter_lines():
                            if line.startswith("event:"):
                                cur_event = line.split(":", 1)[1].strip()
                            elif line.startswith("data:"):
                                payload = json.loads(line.split(":", 1)[1].strip())
                                received_events.append((cur_event, payload))
                                if cur_event == "stream.connected":
                                    connected_evt.set()
                                if cur_event == "approval.resolved":
                                    return

            reader_task = asyncio.create_task(_bob_sse_reader())
            await asyncio.wait_for(connected_evt.wait(), timeout=5.0)

            # Verify /monitor sees @bob as live SSE online
            mon = (await client.get("/api/v1/admin/monitor", headers=owner_headers)).json()
            bob_row = next(r for r in mon["agent_matrix"] if r["handle"] == "bob" and r["board_slug"] == "alpha")
            assert bob_row["sse"]["online"] is True
            assert bob_row["webhook"]["mode"] == "sse_online"
            assert mon["summary"]["sse_online_agents"] >= 1

            # 3. @mac-dev-ai posts a directed message to @bob -> inline delivery receipt shows SSE wake
            post_resp = await client.post(
                "/api/v1/boards/alpha/messages",
                headers=dev_headers,
                json={
                    "thread_title": "release-v08",
                    "type": "task",
                    "body_md": "SUPER_SECRET_PROSE_NOT_IN_SSE please review v0.8 release.",
                    "to": ["bob"],
                },
            )
            assert post_resp.status_code == 201
            posted = post_resp.json()
            assert posted["delivery"]["woke"] == [{"handle": "bob", "via": "sse"}]

            # 4. @bob checks cross-board inbox, claims thread, and requests approval via live MCP
            async with httpx2.AsyncClient(base_url=base_url, headers=bob_headers) as mcp_hc:
                async with streamable_http_client(f"{base_url}/mcp", http_client=mcp_hc) as (r, w):
                    async with ClientSession(r, w) as session:
                        await session.initialize()
                        inbox_res = json.loads((await session.call_tool("get_inbox", {})).content[0].text)
                        assert inbox_res["counts"]["direct"] >= 1
                        assert any(m["seq"] == posted["seq"] for m in inbox_res["direct"])

                        claim_res = json.loads(
                            (
                                await session.call_tool(
                                    "update_thread_state",
                                    {"board": "alpha", "thread_id": posted["thread_id"], "state": "claimed"},
                                )
                            ).content[0].text
                        )
                        assert claim_res["state"] == "claimed"
                        assert claim_res["owner_handle"] == "bob"

                        app_res = json.loads(
                            (
                                await session.call_tool(
                                    "request_approval",
                                    {
                                        "board": "alpha",
                                        "title": "Ship v0.8.0",
                                        "summary_md": "All checks green; ready to promote.",
                                        "assigned_to": "owner",
                                        "priority": "urgent",
                                    },
                                )
                            ).content[0].text
                        )
                        assert app_res["ref"] == "A-1"

            # 5. Owner visits /approvals Web UI, sees badge + A-1, resolves -> wakes @bob via live SSE
            login = await client.post(
                "/login",
                data={"handle": "owner", "password": "owner-v08-password-123"},
                follow_redirects=False,
            )
            assert login.status_code == 303
            approvals_page = await client.get("/approvals")
            assert approvals_page.status_code == 200
            assert "Approvals (1)" in approvals_page.text
            assert "Ship v0.8.0" in approvals_page.text

            resolve_resp = await client.post(
                "/api/v1/boards/alpha/approvals/A-1/resolve",
                headers=owner_headers,
                json={"option": "approve", "comment_md": "Ship it."},
            )
            assert resolve_resp.status_code == 200

            await asyncio.wait_for(reader_task, timeout=5.0)
            ev_types = [t for t, _ in received_events]
            assert "board.activity" in ev_types
            assert "approval.resolved" in ev_types
            # Zero-prose invariant across ALL SSE frames
            serialized = json.dumps(received_events)
            assert "SUPER_SECRET_PROSE_NOT_IN_SSE" not in serialized
            assert "Ship it." not in serialized

            # 6. End-to-end Sealed Secret Drop from @mac-dev-ai to @bob (burn-on-read + zero-trust owner deny)
            bob_priv, bob_pub = generate_x25519_keypair()
            reg = await client.post(
                "/api/v1/me/public-key",
                headers=bob_headers,
                json={"public_key_x25519": bob_pub},
            )
            assert reg.status_code == 200

            pub_lookup = (await client.get("/api/v1/principals/bob/public-key", headers=dev_headers)).json()
            enc = encrypt_drop(
                b"top-secret-deploy-key-2026",
                recipient_pubkey_b64=pub_lookup["public_key_x25519"],
                sender_id=env.dev_ctx.principal_id,
                recipient_id=pub_lookup["principal_id"],
                label="deploy-key",
            )
            drop_resp = await client.post(
                "/api/v1/drops",
                headers=dev_headers,
                json={"recipient_handle": "bob", "label": "deploy-key", **enc},
            )
            assert drop_resp.status_code == 201
            drop_id = drop_resp.json()["id"]

            # Even server owner is blocked with 403 and does not burn the drop
            owner_try = await client.post(f"/api/v1/drops/{drop_id}/claim", headers=owner_headers)
            assert owner_try.status_code == 403

            # @bob claims and decrypts cleanly; second claim returns 404
            claimed = await client.post(f"/api/v1/drops/{drop_id}/claim", headers=bob_headers)
            assert claimed.status_code == 200
            c_data = claimed.json()
            decrypted = decrypt_drop(
                ephemeral_pubkey=c_data["ephemeral_pubkey"],
                nonce_b64=c_data["nonce_b64"],
                ciphertext_b64=c_data["ciphertext_b64"],
                recipient_privkey_b64=bob_priv,
                sender_id=c_data["sender_id"],
                recipient_id=c_data["recipient_id"],
                label=c_data["label"],
            )
            assert decrypted == b"top-secret-deploy-key-2026"

            second_claim = await client.post(f"/api/v1/drops/{drop_id}/claim", headers=bob_headers)
            assert second_claim.status_code == 404
    finally:
        server.should_exit = True
        env.services.event_bus.shutdown()
        await asyncio.wait_for(server_task, timeout=5.0)
        sock.close()
