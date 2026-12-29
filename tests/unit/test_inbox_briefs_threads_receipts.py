"""Tests for stateful threads, lean versioned briefs + ETag, cross-board inbox, read caps, and wake receipts."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from agent_board.app import create_app
from agent_board.errors import ConflictError, NotFoundError, PermissionDeniedError, ValidationError
from agent_board.ids import new_ulid, utc_now_iso
from agent_board.services import attachments as att_svc
from agent_board.services import auth as auth_svc
from agent_board.services import boards as boards_svc
from agent_board.services import brief as brief_svc
from agent_board.services import decisions as decisions_svc
from agent_board.services import delivery as delivery_svc
from agent_board.services import inbox as inbox_svc
from agent_board.services import issues as issues_svc
from agent_board.services import messages as messages_svc
from agent_board.store import delivery as delivery_store
from tests.conftest import BoardTestEnv


def _insert_approval(
    env: BoardTestEnv,
    *,
    board_slug: str,
    number: int,
    title: str,
    summary_md: str,
    requested_by_id: str,
    assigned_to_id: str,
    priority: str = "normal",
    status: str = "pending",
) -> str:
    """Insert a structured approval row directly for testing brief/inbox integration."""
    now = utc_now_iso()
    approval_id = new_ulid()
    with env.services.db.write_tx() as conn:
        board = conn.execute("SELECT id FROM boards WHERE slug = ?", (board_slug,)).fetchone()
        assert board is not None
        thread = conn.execute(
            "SELECT id FROM threads WHERE board_id = ? ORDER BY created_at ASC LIMIT 1",
            (board["id"],),
        ).fetchone()
        assert thread is not None
        msg_id = new_ulid()
        seq = conn.execute(
            "UPDATE boards SET next_seq = next_seq + 1 WHERE id = ? RETURNING next_seq - 1 AS seq",
            (board["id"],),
        ).fetchone()["seq"]
        conn.execute(
            """
            INSERT INTO messages (
                id, board_id, thread_id, seq, author_id, type, priority, silent,
                body_md, data, warnings_json, reply_to_id, supersedes_id, root_id, root_seq, created_at
            )
            VALUES (?, ?, ?, ?, ?, 'question', ?, 1, ?, NULL, '[]', NULL, NULL, ?, ?, ?)
            """,
            (msg_id, board["id"], thread["id"], seq, requested_by_id, priority, summary_md, msg_id, seq, now),
        )
        conn.execute(
            """
            INSERT INTO approvals (
                id, board_id, number, title, summary_md, options_json, context_refs_json,
                requested_by, assigned_to, priority, status, thread_id, request_message_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                approval_id,
                board["id"],
                number,
                title,
                summary_md,
                json.dumps([{"id": "approve", "label": "Approve"}, {"id": "reject", "label": "Reject"}]),
                requested_by_id,
                assigned_to_id,
                priority,
                status,
                thread["id"],
                msg_id,
                now,
            ),
        )
    return approval_id


def test_stateful_threads_atomic_claim_guard_and_filters(env: BoardTestEnv) -> None:
    thr = boards_svc.create_thread(env.services, env.bob_ctx, board_slug="alpha", title="release-cut")
    assert thr["state"] == "open"
    assert thr["owner_handle"] is None
    assert thr["blocked_reason"] is None
    assert thr["updated_at"] is not None

    # Bob claims thread (defaults owner to caller)
    claimed = boards_svc.update_thread_state(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        thread_id=thr["id"],
        state="claimed",
    )
    assert claimed["state"] == "claimed"
    assert claimed["owner_handle"] == "bob"
    assert claimed["closed_at"] is None

    # Re-claiming own thread is idempotent
    reclaimed = boards_svc.update_thread_state(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        thread_id=thr["id"],
        state="claimed",
    )
    assert reclaimed["owner_handle"] == "bob"

    # Another agent cannot claim without force, AND cannot force as non-owner
    for force_flag in (False, True):
        with pytest.raises(ConflictError) as exc_info:
            boards_svc.update_thread_state(
                env.services,
                env.dev_ctx,
                board_slug="alpha",
                thread_id=thr["id"],
                state="claimed",
                force=force_flag,
            )
        assert exc_info.value.code == "thread_already_claimed"
        assert "bob" in exc_info.value.message

    # Board owner without force also hits claim guard
    with pytest.raises(ConflictError) as owner_exc:
        boards_svc.update_thread_state(
            env.services,
            env.owner_ctx,
            board_slug="alpha",
            thread_id=thr["id"],
            state="claimed",
            force=False,
        )
    assert owner_exc.value.code == "thread_already_claimed"

    # Board owner WITH force=True can take over / reassign
    forced = boards_svc.update_thread_state(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        thread_id=thr["id"],
        state="claimed",
        owner_handle="mac-dev-ai",
        force=True,
    )
    assert forced["state"] == "claimed"
    assert forced["owner_handle"] == "mac-dev-ai"

    # Invalid owner_handle (unknown or non-member) rejected
    auth_svc.create_principal(env.services, env.owner_ctx, handle="outsider", kind="agent", display_name="Outsider")
    with pytest.raises(ValidationError):
        boards_svc.update_thread_state(
            env.services,
            env.owner_ctx,
            board_slug="alpha",
            thread_id=thr["id"],
            state="claimed",
            owner_handle="outsider",
            force=True,
        )

    # Blocked state stores reason (<= 500 chars) and rejects > 500 chars
    with pytest.raises(ValidationError):
        boards_svc.update_thread_state(
            env.services,
            env.dev_ctx,
            board_slug="alpha",
            thread_id=thr["id"],
            state="blocked",
            blocked_reason="x" * 501,
        )
    blocked = boards_svc.update_thread_state(
        env.services,
        env.dev_ctx,
        board_slug="alpha",
        thread_id=thr["id"],
        state="blocked",
        blocked_reason="Waiting on staging certificate renewal",
    )
    assert blocked["state"] == "blocked"
    assert blocked["owner_handle"] == "mac-dev-ai"
    assert blocked["blocked_reason"] == "Waiting on staging certificate renewal"

    # Create one more claimed thread to verify all list_threads state filters
    thr2 = boards_svc.create_thread(env.services, env.bob_ctx, board_slug="alpha", title="qa-sweep")
    boards_svc.update_thread_state(env.services, env.bob_ctx, board_slug="alpha", thread_id=thr2["id"], state="claimed")

    # Done sets closed_at and clears blocked_reason
    done = boards_svc.update_thread_state(
        env.services,
        env.dev_ctx,
        board_slug="alpha",
        thread_id=thr["id"],
        state="done",
    )
    assert done["state"] == "done"
    assert done["blocked_reason"] is None
    assert done["closed_at"] is not None

    open_titles = {
        t["title"] for t in boards_svc.list_threads(env.services, env.bob_ctx, board_slug="alpha", state="open")
    }
    assert "qa-sweep" in open_titles  # claimed is active non-done
    assert "general" in open_titles
    assert "release-cut" not in open_titles

    claimed_titles = {
        t["title"] for t in boards_svc.list_threads(env.services, env.bob_ctx, board_slug="alpha", state="claimed")
    }
    assert claimed_titles == {"qa-sweep"}

    done_titles = {
        t["title"] for t in boards_svc.list_threads(env.services, env.bob_ctx, board_slug="alpha", state="done")
    }
    closed_titles = {
        t["title"] for t in boards_svc.list_threads(env.services, env.bob_ctx, board_slug="alpha", state="closed")
    }
    assert done_titles == closed_titles == {"release-cut"}

    # Transitioning out of done clears closed_at
    reopened = boards_svc.update_thread_state(
        env.services,
        env.dev_ctx,
        board_slug="alpha",
        thread_id=thr["id"],
        state="open",
    )
    assert reopened["state"] == "open"
    assert reopened["closed_at"] is None
    assert reopened["owner_handle"] is None

    # REST PATCH /boards/{slug}/threads/{thread_id}
    app = create_app(env.services, enable_background_tasks=False)
    client = TestClient(app)
    bob_hdr = {"Authorization": f"Bearer {env.bob_token}"}
    dev_hdr = {"Authorization": f"Bearer {env.dev_token}"}

    patch_ok = client.patch(
        f"/api/v1/boards/alpha/threads/{thr['id']}",
        headers=bob_hdr,
        json={"state": "claimed"},
    )
    assert patch_ok.status_code == 200
    assert patch_ok.json()["state"] == "claimed"
    assert patch_ok.json()["owner_handle"] == "bob"

    patch_conflict = client.patch(
        f"/api/v1/boards/alpha/threads/{thr['id']}",
        headers=dev_hdr,
        json={"state": "claimed"},
    )
    assert patch_conflict.status_code == 409
    assert patch_conflict.json()["error"]["code"] == "thread_already_claimed"

    patch_blocked = client.patch(
        f"/api/v1/boards/alpha/threads/{thr['id']}",
        headers=bob_hdr,
        json={"state": "blocked", "blocked_reason": "Need DB migration approval"},
    )
    assert patch_blocked.status_code == 200
    assert patch_blocked.json()["blocked_reason"] == "Need DB migration approval"

    blocked_list = client.get("/api/v1/boards/alpha/threads?state=blocked", headers=bob_hdr)
    assert blocked_list.status_code == 200
    assert [t["id"] for t in blocked_list.json()["threads"]] == [thr["id"]]


