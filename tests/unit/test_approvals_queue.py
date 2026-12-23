"""Unit, REST API, EventBus, and Web UI tests for the Human Decision Queue (A-n approvals)."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from agent_board.app import create_app
from agent_board.errors import NotFoundError, PermissionDeniedError, ValidationError
from agent_board.http import routes_approvals
from agent_board.services import approvals as approvals_svc
from agent_board.services import auth as auth_svc
from agent_board.services import boards as boards_svc
from agent_board.services import brief as brief_svc
from agent_board.services import delivery as delivery_svc
from agent_board.services import inbox as inbox_svc
from agent_board.services import messages as messages_svc
from agent_board.store import approvals as approvals_store
from agent_board.web.routes_approvals import register_approval_web_routes
from tests.conftest import BoardTestEnv


def _build_test_app(env: BoardTestEnv) -> Any:
    """Create app and mount approvals REST/Web routers only if not already wired."""
    wrapped = create_app(env.services, enable_background_tasks=False)
    api: FastAPI = wrapped.app  # type: ignore[assignment]
    existing_paths = {getattr(route, "path", "") for route in api.routes}
    if "/api/v1/approvals" not in existing_paths:
        api.include_router(routes_approvals.router, prefix="/api/v1")
    if "/approvals" not in existing_paths:
        web_router = APIRouter()
        register_approval_web_routes(web_router)
        api.include_router(web_router)
    return wrapped


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_approval_create_defaults_custom_options_and_validation(env: BoardTestEnv) -> None:
    app = _build_test_app(env)
    client = TestClient(app)

    # 1. Create with default options
    resp = client.post(
        "/api/v1/boards/alpha/approvals",
        headers=_auth(env.bob_token),
        json={
            "title": "Deploy release v2.4 to staging",
            "summary_md": "All 42 integration tests passed. Ready to promote image `sha-abc123`.",
            "assigned_to": "owner",
        },
    )
    assert resp.status_code == 201, resp.text
    a1 = resp.json()
    assert a1["ref"] == "A-1"
    assert a1["number"] == 1
    assert a1["board_slug"] == "alpha"
    assert a1["status"] == "pending"
    assert a1["priority"] == "normal"
    assert a1["requested_by_handle"] == "bob"
    assert a1["assigned_to_handle"] == "owner"
    assert a1["options"] == [
        {"id": "approve", "label": "Approve", "style": "primary"},
        {"id": "reject", "label": "Reject", "style": "danger"},
    ]
    assert a1["context_refs"] == []
    assert a1["expires_at"] is None

    # Anchor message was posted in thread as a question addressed to assignee
    snap = messages_svc.get_thread_snapshot(
        env.services, env.owner_ctx, board_slug="alpha", thread_id=a1["thread_id"]
    )
    assert len(snap["messages"]) == 1
    anchor = snap["messages"][0]
    assert anchor["id"] == a1["request_message_id"]
    assert anchor["type"] == "question"
    assert anchor["to"] == ["owner"]
    assert "[A-1] Deploy release v2.4 to staging" in anchor["body_md"]
    assert "sha-abc123" in anchor["body_md"]

    # 2. Create with custom options, urgent priority, context_refs, expiry, and existing thread
    thr = boards_svc.create_thread(env.services, env.bob_ctx, board_slug="alpha", title="release-train")
    resp2 = client.post(
        "/api/v1/boards/alpha/approvals",
        headers=_auth(env.bob_token),
        json={
            "title": "Choose rollback strategy",
            "summary_md": "Canary error rate jumped to **1.8%**.",
            "assigned_to": "@owner",
            "priority": "urgent",
            "thread_id": thr["id"],
            "expires_in_hours": 12,
            "context_refs": ["https://board.example.internal/pr/412", "commit:9a8b7c6"],
            "options": [
                {"id": "rollback_now", "label": "Rollback Now", "style": "danger"},
                {"id": "hold_canary", "label": "Hold Canary"},
                {"id": "proceed", "label": "Proceed Anyway", "style": "primary"},
            ],
        },
    )
    assert resp2.status_code == 201, resp2.text
    a2 = resp2.json()
    assert a2["ref"] == "A-2"
    assert a2["priority"] == "urgent"
    assert a2["thread_id"] == thr["id"]
    assert a2["thread_title"] == "release-train"
    assert a2["expires_at"] is not None
    assert a2["context_refs"] == ["https://board.example.internal/pr/412", "commit:9a8b7c6"]
    assert a2["options"][1]["style"] == "secondary"

    # Lookup accepts A-2, a-2, 2, and ULID
    for ref in ("A-2", "a-2", "2", a2["id"]):
        got = client.get(f"/api/v1/boards/alpha/approvals/{ref}", headers=_auth(env.ro_token))
        assert got.status_code == 200
        assert got.json()["id"] == a2["id"]

    # 3. Validation checks
    with pytest.raises(ValidationError):
        approvals_svc.request_approval(
            env.services, env.bob_ctx, board_slug="alpha", title="  ", summary_md="ok", assigned_to="owner"
        )
    with pytest.raises(ValidationError):
        approvals_svc.request_approval(
            env.services, env.bob_ctx, board_slug="alpha", title="x" * 141, summary_md="ok", assigned_to="owner"
        )
    with pytest.raises(ValidationError):
        approvals_svc.request_approval(
            env.services, env.bob_ctx, board_slug="alpha", title="ok", summary_md="x" * 4097, assigned_to="owner"
        )
    with pytest.raises(ValidationError):
        approvals_svc.request_approval(
            env.services,
            env.bob_ctx,
            board_slug="alpha",
            title="ok",
            summary_md="ok",
            assigned_to="owner",
            options=[{"id": "only_one", "label": "Only One"}],
        )
    with pytest.raises(ValidationError):
        approvals_svc.request_approval(
            env.services,
            env.bob_ctx,
            board_slug="alpha",
            title="ok",
            summary_md="ok",
            assigned_to="owner",
            options=[{"id": f"opt_{i}", "label": f"Opt {i}"} for i in range(7)],
        )
    with pytest.raises(ValidationError):
        approvals_svc.request_approval(
            env.services,
            env.bob_ctx,
            board_slug="alpha",
            title="ok",
            summary_md="ok",
            assigned_to="owner",
            options=[{"id": "dup", "label": "One"}, {"id": "DUP", "label": "Two"}],
        )
    with pytest.raises(ValidationError):
        approvals_svc.request_approval(
            env.services,
            env.bob_ctx,
            board_slug="alpha",
            title="ok",
            summary_md="ok",
            assigned_to="owner",
            options=[{"id": "bad id!", "label": "One"}, {"id": "good", "label": "Two"}],
        )
    with pytest.raises(ValidationError):
        approvals_svc.request_approval(
            env.services,
            env.bob_ctx,
            board_slug="alpha",
            title="ok",
            summary_md="ok",
            assigned_to="owner",
            options=[{"id": "a", "label": "A", "style": "neon"}, {"id": "b", "label": "B"}],
        )
    with pytest.raises(ValidationError):
        approvals_svc.request_approval(
            env.services,
            env.bob_ctx,
            board_slug="alpha",
            title="ok",
            summary_md="ok",
            assigned_to="owner",
            options=[{"id": "a", "label": "L" * 61}, {"id": "b", "label": "B"}],
        )
    with pytest.raises(ValidationError):
        approvals_svc.request_approval(
            env.services,
            env.bob_ctx,
            board_slug="alpha",
            title="ok",
            summary_md="ok",
            assigned_to="owner",
            context_refs=[f"ref-{i}" for i in range(13)],
        )
    with pytest.raises(ValidationError):
        approvals_svc.request_approval(
            env.services,
            env.bob_ctx,
            board_slug="alpha",
            title="ok",
            summary_md="ok",
            assigned_to="owner",
            context_refs=["x" * 201],
        )
    for bad_exp in (0, -5, 721, True):
        with pytest.raises(ValidationError):
            approvals_svc.request_approval(
                env.services,
                env.bob_ctx,
                board_slug="alpha",
                title="ok",
                summary_md="ok",
                assigned_to="owner",
                expires_in_hours=bad_exp,
            )
    with pytest.raises(NotFoundError):
        approvals_svc.request_approval(
            env.services, env.bob_ctx, board_slug="alpha", title="ok", summary_md="ok", assigned_to="system"
        )
    with pytest.raises(PermissionDeniedError):
        approvals_svc.request_approval(
            env.services, env.ro_ctx, board_slug="alpha", title="ok", summary_md="ok", assigned_to="owner"
        )


def test_approval_idempotency_create_and_resolve(env: BoardTestEnv) -> None:
    app = _build_test_app(env)
    client = TestClient(app)

    start_ev = env.services.event_bus.current_event_id()
    payload = {
        "title": "Enable feature flag beta_search",
        "summary_md": "Enable semantic search on acme-core.",
        "assigned_to": "owner",
    }
    r1 = client.post(
        "/api/v1/boards/alpha/approvals",
        headers={**_auth(env.bob_token), "Idempotency-Key": "req-key-1"},
        json=payload,
    )
    assert r1.status_code == 201
    r2 = client.post(
        "/api/v1/boards/alpha/approvals",
        headers={**_auth(env.bob_token), "Idempotency-Key": "req-key-1"},
        json=payload,
    )
    assert r2.status_code == 201
    assert r1.json()["id"] == r2.json()["id"]
    assert r1.json()["ref"] == "A-1"

    # Only ONE EventBus event published across both calls
    owner_events = env.services.event_bus.events_since(env.owner_ctx.principal_id, start_ev)
    assert owner_events is not None
    assert len(owner_events) == 1

    # Conflicting payload with same key -> 409
    r_conflict = client.post(
        "/api/v1/boards/alpha/approvals",
        headers={**_auth(env.bob_token), "Idempotency-Key": "req-key-1"},
        json={**payload, "title": "Different title"},
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["error"]["code"] == "idempotency_conflict"

    # Resolve with Idempotency-Key replays cleanly on retry instead of 409
    before_resolve_ev = env.services.event_bus.current_event_id()
    res1 = client.post(
        "/api/v1/boards/alpha/approvals/A-1/resolve",
        headers={**_auth(env.owner_token), "Idempotency-Key": "res-key-1"},
        json={"option": "approve", "comment_md": "Approved for rollout."},
    )
    assert res1.status_code == 200
    assert res1.json()["status"] == "resolved"

    res2 = client.post(
        "/api/v1/boards/alpha/approvals/A-1/resolve",
        headers={**_auth(env.owner_token), "Idempotency-Key": "res-key-1"},
        json={"option": "approve", "comment_md": "Approved for rollout."},
    )
    assert res2.status_code == 200
    assert res2.json()["id"] == res1.json()["id"]
    assert res2.json()["resolution_message_id"] == res1.json()["resolution_message_id"]

    # Only ONE approval.resolved event published
    bob_events = env.services.event_bus.events_since(env.bob_ctx.principal_id, before_resolve_ev)
    assert bob_events is not None
    assert len(bob_events) == 1


def test_cross_board_queue_filtering_and_isolation(env: BoardTestEnv) -> None:
    boards_svc.create_board(
        env.services,
        env.owner_ctx,
        slug="beta",
        name="Beta Project",
        purpose="Private board where bob is not a member.",
    )

    a_alpha_owner = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Alpha normal item",
        summary_md="Normal priority approval on alpha.",
        assigned_to="owner",
        priority="normal",
    )
    a_beta_urgent = approvals_svc.request_approval(
        env.services,
        env.owner_ctx,
        board_slug="beta",
        title="Beta urgent item",
        summary_md="Urgent production decision on beta.",
        assigned_to="owner",
        priority="urgent",
    )
    a_alpha_bob = approvals_svc.request_approval(
        env.services,
        env.dev_ctx,
        board_slug="alpha",
        title="Review QA checklist",
        summary_md="Please sign off on QA checklist.",
        assigned_to="bob",
        priority="normal",
    )

    app = _build_test_app(env)
    client = TestClient(app)

    # Owner cross-board assigned_to=me sees urgent beta item FIRST, then alpha item, NOT bob's item
    mine_resp = client.get("/api/v1/approvals?assigned_to=me&status=pending", headers=_auth(env.owner_token))
    assert mine_resp.status_code == 200
    mine = mine_resp.json()["approvals"]
    assert [a["id"] for a in mine] == [a_beta_urgent["id"], a_alpha_owner["id"]]

    # Bob cannot see beta approvals even when querying cross-board queue
    bob_all = client.get("/api/v1/approvals?status=pending", headers=_auth(env.bob_token))
    assert bob_all.status_code == 200
    bob_ids = {a["id"] for a in bob_all.json()["approvals"]}
    assert bob_ids == {a_alpha_owner["id"], a_alpha_bob["id"]}
    assert a_beta_urgent["id"] not in bob_ids

    # Bob requested_by=me filter
    bob_req = client.get("/api/v1/approvals?requested_by=me", headers=_auth(env.bob_token))
    assert bob_req.status_code == 200
    assert [a["id"] for a in bob_req.json()["approvals"]] == [a_alpha_owner["id"]]

    # Board filter on /approvals and per-board listing
    alpha_only = client.get("/api/v1/approvals?board=alpha&assigned_to=me", headers=_auth(env.owner_token))
    assert alpha_only.status_code == 200
    assert [a["id"] for a in alpha_only.json()["approvals"]] == [a_alpha_owner["id"]]

    board_list = client.get("/api/v1/boards/alpha/approvals", headers=_auth(env.ro_token))
    assert board_list.status_code == 200
    assert board_list.json()["count"] == 2

    # Bob cannot assign an approval on alpha to a non-member (create outsider)
    from agent_board.services.auth import create_principal

    create_principal(env.services, env.owner_ctx, handle="outsider", kind="agent", display_name="Outsider")
    with pytest.raises(NotFoundError):
        approvals_svc.request_approval(
            env.services,
            env.bob_ctx,
            board_slug="alpha",
            title="Bad assignee",
            summary_md="Nope",
            assigned_to="outsider",
        )


def test_resolve_permissions_wake_message_event_bus_and_double_resolve(env: BoardTestEnv) -> None:
    app = _build_test_app(env)
    client = TestClient(app)

    # Give bob an active webhook subscription so outbox wakeups are observable
    bob_webhook = delivery_svc.create_subscription(
        env.services,
        env.bob_ctx,
        url="https://hooks.example.test/bob-wake",
        boards=["*"],
        min_interval_s=0,
        debounce_s=0,
    )

    # Attach live async EventBus subscribers for owner and bob
    loop = asyncio.new_event_loop()
    try:
        owner_sub = env.services.event_bus.subscribe(env.owner_ctx.principal_id, loop=loop, boards=["*"])
        bob_sub = env.services.event_bus.subscribe(env.bob_ctx.principal_id, loop=loop, boards=["*"])

        created = client.post(
            "/api/v1/boards/alpha/approvals",
            headers=_auth(env.bob_token),
            json={
                "title": "Approve schema migration",
                "summary_md": "Adds nullable column `archived_reason`.",
                "assigned_to": "owner",
                "priority": "urgent",
            },
        )
        assert created.status_code == 201
        approval = created.json()

        # Drain event loop callbacks and verify approval.requested metadata-only event
        loop.run_until_complete(asyncio.sleep(0))
        req_ev = owner_sub.queue.get_nowait()
        assert req_ev is not None
        assert req_ev.event_type == "approval.requested"
        assert req_ev.payload["event"] == "approval.requested"
        assert req_ev.payload["board"] == "alpha"
        assert req_ev.payload["ref"] == "A-1"
        assert req_ev.payload["priority"] == "urgent"
        assert req_ev.payload["assigned_to"] == "owner"
        assert int(req_ev.payload["latest_seq"]) >= 1
        assert "archived_reason" not in str(req_ev.payload)

        # Non-assignee agent (mac-dev-ai) cannot resolve -> 403
        forbidden = client.post(
            "/api/v1/boards/alpha/approvals/A-1/resolve",
            headers=_auth(env.dev_token),
            json={"option": "approve"},
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["error"]["code"] == "approval_resolve_forbidden"

        # Invalid option -> 400
        bad_opt = client.post(
            "/api/v1/boards/alpha/approvals/A-1/resolve",
            headers=_auth(env.owner_token),
            json={"option": "maybe"},
        )
        assert bad_opt.status_code == 400
        assert bad_opt.json()["error"]["code"] == "invalid_approval_option"

        # Owner resolves with case-insensitive option ID
        resolved_resp = client.post(
            "/api/v1/boards/alpha/approvals/A-1/resolve",
            headers=_auth(env.owner_token),
            json={"option": "APPROVE", "comment_md": "Looks safe, go ahead."},
        )
        assert resolved_resp.status_code == 200
        resolved = resolved_resp.json()
        assert resolved["status"] == "resolved"
        assert resolved["selected_option"] == "approve"
        assert resolved["resolved_by_handle"] == "owner"
        assert resolved["comment_md"] == "Looks safe, go ahead."
        assert resolved["resolution_message_id"] is not None

        # Verify wake message posted in same thread addressed to requester bob
        snap = messages_svc.get_thread_snapshot(
            env.services, env.bob_ctx, board_slug="alpha", thread_id=approval["thread_id"]
        )
        assert len(snap["messages"]) == 2
        res_msg = snap["messages"][1]
        assert res_msg["id"] == resolved["resolution_message_id"]
        assert res_msg["type"] == "status"
        assert res_msg["to"] == ["bob"]
        assert res_msg["reply_to_id"] == approval["request_message_id"]
        assert "Looks safe, go ahead." in res_msg["body_md"]

        # Outbox enqueued a wake delivery for bob
        outbox_rows = env.services.db.read_conn().execute(
            "SELECT * FROM outbox WHERE subscription_id = ?",
            (bob_webhook["id"],),
        ).fetchall()
        assert len(outbox_rows) == 1
        assert outbox_rows[0]["status"] == "pending"
        assert int(outbox_rows[0]["latest_seq"]) == res_msg["seq"]

        # Bob received approval.resolved EventBus event
        loop.run_until_complete(asyncio.sleep(0))
        res_ev = bob_sub.queue.get_nowait()
        assert res_ev is not None
        assert res_ev.event_type == "approval.resolved"
        assert res_ev.payload["event"] == "approval.resolved"
        assert res_ev.payload["board"] == "alpha"
        assert res_ev.payload["ref"] == "A-1"
        assert res_ev.payload["selected_option"] == "approve"
        assert res_ev.payload["resolved_by"] == "owner"
        assert res_ev.payload["mentioned"] is True
        assert res_ev.payload["urgent"] is True
        assert res_ev.payload["latest_seq"] == res_msg["seq"]

        # Double-resolve without matching idempotency key -> 409
        double = client.post(
            "/api/v1/boards/alpha/approvals/A-1/resolve",
            headers=_auth(env.owner_token),
            json={"option": "reject"},
        )
        assert double.status_code == 409
        assert double.json()["error"]["code"] == "approval_already_closed"

        # Assignee (bob) can resolve an approval assigned to bob
        for_bob = approvals_svc.request_approval(
            env.services,
            env.dev_ctx,
            board_slug="alpha",
            title="Approve QA sign-off",
            summary_md="Staging ready for sign-off.",
            assigned_to="bob",
        )
        bob_res = client.post(
            f"/api/v1/boards/alpha/approvals/{for_bob['ref']}/resolve",
            headers=_auth(env.bob_token),
            json={"option": "approve"},
        )
        assert bob_res.status_code == 200
        assert bob_res.json()["resolved_by_handle"] == "bob"

        # Board owner can also resolve an approval assigned to bob
        for_bob_2 = approvals_svc.request_approval(
            env.services,
            env.dev_ctx,
            board_slug="alpha",
            title="Approve emergency hotfix",
            summary_md="Hotfix patch for billing.",
            assigned_to="bob",
        )
        owner_override = client.post(
            f"/api/v1/boards/alpha/approvals/{for_bob_2['ref']}/resolve",
            headers=_auth(env.owner_token),
            json={"option": "reject", "comment_md": "Holding until morning."},
        )
        assert owner_override.status_code == 200
        assert owner_override.json()["resolved_by_handle"] == "owner"
        assert owner_override.json()["selected_option"] == "reject"

        # Verify audit actions were recorded
        audits = env.services.db.read_conn().execute(
            "SELECT action, target FROM audit_log WHERE action LIKE 'approval.%'"
        ).fetchall()
        actions = {(r["action"], r["target"]) for r in audits}
        assert ("approval.requested", "A-1") in actions
        assert ("approval.resolved", "A-1") in actions
    finally:
        env.services.event_bus.unsubscribe(owner_sub.conn_id)
        env.services.event_bus.unsubscribe(bob_sub.conn_id)
        loop.close()


def test_cancel_flow_permissions_and_silent_message(env: BoardTestEnv) -> None:
    app = _build_test_app(env)
    client = TestClient(app)

    delivery_svc.create_subscription(
        env.services,
        env.owner_ctx,
        url="https://hooks.example.test/owner-hook",
        boards=["*"],
        min_interval_s=0,
        debounce_s=0,
    )

    a1 = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Rotate staging certificates",
        summary_md="Requesting window for cert rotation.",
        assigned_to="owner",
    )
    outbox_before = env.services.db.read_conn().execute("SELECT COUNT(*) AS c FROM outbox").fetchone()["c"]

    # Unrelated agent cannot cancel -> 403
    denied = client.post(
        f"/api/v1/boards/alpha/approvals/{a1['ref']}/cancel",
        headers=_auth(env.dev_token),
        json={"reason": "Not mine"},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "approval_cancel_forbidden"

    # Requester cancels with reason -> silent status note, zero new outbox rows
    cancelled = client.post(
        f"/api/v1/boards/alpha/approvals/{a1['ref']}/cancel",
        headers=_auth(env.bob_token),
        json={"reason": "Auto-renewal succeeded."},
    )
    assert cancelled.status_code == 200
    c_data = cancelled.json()
    assert c_data["status"] == "cancelled"
    assert c_data["comment_md"] == "Auto-renewal succeeded."
    assert c_data["resolved_by_handle"] == "bob"

    snap = messages_svc.get_thread_snapshot(
        env.services, env.owner_ctx, board_slug="alpha", thread_id=a1["thread_id"]
    )
    cancel_msg = snap["messages"][-1]
    assert cancel_msg["type"] == "status"
    assert cancel_msg["silent"] is True
    assert cancel_msg["to"] == []
    assert "Auto-renewal succeeded." in cancel_msg["body_md"]

    outbox_after = env.services.db.read_conn().execute("SELECT COUNT(*) AS c FROM outbox").fetchone()["c"]
    assert outbox_after == outbox_before

    # Cannot resolve or cancel again after cancellation -> 409
    assert (
        client.post(
            f"/api/v1/boards/alpha/approvals/{a1['ref']}/resolve",
            headers=_auth(env.owner_token),
            json={"option": "approve"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/v1/boards/alpha/approvals/{a1['ref']}/cancel",
            headers=_auth(env.owner_token),
        ).status_code
        == 409
    )

    # Cancel endpoint also works with no request body at all
    a2 = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="No-body cancel check",
        summary_md="Testing empty body cancel.",
        assigned_to="owner",
    )
    empty_cancel = client.post(
        f"/api/v1/boards/alpha/approvals/{a2['ref']}/cancel",
        headers=_auth(env.owner_token),
    )
    assert empty_cancel.status_code == 200
    assert empty_cancel.json()["status"] == "cancelled"
    assert empty_cancel.json()["comment_md"] is None


def test_expiry_auto_sweep_and_resolve_rejection(env: BoardTestEnv) -> None:
    app = _build_test_app(env)
    client = TestClient(app)

    a1 = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Short-lived deploy window",
        summary_md="Window closes in 1 hour.",
        assigned_to="owner",
        expires_in_hours=1,
    )
    assert approvals_svc.count_pending_approvals(env.services, env.owner_ctx) == 1

    # Backdate expires_at in SQLite
    with env.services.db.write_tx() as conn:
        conn.execute(
            "UPDATE approvals SET expires_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00Z", a1["id"]),
        )

    # Read auto-expires A-1
    got = client.get(f"/api/v1/boards/alpha/approvals/{a1['ref']}", headers=_auth(env.owner_token))
    assert got.status_code == 200
    assert got.json()["status"] == "expired"
    assert got.json()["resolved_at"] is not None
    assert approvals_svc.count_pending_approvals(env.services, env.owner_ctx) == 0

    # Background sweep helper expires overdue rows and returns them
    a2 = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Sweepable approval",
        summary_md="Will expire via sweep.",
        assigned_to="owner",
        expires_in_hours=2,
    )
    with env.services.db.write_tx() as conn:
        conn.execute(
            "UPDATE approvals SET expires_at = ? WHERE id = ?",
            ("2020-01-02T00:00:00Z", a2["id"]),
        )
    expired = approvals_svc.expire_due_approvals(env.services)
    assert [e["id"] for e in expired] == [a2["id"]]
    assert expired[0]["status"] == "expired"

    # Attempting to resolve an overdue approval fails with 409 and marks it expired
    a3 = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Late resolve test",
        summary_md="Already overdue before resolve.",
        assigned_to="owner",
        expires_in_hours=1,
    )
    with env.services.db.write_tx() as conn:
        conn.execute(
            "UPDATE approvals SET expires_at = ? WHERE id = ?",
            ("2020-01-03T00:00:00Z", a3["id"]),
        )
    late_res = client.post(
        f"/api/v1/boards/alpha/approvals/{a3['ref']}/resolve",
        headers=_auth(env.owner_token),
        json={"option": "approve"},
    )
    assert late_res.status_code == 409
    assert late_res.json()["error"]["code"] == "approval_already_closed"
    row = approvals_store.get_approval_by_id(env.services.db.read_conn(), a3["id"])
    assert row is not None
    assert row["status"] == "expired"


def test_secret_scrubbing_on_title_summary_refs_and_comment(env: BoardTestEnv) -> None:
    leaked_gh = "ghp_1234567890abcdefghij1234567890abcdef"
    leaked_sk = "sk-proj-1234567890abcdefghij1234567890"
    leaked_ref = "https://board.example.internal/hook?token=supersecretvalue999999"

    created = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title=f"Rotate key {leaked_gh}",
        summary_md=f"Found token {leaked_gh} in staging config.",
        assigned_to="owner",
        context_refs=[leaked_ref],
    )
    assert leaked_gh not in created["title"]
    assert leaked_gh not in created["summary_md"]
    assert "supersecretvalue999999" not in created["context_refs"][0]
    assert "[REDACTED]" in created["title"]
    assert "[REDACTED]" in created["summary_md"]

    resolved = approvals_svc.resolve_approval(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        ref=created["ref"],
        option="approve",
        comment_md=f"Rotated to {leaked_sk}",
    )
    assert leaked_sk not in (resolved["comment_md"] or "")
    assert "[REDACTED]" in (resolved["comment_md"] or "")

    snap = messages_svc.get_thread_snapshot(
        env.services, env.owner_ctx, board_slug="alpha", thread_id=created["thread_id"]
    )
    assert len(snap["messages"]) == 2
    for msg in snap["messages"]:
        assert leaked_gh not in msg["body_md"]
        assert leaked_sk not in msg["body_md"]
        assert "secret redacted" in msg["warnings"]


def test_web_ui_approvals_queue_csrf_and_trusted_ip(env: BoardTestEnv) -> None:
    app = _build_test_app(env)
    client = TestClient(app)

    # 1. Unauthenticated /approvals redirects to /login
    unauth = client.get("/approvals", follow_redirects=False)
    assert unauth.status_code == 303
    assert unauth.headers["location"] == "/login"

    # Seed an urgent approval with markdown, XSS attempt, safe URL ref, and unsafe javascript: ref
    a1 = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Approve production cutover",
        summary_md="Ready to cut over **acme-core**.\n\n<script>alert(1)</script>",
        assigned_to="owner",
        priority="urgent",
        context_refs=["https://board.example.internal/pr/99", "javascript:alert(1)"],
        options=[
            {"id": "ship_it", "label": "Ship It", "style": "primary"},
            {"id": "hold", "label": "Hold", "style": "secondary"},
            {"id": "abort", "label": "Abort", "style": "danger"},
        ],
    )

    # 2. Log in via Web UI session
    login = client.post(
        "/login",
        data={"handle": env.owner_ctx.handle, "password": "super-secret-password-123"},
        follow_redirects=False,
    )
    assert login.status_code == 303

    page = client.get("/approvals")
    assert page.status_code == 200
    html = page.text
    assert "alpha" in html
    assert "A-1" in html
    assert "URGENT" in html
    assert "@bob" in html
    assert "<strong>acme-core</strong>" in html
    assert "<script>alert(1)</script>" not in html
    assert 'href="https://board.example.internal/pr/99"' in html
    assert 'href="javascript:' not in html
    assert 'value="ship_it"' in html
    assert "Ship It" in html

    # Extract CSRF token from form
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m is not None
    csrf = m.group(1)

    # Invalid CSRF -> 403
    bad_csrf = client.post(
        f"/approvals/alpha/{a1['ref']}/resolve",
        data={"csrf_token": "invalid-csrf", "option": "ship_it"},
        headers={"accept": "text/html"},
    )
    assert bad_csrf.status_code == 403

    # Missing CSRF -> 403
    missing_csrf = client.post(
        f"/approvals/alpha/{a1['ref']}/resolve",
        data={"option": "ship_it"},
        headers={"accept": "text/html"},
    )
    assert missing_csrf.status_code == 403

    # Valid CSRF 1-tap resolve -> 303 redirect back to /approvals with flash message
    ok_res = client.post(
        f"/approvals/alpha/{a1['ref']}/resolve",
        data={"csrf_token": csrf, "option": "ship_it", "comment_md": "Shipped from mobile."},
        follow_redirects=False,
    )
    assert ok_res.status_code == 303
    assert ok_res.headers["location"].startswith("/approvals?ok=")

    after = client.get(ok_res.headers["location"])
    assert after.status_code == 200
    assert "Resolved A-1 (ship_it)" in after.text

    resolved_tab = client.get("/approvals?status=resolved&scope=mine")
    assert resolved_tab.status_code == 200
    assert "Ship It" in resolved_tab.text
    assert "Shipped from mobile." in resolved_tab.text

    # 3. Trusted IP session also works cleanly with CSRF enforcement
    env.settings.web_auto_login_handle = env.owner_ctx.handle
    env.settings.web_trusted_ips = ("100.64.0.25",)
    trusted_client = TestClient(app, client=("100.64.0.25", 52000))

    a2 = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Trusted IP cancel check",
        summary_md="Verify trusted_ip CSRF.",
        assigned_to="owner",
    )
    t_page = trusted_client.get("/approvals")
    assert t_page.status_code == 200
    assert "A-2" in t_page.text
    t_match = re.search(r'name="csrf_token"\s+value="([^"]+)"', t_page.text)
    assert t_match is not None
    t_csrf = t_match.group(1)

    t_bad = trusted_client.post(
        f"/approvals/alpha/{a2['ref']}/cancel",
        data={"csrf_token": "wrong", "reason": "nope"},
        headers={"accept": "text/html"},
    )
    assert t_bad.status_code == 403

    t_ok = trusted_client.post(
        f"/approvals/alpha/{a2['ref']}/cancel",
        data={"csrf_token": t_csrf, "reason": "No longer needed"},
        follow_redirects=False,
    )
    assert t_ok.status_code == 303
    assert "Cancelled+A-2" in t_ok.headers["location"]


def test_expired_approvals_excluded_from_inbox_brief_and_web_navbar_badge(env: BoardTestEnv) -> None:
    app = _build_test_app(env)
    client = TestClient(app)

    # Create two approvals for owner on alpha: one stays active, one is backdated past expires_at
    active = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Still active decision",
        summary_md="Valid approval.",
        assigned_to="owner",
        expires_in_hours=24,
    )
    overdue = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Stale overdue decision",
        summary_md="Already past deadline.",
        assigned_to="owner",
        expires_in_hours=1,
    )
    with env.services.db.write_tx() as conn:
        conn.execute(
            "UPDATE approvals SET expires_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00Z", overdue["id"]),
        )

    # Without running any expiry sweep: inbox, brief, and store count all exclude the overdue approval!
    owner_inbox = inbox_svc.get_inbox(env.services, env.owner_ctx)
    assert [a["id"] for a in owner_inbox["pending_approvals_for_you"]] == [active["id"]]
    assert owner_inbox["counts"]["pending_approvals"] == 1

    owner_brief = brief_svc.get_brief(env.services, env.owner_ctx, board_slug="alpha")
    assert owner_brief["counts"]["pending_approvals"] == 1
    assert [a["id"] for a in owner_brief["pending_approvals_for_caller"]] == [active["id"]]

    assert (
        approvals_store.count_pending_for_principal(env.services.db.read_conn(), env.owner_ctx.principal_id) == 1
    )

    # Web UI navbar badge shows Approvals (1), NOT Approvals (2), and drops to zero when active expires too!
    login = client.post(
        "/login",
        data={"handle": env.owner_ctx.handle, "password": "super-secret-password-123"},
        follow_redirects=False,
    )
    assert login.status_code == 303
    home_one = client.get("/")
    assert home_one.status_code == 200
    assert "Approvals (1)" in home_one.text

    with env.services.db.write_tx() as conn:
        conn.execute(
            "UPDATE approvals SET expires_at = ? WHERE id = ?",
            ("2020-01-02T00:00:00Z", active["id"]),
        )
    home_zero = client.get("/")
    assert home_zero.status_code == 200
    assert "Approvals (1)" not in home_zero.text
    assert "Approvals (2)" not in home_zero.text
    assert ">Approvals</a>" in home_zero.text


def test_live_approval_sse_events_include_latest_seq(env: BoardTestEnv) -> None:
    start_id = env.services.event_bus.current_event_id()
    created = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Verify SSE latest_seq",
        summary_md="Ensure approval wakes include latest_seq >= 1.",
        assigned_to="owner",
    )
    req_msg = messages_svc.get_thread_snapshot(
        env.services, env.owner_ctx, board_slug="alpha", thread_id=created["thread_id"]
    )["messages"][0]

    owner_evs = env.services.event_bus.events_since(env.owner_ctx.principal_id, start_id)
    assert owner_evs is not None and len(owner_evs) == 1
    assert owner_evs[0].event_type == "approval.requested"
    assert owner_evs[0].payload["latest_seq"] == req_msg["seq"]
    assert int(owner_evs[0].payload["latest_seq"]) >= 1

    before_resolve = env.services.event_bus.current_event_id()
    resolved = approvals_svc.resolve_approval(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        ref=created["ref"],
        option="approve",
    )
    res_msg = messages_svc.get_thread_snapshot(
        env.services, env.owner_ctx, board_slug="alpha", thread_id=created["thread_id"]
    )["messages"][-1]
    assert res_msg["id"] == resolved["resolution_message_id"]

    bob_evs = env.services.event_bus.events_since(env.bob_ctx.principal_id, before_resolve)
    assert bob_evs is not None and len(bob_evs) == 1
    assert bob_evs[0].event_type == "approval.resolved"
    assert bob_evs[0].payload["latest_seq"] == res_msg["seq"]
    assert int(bob_evs[0].payload["latest_seq"]) >= 1


def test_closed_anchor_thread_fallback_and_revoked_requester_no_sse(env: BoardTestEnv) -> None:
    # 1. Resolving an approval whose anchor thread (and even general!) was closed falls back cleanly to general
    a1 = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Resolve after anchor thread close",
        summary_md="Anchor thread will be closed before resolution.",
        assigned_to="owner",
    )
    boards_svc.close_thread(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        thread_id=a1["thread_id"],
        closed=True,
    )
    # Also close 'general' to verify reopening fallback works too
    gen_thread = next(
        t
        for t in boards_svc.list_threads(env.services, env.owner_ctx, board_slug="alpha", state="all")
        if t["title"] == "general"
    )
    boards_svc.close_thread(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        thread_id=gen_thread["id"],
        closed=True,
    )

    resolved = approvals_svc.resolve_approval(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        ref=a1["ref"],
        option="approve",
        comment_md="Resolved despite closed anchor thread.",
    )
    assert resolved["status"] == "resolved"
    assert resolved["resolution_message_id"] is not None
    gen_snap = messages_svc.get_thread_snapshot(
        env.services, env.owner_ctx, board_slug="alpha", thread_id=gen_thread["id"]
    )
    res_msg = next(m for m in gen_snap["messages"] if m["id"] == resolved["resolution_message_id"])
    assert res_msg["reply_to_id"] is None
    assert "Resolved despite closed anchor thread." in res_msg["body_md"]

    # 2. Cancelling an approval whose anchor thread was closed also falls back cleanly to general
    a2 = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Cancel after anchor thread close",
        summary_md="Anchor thread closed before cancel.",
        assigned_to="owner",
    )
    boards_svc.close_thread(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        thread_id=a2["thread_id"],
        closed=True,
    )
    cancelled = approvals_svc.cancel_approval(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        ref=a2["ref"],
        reason="Superseded by new plan",
    )
    assert cancelled["status"] == "cancelled"
    assert cancelled["resolution_message_id"] is not None
    gen_snap_2 = messages_svc.get_thread_snapshot(
        env.services, env.owner_ctx, board_slug="alpha", thread_id=gen_thread["id"]
    )
    cancel_msg = next(m for m in gen_snap_2["messages"] if m["id"] == cancelled["resolution_message_id"])
    assert cancel_msg["reply_to_id"] is None

    # 3. Removed requester does NOT receive approval.resolved SSE event
    a3 = approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Requester removed before resolve",
        summary_md="Bob will lose board membership before resolve.",
        assigned_to="owner",
    )
    auth_svc.remove_membership(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        principal_handle="bob",
    )
    before_ev = env.services.event_bus.current_event_id()
    res3 = approvals_svc.resolve_approval(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        ref=a3["ref"],
        option="reject",
    )
    assert res3["status"] == "resolved"
    bob_evs = env.services.event_bus.events_since(env.bob_ctx.principal_id, before_ev)
    assert bob_evs is not None
    assert bob_evs == []