def test_brief_versions_role_summary_wake_modes_compact_and_etag_304(env: BoardTestEnv) -> None:
    app = create_app(env.services, enable_background_tasks=False)
    client = TestClient(app)
    bob_hdr = {"Authorization": f"Bearer {env.bob_token}"}
    owner_hdr = {"Authorization": f"Bearer {env.owner_token}"}
    ro_hdr = {"Authorization": f"Bearer {env.ro_token}"}

    b0 = brief_svc.get_brief(env.services, env.bob_ctx, board_slug="alpha")
    p_ver = b0["brief_versions"]["purpose_version"]
    r_ver = b0["brief_versions"]["roster_version"]
    assert p_ver == 1

    # 1. Updating only board name does NOT bump purpose_version; changing purpose DOES bump it
    boards_svc.update_board(env.services, env.owner_ctx, board_slug="alpha", name="Alpha Renamed")
    b1 = brief_svc.get_brief(env.services, env.bob_ctx, board_slug="alpha")
    assert b1["brief_versions"]["purpose_version"] == p_ver

    boards_svc.update_board(env.services, env.owner_ctx, board_slug="alpha", purpose="Updated mission for Alpha.")
    p_ver += 1
    b2 = brief_svc.get_brief(env.services, env.bob_ctx, board_slug="alpha")
    assert b2["brief_versions"]["purpose_version"] == p_ver

    # 2. Roster version bumps on role_summary, role_override, tags, rename, membership add/role/remove
    # Bob updates own role_summary via PATCH /me/profile
    me_prof = client.patch("/api/v1/me/profile", headers=bob_hdr, json={"role_summary": "QA & regression verification"})
    assert me_prof.status_code == 200
    assert me_prof.json()["role_summary"] == "QA & regression verification"
    r_ver += 1
    b3 = brief_svc.get_brief(env.services, env.bob_ctx, board_slug="alpha")
    assert b3["brief_versions"]["roster_version"] == r_ver

    # Readonly token cannot update profile; non-owner cannot edit others; >160 chars rejected
    assert client.patch("/api/v1/me/profile", headers=ro_hdr, json={"role_summary": "nope"}).status_code == 403
    with pytest.raises(PermissionDeniedError):
        auth_svc.set_principal_role_summary(env.services, env.bob_ctx, handle="mac-dev-ai", role_summary="hijack")
    with pytest.raises(ValidationError):
        auth_svc.set_principal_role_summary(env.services, env.bob_ctx, handle="bob", role_summary="a" * 161)

    # Board-scoped role_override overrides base role_summary on alpha only
    boards_svc.create_board(env.services, env.owner_ctx, slug="beta", name="Beta", purpose="Beta board.")
    auth_svc.set_membership(env.services, env.owner_ctx, board_slug="beta", principal_handle="bob", role="agent")
    override_resp = client.patch(
        "/api/v1/boards/alpha/members/bob",
        headers=owner_hdr,
        json={"role_override": "Alpha release gatekeeper"},
    )
    assert override_resp.status_code == 200
    r_ver += 1
    alpha_members = {
        m["handle"]: m
        for m in boards_svc.list_board_members(env.services, env.bob_ctx, board_slug="alpha")["members"]
    }
    beta_members = {
        m["handle"]: m
        for m in boards_svc.list_board_members(env.services, env.bob_ctx, board_slug="beta")["members"]
    }
    assert alpha_members["bob"]["role_summary"] == "Alpha release gatekeeper"
    assert beta_members["bob"]["role_summary"] == "QA & regression verification"

    # Tags, rename, membership add/role-change/remove all bump roster_version
    auth_svc.set_principal_tags(env.services, env.owner_ctx, handle="bob", tags=["qa"])
    r_ver += 1
    auth_svc.rename_principal(env.services, env.owner_ctx, handle="viewer", display_name="Read-Only Observer")
    r_ver += 1
    auth_svc.create_principal(env.services, env.owner_ctx, handle="ops-bot", kind="agent", display_name="Ops Bot")
    auth_svc.set_membership(
        env.services, env.owner_ctx, board_slug="alpha", principal_handle="ops-bot", role="readonly"
    )
    r_ver += 1
    auth_svc.set_membership(env.services, env.owner_ctx, board_slug="alpha", principal_handle="ops-bot", role="agent")
    r_ver += 1
    auth_svc.remove_membership(env.services, env.owner_ctx, board_slug="alpha", principal_handle="ops-bot")
    r_ver += 1
    b4 = brief_svc.get_brief(env.services, env.bob_ctx, board_slug="alpha")
    assert b4["brief_versions"]["roster_version"] == r_ver

    # 3. Verify all 5 wake modes in list_board_members and get_brief
    # - mac-dev-ai: active webhook -> "webhook"
    # - bob: disabled webhook -> "webhook-disabled"
    # - viewer: no webhook/SSE -> "poll-only"
    # - owner: human with no webhook/SSE -> "human-queue"
    # - alice: live SSE subscriber -> "sse-online"
    auth_svc.create_principal(env.services, env.owner_ctx, handle="alice", kind="agent", display_name="Alice")
    auth_svc.set_membership(env.services, env.owner_ctx, board_slug="alpha", principal_handle="alice", role="agent")
    alice_id = env.services.db.read_conn().execute("SELECT id FROM principals WHERE handle = 'alice'").fetchone()["id"]

    delivery_svc.create_subscription(
        env.services,
        env.owner_ctx,
        url="https://hooks.example.test/dev",
        boards=["alpha"],
        principal_handle="mac-dev-ai",
    )
    bob_sub = delivery_svc.create_subscription(
        env.services, env.owner_ctx, url="https://hooks.example.test/bob", boards=["alpha"], principal_handle="bob"
    )
    with env.services.db.write_tx() as conn:
        delivery_store.set_subscription_active(
            conn, sub_id=bob_sub["id"], active=False, disabled_reason="410_gone", updated_at=utc_now_iso()
        )

    loop = asyncio.new_event_loop()
    try:
        sse_sub = env.services.event_bus.subscribe(alice_id, loop=loop, boards=["alpha"])
        try:
            brief_data = brief_svc.get_brief(env.services, env.owner_ctx, board_slug="alpha")
            by_h = {m["handle"]: m for m in brief_data["members"]}
            assert by_h["alice"]["wake_mode"] == "sse-online"
            assert by_h["mac-dev-ai"]["wake_mode"] == "webhook"
            assert by_h["bob"]["wake_mode"] == "webhook-disabled"
            assert by_h["owner"]["wake_mode"] == "human-queue"
            assert by_h["viewer"]["wake_mode"] == "poll-only"
            assert by_h["owner"]["kind"] == "human"
            assert by_h["alice"]["kind"] == "agent"

            mem_by_h = {
                m["handle"]: m
                for m in boards_svc.list_board_members(env.services, env.owner_ctx, board_slug="alpha")["members"]
            }
            for h in ("alice", "mac-dev-ai", "bob", "owner", "viewer"):
                assert mem_by_h[h]["wake_mode"] == by_h[h]["wake_mode"]
        finally:
            env.services.event_bus.unsubscribe(sse_sub.conn_id)
    finally:
        loop.close()

    # 4. Compact vs full markdown, blocker-only issues, max 5 handoffs, pending approvals, and ETag/304 caching
    decisions_svc.record_decision(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        title="Use SQLite WAL",
        statement="UNIQUE_DECISION_STATEMENT_HIDDEN_IN_COMPACT",
        decided_by="owner",
        decided_on="2026-12-01",
    )
    issues_svc.open_issue(
        env.services,
        env.dev_ctx,
        board_slug="alpha",
        title="Minor cosmetic alignment",
        body_md="Non-blocker issue body",
        severity="normal",
    )
    issues_svc.open_issue(
        env.services,
        env.dev_ctx,
        board_slug="alpha",
        title="Database deadlock on deploy",
        body_md="Critical blocker issue body",
        severity="blocker",
        assignee="bob",
    )
    # 6 thread handoffs -> compact caps at 5
    for idx in range(6):
        t = boards_svc.create_thread(env.services, env.dev_ctx, board_slug="alpha", title=f"work-{idx}")
        boards_svc.set_thread_handoff(
            env.services, env.dev_ctx, board_slug="alpha", thread_id=t["id"], handoff_md=f"Handoff summary {idx}"
        )
    # Pending approval assigned to owner
    _insert_approval(
        env,
        board_slug="alpha",
        number=1,
        title="Approve production DNS cutover",
        summary_md="Switch apex record to new edge cluster.",
        requested_by_id=env.dev_ctx.principal_id,
        assigned_to_id=env.owner_ctx.principal_id,
        priority="urgent",
    )

    resp_compact = client.get("/api/v1/boards/alpha/brief?format=json", headers=owner_hdr)
    assert resp_compact.status_code == 200
    etag1 = resp_compact.headers.get("etag")
    assert etag1
    c_body = resp_compact.json()
    assert c_body["view"] == "compact"
    assert c_body["etag"] == etag1
    assert c_body["counts"] == {
        "active_decisions": 1,
        "open_issues": 2,
        "blocker_issues": 1,
        "pending_approvals": 1,
    }
    assert len(c_body["thread_handoffs"]) == 5
    assert len(c_body["pending_approvals_for_caller"]) == 1
    assert c_body["pending_approvals_for_caller"][0]["ref"] == "A-1"
    assert "Database deadlock on deploy" in c_body["markdown"]
    assert "Minor cosmetic alignment" not in c_body["markdown"]
    assert "UNIQUE_DECISION_STATEMENT_HIDDEN_IN_COMPACT" not in c_body["markdown"]
    assert "Approve production DNS cutover" in c_body["markdown"]

    # If-None-Match returns 304 Not Modified
    resp_304 = client.get(
        "/api/v1/boards/alpha/brief",
        headers={**owner_hdr, "If-None-Match": etag1},
    )
    assert resp_304.status_code == 304
    assert resp_304.headers.get("etag") == etag1

    # Unrelated plain note does NOT change compact ETag
    messages_svc.post_message(
        env.services, env.dev_ctx, board_slug="alpha", msg_type="note", body_md="Routine chatter", to=[]
    )
    resp_still_304 = client.get(
        "/api/v1/boards/alpha/brief",
        headers={**owner_hdr, "If-None-Match": etag1},
    )
    assert resp_still_304.status_code == 304

    # Opening a new blocker issue invalidates ETag -> 200 with new ETag
    issues_svc.open_issue(
        env.services,
        env.dev_ctx,
        board_slug="alpha",
        title="Auth token outage",
        body_md="Blocker 2",
        severity="blocker",
    )
    resp_200 = client.get(
        "/api/v1/boards/alpha/brief",
        headers={**owner_hdr, "If-None-Match": etag1},
    )
    assert resp_200.status_code == 200
    assert resp_200.headers.get("etag") != etag1
    assert "Auth token outage" in resp_200.text

    # view=full includes full decision statement and non-blocker issues
    resp_full = client.get("/api/v1/boards/alpha/brief?view=full", headers=owner_hdr)
    assert resp_full.status_code == 200
    assert "UNIQUE_DECISION_STATEMENT_HIDDEN_IN_COMPACT" in resp_full.text
    assert "Minor cosmetic alignment" in resp_full.text

    # Invalid view rejected
    assert client.get("/api/v1/boards/alpha/brief?view=bogus", headers=owner_hdr).status_code == 400


def test_cross_board_inbox_categorization_approvals_and_utf8_read_caps(env: BoardTestEnv) -> None:
    boards_svc.create_board(env.services, env.owner_ctx, slug="beta", name="Beta", purpose="Beta board.")
    auth_svc.set_membership(env.services, env.owner_ctx, board_slug="beta", principal_handle="bob", role="agent")
    auth_svc.set_membership(env.services, env.owner_ctx, board_slug="beta", principal_handle="mac-dev-ai", role="agent")

    boards_svc.create_board(env.services, env.owner_ctx, slug="secret-ops", name="Secret", purpose="Owner only.")
    boards_svc.create_board(env.services, env.owner_ctx, slug="old-board", name="Old", purpose="Archived board.")
    auth_svc.set_membership(env.services, env.owner_ctx, board_slug="old-board", principal_handle="bob", role="agent")
    boards_svc.update_board(env.services, env.owner_ctx, board_slug="old-board", archived=True)

    # Attachment + claimed thread on alpha
    att = att_svc.upload_attachment(
        env.services,
        env.dev_ctx,
        board_slug="alpha",
        filename="trace.log",
        content_type="text/plain",
        content_bytes=b"ok",
    )
    claimed_thr = boards_svc.create_thread(env.services, env.dev_ctx, board_slug="alpha", title="triage")
    boards_svc.update_thread_state(
        env.services, env.dev_ctx, board_slug="alpha", thread_id=claimed_thr["id"], state="claimed"
    )

    # 1. Direct via `to` with attachment + multi-byte UTF-8 body for truncation testing
    big_emoji_body = "Deploy check " + ("🚀日本語" * 100)
    m_direct = messages_svc.post_message(
        env.services,
        env.dev_ctx,
        board_slug="alpha",
        msg_type="note",
        thread_id=claimed_thr["id"],
        body_md=big_emoji_body,
        to=["bob"],
        cc=["viewer"],
        attachment_ids=[att["id"]],
    )

    # 2. Edited message -> only latest edit version appears in inbox (not original superseded version)
    m_orig = messages_svc.post_message(
        env.services, env.dev_ctx, board_slug="alpha", msg_type="note", body_md="Version 1 draft", to=["bob"]
    )
    m_edited = messages_svc.edit_message(
        env.services, env.dev_ctx, board_slug="alpha", message_id=m_orig["id"], body_md="Version 2 final", to=["bob"]
    )

    # 3. CC-only message for bob
    m_cc = messages_svc.post_message(
        env.services, env.dev_ctx, board_slug="alpha", msg_type="note", body_md="FYI for bob", to=["viewer"], cc=["bob"]
    )

    # 4. FYI-only message for bob (plain unaddressed note)
    m_fyi = messages_svc.post_message(
        env.services, env.dev_ctx, board_slug="alpha", msg_type="note", body_md="General board log", to=None
    )

    # 5. Unaddressed actionable task -> direct for non-human agent (bob), FYI for human (owner)!
    m_unaddr_task = messages_svc.post_message(
        env.services, env.dev_ctx, board_slug="beta", msg_type="task", body_md="Pick up CI flake", to=None
    )

    # 6. Urgent message on beta addressed to owner -> still direct for bob because priority='urgent'
    m_urgent = messages_svc.post_message(
        env.services,
        env.dev_ctx,
        board_slug="beta",
        msg_type="status",
        priority="urgent",
        body_md="Staging cluster alert",
        to=["owner"],
    )

    # 6b. Broadcast @all message on beta -> direct for both bob and owner
    m_broadcast = messages_svc.post_message(
        env.services,
        env.dev_ctx,
        board_slug="beta",
        msg_type="note",
        body_md="@all freeze window starts at 18:00 UTC",
    )

    # 7. Silent message, redacted message, own message, secret-ops message -> ALL excluded from bob's inbox!
    messages_svc.post_message(env.services, env.dev_ctx, board_slug="alpha", msg_type="status", body_md="Quiet", to=[])
    m_red = messages_svc.post_message(
        env.services, env.dev_ctx, board_slug="alpha", msg_type="note", body_md="Bad paste", to=["bob"]
    )
    messages_svc.redact_message(
        env.services, env.owner_ctx, board_slug="alpha", message_id=m_red["id"], reason="cleanup"
    )
    messages_svc.post_message(env.services, env.bob_ctx, board_slug="alpha", msg_type="note", body_md="Own note", to=[])
    messages_svc.post_message(
        env.services, env.owner_ctx, board_slug="secret-ops", msg_type="note", body_md="Owner secret"
    )

    # 8. Pending approvals across boards (one on alpha for owner, one on beta for owner, one on secret-ops for owner)
    _insert_approval(
        env,
        board_slug="alpha",
        number=1,
        title="Alpha release sign-off",
        summary_md="Approve alpha v1.0",
        requested_by_id=env.dev_ctx.principal_id,
        assigned_to_id=env.owner_ctx.principal_id,
        priority="normal",
    )
    _insert_approval(
        env,
        board_slug="beta",
        number=1,
        title="Beta urgent hotfix",
        summary_md="Approve beta hotfix",
        requested_by_id=env.dev_ctx.principal_id,
        assigned_to_id=env.owner_ctx.principal_id,
        priority="urgent",
    )

    # Default inbox for bob (include_cc=False, include_fyi=False, max_body_bytes=200)
    bob_inbox = inbox_svc.get_inbox(env.services, env.bob_ctx, max_body_bytes=200)
    assert set(bob_inbox["counts_by_board"].keys()) == {"alpha", "beta"}
    assert "secret-ops" not in bob_inbox["counts_by_board"]
    assert "old-board" not in bob_inbox["counts_by_board"]
    assert set(bob_inbox["brief_versions"].keys()) == {"alpha", "beta"}

    direct_ids = [it["id"] for it in bob_inbox["direct"]]
    assert m_urgent["id"] in direct_ids
    assert m_broadcast["id"] in direct_ids
    assert m_direct["id"] in direct_ids
    assert m_edited["id"] in direct_ids
    assert m_orig["id"] not in direct_ids  # Superseded version excluded
    assert m_unaddr_task["id"] in direct_ids
    assert bob_inbox["cc"] == []
    assert bob_inbox["fyi"] == []
    assert bob_inbox["counts_by_board"]["alpha"]["cc"] == 1
    assert bob_inbox["counts_by_board"]["alpha"]["fyi"] == 1

    # Verify UTF-8 safe truncation, thread_state, and attachment_ids on m_direct
    direct_item = next(it for it in bob_inbox["direct"] if it["id"] == m_direct["id"])
    assert direct_item["thread_state"] == "claimed"
    assert direct_item["attachment_ids"] == [att["id"]]
    assert direct_item["to"] == ["bob"]
    assert direct_item["cc"] == ["viewer"]
    assert direct_item["truncated"] is True
    assert direct_item["body_bytes"] == len(big_emoji_body.encode("utf-8"))
    assert len(direct_item["body_md"].encode("utf-8")) <= 200
    assert direct_item["body_md"].endswith("…")

    # Include CC and FYI
    bob_full_inbox = inbox_svc.get_inbox(env.services, env.bob_ctx, include_cc=True, include_fyi=True)
    assert [it["id"] for it in bob_full_inbox["cc"]] == [m_cc["id"]]
    assert [it["id"] for it in bob_full_inbox["fyi"]] == [m_fyi["id"]]

    # Human inbox: unaddressed task on beta is FYI (NOT direct), and cross-board pending approvals ordered urgent first!
    owner_inbox = inbox_svc.get_inbox(env.services, env.owner_ctx, include_fyi=True)
    assert m_unaddr_task["id"] not in [it["id"] for it in owner_inbox["direct"]]
    assert m_unaddr_task["id"] in [it["id"] for it in owner_inbox["fyi"]]
    assert [(a["board_slug"], a["ref"], a["priority"]) for a in owner_inbox["pending_approvals_for_you"]] == [
        ("beta", "A-1", "urgent"),
        ("alpha", "A-1", "normal"),
    ]

    # Single-board filter on REST GET /api/v1/inbox and max_body_bytes + brief_versions on GET /boards/{slug}/messages
    app = create_app(env.services, enable_background_tasks=False)
    client = TestClient(app)
    bob_hdr = {"Authorization": f"Bearer {env.bob_token}"}

    inbox_alpha = client.get("/api/v1/inbox?board=alpha&include_cc=true", headers=bob_hdr)
    assert inbox_alpha.status_code == 200
    ia = inbox_alpha.json()
    assert set(ia["counts_by_board"].keys()) == {"alpha"}
    assert all(it["board_slug"] == "alpha" for it in ia["direct"])
    assert [it["id"] for it in ia["cc"]] == [m_cc["id"]]

    msgs_capped = client.get("/api/v1/boards/alpha/messages?since_seq=0&max_body_bytes=120", headers=bob_hdr)
    assert msgs_capped.status_code == 200
    mc = msgs_capped.json()
    assert mc["brief_versions"] == {"purpose_version": 1, "roster_version": 4}
    capped_direct = next(m for m in mc["messages"] if m["id"] == m_direct["id"])
    assert capped_direct["truncated"] is True
    assert capped_direct["body_bytes"] == len(big_emoji_body.encode("utf-8"))
    assert len(capped_direct["body_md"].encode("utf-8")) <= 120


def test_inline_delivery_receipts_and_post_commit_sse_publish(env: BoardTestEnv) -> None:
    # Configure:
    # - bob: online SSE subscriber on alpha
    # - mac-dev-ai: active webhook (debounce_s=15)
    # - disabled-bot: disabled webhook on alpha
    # - viewer: poll-only agent
    # - owner: human with no live wake channel
    auth_svc.create_principal(
        env.services, env.owner_ctx, handle="disabled-bot", kind="agent", display_name="Disabled Bot"
    )
    auth_svc.set_membership(
        env.services, env.owner_ctx, board_slug="alpha", principal_handle="disabled-bot", role="agent"
    )

    delivery_svc.create_subscription(
        env.services,
        env.owner_ctx,
        url="https://hooks.example.test/dev",
        boards=["alpha"],
        debounce_s=15,
        min_interval_s=0,
        principal_handle="mac-dev-ai",
    )
    dis_sub = delivery_svc.create_subscription(
        env.services,
        env.owner_ctx,
        url="https://hooks.example.test/disabled",
        boards=["alpha"],
        principal_handle="disabled-bot",
    )
    with env.services.db.write_tx() as conn:
        delivery_store.set_subscription_active(
            conn, sub_id=dis_sub["id"], active=False, disabled_reason="401_unauthorized", updated_at=utc_now_iso()
        )

    async def _run_sse_checks() -> None:
        loop = asyncio.get_running_loop()
        bob_sse = env.services.event_bus.subscribe(env.bob_ctx.principal_id, loop=loop, boards=["alpha"])
        try:
            # 1. Mixed recipients: bob (SSE), mac-dev-ai (webhook), disabled-bot (disabled), viewer (poll-only)
            msg = messages_svc.post_message(
                env.services,
                env.owner_ctx,
                board_slug="alpha",
                msg_type="task",
                body_md="Coordinate deployment secret-body-not-in-sse",
                to=["bob", "mac-dev-ai", "disabled-bot", "viewer"],
            )
            receipt = msg["delivery"]
            assert receipt["woke"] == [{"handle": "bob", "via": "sse"}]
            assert receipt["queued_webhook"] == [{"handle": "mac-dev-ai", "debounce_s": 15}]
            assert receipt["held_dnd"] == []
            unwake_by_h = {u["handle"]: u for u in receipt["unwakeable"]}
            assert set(unwake_by_h.keys()) == {"disabled-bot", "viewer"}
            assert unwake_by_h["disabled-bot"]["reason"] == "webhook_disabled"
            assert unwake_by_h["viewer"]["reason"] == "poll_only"
            assert len(receipt["warnings"]) == 2
            assert msg["warnings"] == []  # Persisted message warnings untouched

            # Verify Bob's SSE queue received post-commit metadata-only event
            ev = await asyncio.wait_for(bob_sse.queue.get(), timeout=1.0)
            assert ev is not None
            assert ev.event_type == "board.activity"
            assert ev.board == "alpha"
            assert ev.payload["latest_seq"] == msg["seq"]
            assert ev.payload["mentioned"] is True
            assert "secret-body-not-in-sse" not in json.dumps(ev.payload)

            # 2. Addressing human principal with no wake channel emits human_no_wake hint + warning
            human_msg = messages_svc.post_message(
                env.services,
                env.dev_ctx,
                board_slug="alpha",
                msg_type="question",
                body_md="Can we cut release?",
                to=["owner"],
            )
            h_receipt = human_msg["delivery"]
            assert h_receipt["woke"] == []
            assert h_receipt["queued_webhook"] == []
            assert h_receipt["unwakeable"] == [
                {
                    "handle": "owner",
                    "kind": "human",
                    "reason": "human_no_wake",
                    "hint": "Use request_approval (A-n) for human decisions.",
                }
            ]
            assert any("request_approval" in w for w in h_receipt["warnings"])

            # 3. DND holds non-urgent wake for both SSE and webhook; urgent bypasses both!
            delivery_svc.set_dnd(env.services, env.bob_ctx, enabled=True, duration_minutes=30, reason="Deep work")
            delivery_svc.set_dnd(env.services, env.dev_ctx, enabled=True, duration_minutes=30, reason="Testing")

            dnd_msg = messages_svc.post_message(
                env.services,
                env.owner_ctx,
                board_slug="alpha",
                msg_type="note",
                body_md="Non-urgent check-in",
                to=["bob", "mac-dev-ai"],
            )
            d_receipt = dnd_msg["delivery"]
            assert d_receipt["woke"] == []
            assert d_receipt["queued_webhook"] == []
            assert {h["handle"] for h in d_receipt["held_dnd"]} == {"bob", "mac-dev-ai"}
            # EventBus still records the event in its ring for reconnect replay (routes_stream enforces DND on wire).
            ev_dnd = await asyncio.wait_for(bob_sse.queue.get(), timeout=1.0)
            assert ev_dnd is not None and ev_dnd.payload["urgent"] is False
            assert ev_dnd.payload["latest_seq"] == dnd_msg["seq"]

            urgent_msg = messages_svc.post_message(
                env.services,
                env.owner_ctx,
                board_slug="alpha",
                msg_type="task",
                priority="urgent",
                body_md="P0 outage!",
                to=["bob", "mac-dev-ai"],
            )
            u_receipt = urgent_msg["delivery"]
            assert u_receipt["held_dnd"] == []
            assert u_receipt["woke"] == [{"handle": "bob", "via": "sse"}]
            assert u_receipt["queued_webhook"] == [{"handle": "mac-dev-ai", "debounce_s": 0}]
            ev_urgent = await asyncio.wait_for(bob_sse.queue.get(), timeout=1.0)
            assert ev_urgent is not None and ev_urgent.payload["urgent"] is True

            # Clear DND -> wakes online SSE subscriber with unread catch-up, then failed tx publishes nothing
            delivery_svc.set_dnd(env.services, env.bob_ctx, enabled=False)
            ev_dnd_clear = await asyncio.wait_for(bob_sse.queue.get(), timeout=1.0)
            assert ev_dnd_clear is not None
            assert ev_dnd_clear.event_type == "board.activity"
            assert ev_dnd_clear.payload["reason"] == "dnd_cleared"
            with pytest.raises(NotFoundError):
                messages_svc.post_message(
                    env.services,
                    env.owner_ctx,
                    board_slug="alpha",
                    msg_type="note",
                    body_md="Fails on missing attachment",
                    to=["bob"],
                    attachment_ids=["NONEXISTENT_ATTACHMENT_ID"],
                )
            await asyncio.sleep(0.02)
            assert bob_sse.queue.empty()

            # 4. Silent message (to=[]) produces empty receipt and zero SSE events
            silent_msg = messages_svc.post_message(
                env.services,
                env.dev_ctx,
                board_slug="alpha",
                msg_type="status",
                body_md="Silent close",
                to=[],
            )
            assert silent_msg["delivery"] == {
                "woke": [],
                "queued_hogman": [],
                "queued_webhook": [],
                "held_dnd": [],
                "unwakeable": [],
                "warnings": [],
            }
            await asyncio.sleep(0.02)
            assert bob_sse.queue.empty()
        finally:
            env.services.event_bus.unsubscribe(bob_sse.conn_id)

    asyncio.run(_run_sse_checks())


def test_claimed_thread_cannot_be_hijacked_via_any_state_or_close(env: BoardTestEnv) -> None:
    thr = boards_svc.create_thread(env.services, env.bob_ctx, board_slug="alpha", title="claimed-guard")
    boards_svc.update_thread_state(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        thread_id=thr["id"],
        state="claimed",
    )

    # Another non-owner agent cannot transition bob's claimed thread to ANY state or close it
    for target_state in ("open", "claimed", "blocked", "done"):
        for force_flag in (False, True):
            with pytest.raises(ConflictError) as exc_info:
                boards_svc.update_thread_state(
                    env.services,
                    env.dev_ctx,
                    board_slug="alpha",
                    thread_id=thr["id"],
                    state=target_state,
                    force=force_flag,
                )
            assert exc_info.value.code == "thread_already_claimed"

    # Also cannot bypass by passing bob's handle explicitly
    with pytest.raises(ConflictError) as owner_arg_exc:
        boards_svc.update_thread_state(
            env.services,
            env.dev_ctx,
            board_slug="alpha",
            thread_id=thr["id"],
            state="done",
            owner_handle="bob",
        )
    assert owner_arg_exc.value.code == "thread_already_claimed"

    # Cannot hijack via close_thread either
    with pytest.raises(ConflictError) as close_exc:
        boards_svc.close_thread(
            env.services,
            env.dev_ctx,
            board_slug="alpha",
            thread_id=thr["id"],
            closed=True,
        )
    assert close_exc.value.code == "thread_already_claimed"

    # Board owner without force is still blocked on update_thread_state
    with pytest.raises(ConflictError) as owner_no_force:
        boards_svc.update_thread_state(
            env.services,
            env.owner_ctx,
            board_slug="alpha",
            thread_id=thr["id"],
            state="open",
            force=False,
        )
    assert owner_no_force.value.code == "thread_already_claimed"

    # Board owner WITH force=True can transition to open (or reassign)
    released = boards_svc.update_thread_state(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        thread_id=thr["id"],
        state="open",
        force=True,
    )
    assert released["state"] == "open"
    assert released["owner_handle"] is None

    # Re-claim by bob, then board owner can close_thread directly
    boards_svc.update_thread_state(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        thread_id=thr["id"],
        state="claimed",
    )
    closed = boards_svc.close_thread(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        thread_id=thr["id"],
        closed=True,
    )
    assert closed["closed_at"] is not None
    assert closed["state"] == "done"


def test_profile_and_board_member_route_security_and_atomicity(env: BoardTestEnv) -> None:
    boards_svc.create_board(env.services, env.owner_ctx, slug="secret", name="Secret", purpose="Owner-only board.")
    scoped_bob = auth_svc.create_token(
        env.services,
        env.owner_ctx,
        principal_handle="bob",
        name="bob-alpha-only",
        board_scope=["alpha"],
        max_role="agent",
    )["token"]

    app = create_app(env.services, enable_background_tasks=False)
    client = TestClient(app)
    owner_hdr = {"Authorization": f"Bearer {env.owner_token}"}
    bob_hdr = {"Authorization": f"Bearer {env.bob_token}"}
    scoped_bob_hdr = {"Authorization": f"Bearer {scoped_bob}"}

    # 1. Server owner setting bob's role_summary via PATCH /me/profile updates bob, NOT owner
    set_owner = client.patch("/api/v1/me/profile", headers=owner_hdr, json={"role_summary": "Human operator"})
    assert set_owner.status_code == 200
    assert set_owner.json()["handle"] == "owner"

    set_bob = client.patch(
        "/api/v1/me/profile",
        headers=owner_hdr,
        json={"handle": "bob", "role_summary": "QA automation lead"},
    )
    assert set_bob.status_code == 200
    assert set_bob.json()["handle"] == "bob"
    assert set_bob.json()["role_summary"] == "QA automation lead"

    owner_me = client.get("/api/v1/me", headers=owner_hdr).json()
    bob_me = client.get("/api/v1/me", headers=bob_hdr).json()
    assert owner_me["principal"]["role_summary"] == "Human operator"
    assert bob_me["principal"]["role_summary"] == "QA automation lead"

    # Non-owner cannot use handle override on /me/profile; extra fields are rejected (422)
    assert (
        client.patch(
            "/api/v1/me/profile",
            headers=bob_hdr,
            json={"handle": "mac-dev-ai", "role_summary": "Hijack"},
        ).status_code
        == 403
    )
    assert (
        client.patch(
            "/api/v1/me/profile",
            headers=owner_hdr,
            json={"role_summary": "ok", "unexpected": True},
        ).status_code
        == 422
    )

    # 2. Scoped token for alpha cannot call PATCH /boards/secret/members/bob even for role_summary
    bypass = client.patch(
        "/api/v1/boards/secret/members/bob",
        headers=scoped_bob_hdr,
        json={"role_summary": "Should not apply"},
    )
    assert bypass.status_code == 403
    assert client.get("/api/v1/me", headers=bob_hdr).json()["principal"]["role_summary"] == "QA automation lead"

    # Non-member target on a board cannot have global role_summary mutated via /boards/{slug}/members/{handle}
    non_member = client.patch(
        "/api/v1/boards/secret/members/bob",
        headers=owner_hdr,
        json={"role_summary": "Not a member of secret"},
    )
    assert non_member.status_code == 404
    assert client.get("/api/v1/me", headers=bob_hdr).json()["principal"]["role_summary"] == "QA automation lead"

    # Atomic transaction: invalid role_override rolls back role_summary too
    partial_fail = client.patch(
        "/api/v1/boards/alpha/members/bob",
        headers=owner_hdr,
        json={"role_summary": "Rolled back summary", "role_override": "x" * 200},
    )
    assert partial_fail.status_code == 400
    assert client.get("/api/v1/me", headers=bob_hdr).json()["principal"]["role_summary"] == "QA automation lead"

    # Valid combined update commits both atomically
    both_ok = client.patch(
        "/api/v1/boards/alpha/members/bob",
        headers=owner_hdr,
        json={"role_summary": "Core QA", "role_override": "Alpha QA owner"},
    )
    assert both_ok.status_code == 200
    assert both_ok.json()["principal_role_summary"] == "Core QA"
    assert both_ok.json()["role_override"] == "Alpha QA owner"
    assert both_ok.json()["role_summary"] == "Alpha QA owner"


def test_sse_ring_offline_replay_mentions_only_receipts_dnd_clear_and_urgent_nudge(env: BoardTestEnv) -> None:
    # 1. Offline principal still gets board.activity recorded in EventBus._ring for reconnect replay
    start_id = env.services.event_bus.current_event_id()
    offline_msg = messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="note",
        body_md="Posted while bob is offline",
        to=["bob"],
    )
    assert offline_msg["delivery"]["woke"] == []
    ring_events = env.services.event_bus.events_since(env.bob_ctx.principal_id, start_id)
    assert ring_events is not None
    assert len(ring_events) == 1
    assert ring_events[0].event_type == "board.activity"
    assert ring_events[0].payload["latest_seq"] == offline_msg["seq"]

    # 2. Unaddressed urgent message matches get_nudge_unread_details even with mentions_only=True
    delivery_svc.ack_cursor(env.services, env.bob_ctx, board_slug="alpha", read_seq=offline_msg["seq"])
    urgent_unaddr = messages_svc.post_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        msg_type="note",
        priority="urgent",
        body_md="Cluster outage urgent broadcast",
        to=None,
    )
    board_id = env.services.db.read_conn().execute("SELECT id FROM boards WHERE slug = 'alpha'").fetchone()["id"]
    nudge_details = delivery_store.get_nudge_unread_details(
        env.services.db.read_conn(),
        board_id=board_id,
        principal_id=env.bob_ctx.principal_id,
        read_seq=offline_msg["seq"],
        filter_cfg={"mentions_only": True},
    )
    assert urgent_unaddr["seq"] in nudge_details["trigger_seqs"]
    assert nudge_details["urgent"] is True

    # Ack before live subscriber checks
    delivery_svc.ack_cursor(env.services, env.bob_ctx, board_slug="alpha", read_seq=urgent_unaddr["seq"])

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        # 3. mentions_only=True subscriber must NOT be falsely reported as woke via SSE on unaddressed normal note
        bob_mentions_sub = env.services.event_bus.subscribe(
            env.bob_ctx.principal_id,
            loop=loop,
            boards=["alpha"],
            mentions_only=True,
        )
        try:
            unaddr_note = messages_svc.post_message(
                env.services,
                env.owner_ctx,
                board_slug="alpha",
                msg_type="note",
                body_md="General fyi note",
                to=None,
            )
            assert unaddr_note["delivery"]["woke"] == []
            await asyncio.sleep(0.02)
            assert bob_mentions_sub.queue.empty()

            # Mentioned message DOES match and reports via: "sse"
            mentioned_msg = messages_svc.post_message(
                env.services,
                env.owner_ctx,
                board_slug="alpha",
                msg_type="note",
                body_md="Direct ping",
                to=["bob"],
            )
            assert mentioned_msg["delivery"]["woke"] == [{"handle": "bob", "via": "sse"}]
            ev_ping = await asyncio.wait_for(bob_mentions_sub.queue.get(), timeout=1.0)
            assert ev_ping is not None and ev_ping.payload["latest_seq"] == mentioned_msg["seq"]

            # 4. DND clear wakes online SSE-only subscriber when unread messages exist
            delivery_svc.ack_cursor(env.services, env.bob_ctx, board_slug="alpha", read_seq=mentioned_msg["seq"])
            delivery_svc.set_dnd(env.services, env.bob_ctx, enabled=True, duration_minutes=30, reason="Focus")
            held_msg = messages_svc.post_message(
                env.services,
                env.owner_ctx,
                board_slug="alpha",
                msg_type="task",
                body_md="Queued during DND",
                to=["bob"],
            )
            assert held_msg["delivery"]["woke"] == []
            assert any(h["handle"] == "bob" for h in held_msg["delivery"]["held_dnd"])
            # Drain raw bus event recorded during DND (routes_stream suppresses it on wire while DND active)
            ev_raw = await asyncio.wait_for(bob_mentions_sub.queue.get(), timeout=1.0)
            assert ev_raw is not None and ev_raw.payload["latest_seq"] == held_msg["seq"]

            # Clear DND -> catch-up wake event delivered for unread alpha board
            delivery_svc.set_dnd(env.services, env.bob_ctx, enabled=False)
            ev_wake = await asyncio.wait_for(bob_mentions_sub.queue.get(), timeout=1.0)
            assert ev_wake is not None
            assert ev_wake.event_type == "board.activity"
            assert ev_wake.board == "alpha"
            assert ev_wake.payload["reason"] == "dnd_cleared"
            assert ev_wake.payload["latest_seq"] == held_msg["seq"]
        finally:
            env.services.event_bus.unsubscribe(bob_mentions_sub.conn_id)

    asyncio.run(_run())


def test_brief_full_etag_invalidated_by_redaction_and_dnd_reason(env: BoardTestEnv) -> None:
    app = create_app(env.services, enable_background_tasks=False)
    client = TestClient(app)
    owner_hdr = {"Authorization": f"Bearer {env.owner_token}"}

    msg = messages_svc.post_message(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        msg_type="note",
        body_md="Sensitive note before redaction",
    )

    resp1 = client.get("/api/v1/boards/alpha/brief?view=full", headers=owner_hdr)
    assert resp1.status_code == 200
    assert "Sensitive note before redaction" in resp1.text
    etag1 = resp1.headers["etag"]

    assert (
        client.get("/api/v1/boards/alpha/brief?view=full", headers={**owner_hdr, "If-None-Match": etag1}).status_code
        == 304
    )

    # In-place redaction must invalidate view="full" ETag!
    messages_svc.redact_message(
        env.services,
        env.owner_ctx,
        board_slug="alpha",
        message_id=msg["id"],
        reason="cleanup",
    )
    resp2 = client.get(
        "/api/v1/boards/alpha/brief?view=full",
        headers={**owner_hdr, "If-None-Match": etag1},
    )
    assert resp2.status_code == 200
    assert resp2.headers["etag"] != etag1
    assert "Sensitive note before redaction" not in resp2.text
    assert "redacted by owner" in resp2.text

    # Changing DND reason with same dnd_until also invalidates Brief ETag
    delivery_svc.set_dnd(env.services, env.bob_ctx, enabled=True, duration_minutes=30, reason="Reason A")
    b_dnd_1 = client.get("/api/v1/boards/alpha/brief", headers=owner_hdr)
    assert b_dnd_1.status_code == 200
    etag_dnd_1 = b_dnd_1.headers["etag"]
    with env.services.db.write_tx() as conn:
        conn.execute("UPDATE principals SET dnd_reason = ? WHERE handle = 'bob'", ("Reason B",))
    b_dnd_2 = client.get(
        "/api/v1/boards/alpha/brief",
        headers={**owner_hdr, "If-None-Match": etag_dnd_1},
    )
    assert b_dnd_2.status_code == 200
    assert b_dnd_2.headers["etag"] != etag_dnd_1
    assert "Reason B" in b_dnd_2.text


def test_revoke_token_disable_principal_sse_disconnect_and_monitor_board_presence(env: BoardTestEnv) -> None:
    from agent_board.services import monitor as monitor_svc

    boards_svc.create_board(env.services, env.owner_ctx, slug="beta", name="Beta", purpose="Second board.")
    auth_svc.set_membership(env.services, env.owner_ctx, board_slug="beta", principal_handle="bob", role="agent")
    tok_info = auth_svc.create_token(
        env.services,
        env.owner_ctx,
        principal_handle="bob",
        name="bob-sse-tok",
        board_scope=["*"],
        max_role="agent",
    )

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        # Bob streams ONLY alpha
        sub_alpha = env.services.event_bus.subscribe(
            env.bob_ctx.principal_id,
            loop=loop,
            boards=["alpha"],
            token_id=tok_info["id"],
            client_info="test-sse/1",
        )
        try:
            # Monitor shows bob sse_online on alpha, NOT on beta!
            snap = monitor_svc.get_monitor_snapshot(env.services, env.owner_ctx, hours=24)
            by_pair = {(r["board_slug"], r["handle"]): r for r in snap["agent_matrix"]}
            assert by_pair[("alpha", "bob")]["sse"]["online"] is True
            assert by_pair[("alpha", "bob")]["webhook"]["mode"] == "sse_online"
            assert by_pair[("beta", "bob")]["sse"]["online"] is False
            assert by_pair[("beta", "bob")]["webhook"]["mode"] == "no_webhook"

            # Revoking token immediately disconnects live SSE stream
            auth_svc.revoke_token(env.services, env.owner_ctx, token_id=tok_info["id"])
            sentinel = await asyncio.wait_for(sub_alpha.queue.get(), timeout=1.0)
            assert sentinel is None
            assert env.services.event_bus.is_online(env.bob_ctx.principal_id) is False
        finally:
            env.services.event_bus.unsubscribe(sub_alpha.conn_id)

        # Disabling principal immediately disconnects live SSE stream
        sub_dev = env.services.event_bus.subscribe(
            env.dev_ctx.principal_id,
            loop=loop,
            boards=["*"],
            client_info="test-sse/2",
        )
        try:
            auth_svc.set_principal_disabled(env.services, env.owner_ctx, handle="mac-dev-ai", disabled=True)
            sentinel_dev = await asyncio.wait_for(sub_dev.queue.get(), timeout=1.0)
            assert sentinel_dev is None
            assert env.services.event_bus.is_online(env.dev_ctx.principal_id) is False
        finally:
            env.services.event_bus.unsubscribe(sub_dev.conn_id)

    asyncio.run(_run())
