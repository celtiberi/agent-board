"""Unit & Web UI security tests for self-service password rotation and must_change_password."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from agent_board.app import create_app
from agent_board.errors import PermissionDeniedError
from agent_board.services import approvals as approvals_svc
from agent_board.services.auth import (
    admin_set_human_password,
    create_principal,
    set_membership,
    set_must_change_password,
)
from tests.conftest import BoardTestEnv


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m is not None, "Expected csrf_token hidden input in HTML"
    return m.group(1)


def _login_browser(app: object, *, handle: str, password: str) -> tuple[TestClient, str, str]:
    browser = TestClient(app)  # type: ignore[arg-type]
    resp = browser.post(
        "/login",
        data={"handle": handle, "password": password, "totp_code": ""},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    cookie = resp.cookies.get("ab_session")
    assert cookie, "Expected ab_session cookie on login"
    return browser, cookie, resp.headers["location"]


def test_must_change_password_enforcement_and_session_revocation(env: BoardTestEnv) -> None:
    initial_pw = "initial-temp-pass-1234"
    new_pw = "personal-passphrase-" + ("x" * 140)  # 160 chars (>128, verifying no cap <128)
    assert len(new_pw) == 160

    create_principal(
        env.services,
        env.owner_ctx,
        handle="alice",
        kind="human",
        display_name="Alice",
        is_server_owner=False,
        password=initial_pw,
        must_change_password=True,
    )
    set_membership(env.services, env.owner_ctx, board_slug="alpha", principal_handle="alice", role="agent")
    approvals_svc.request_approval(
        env.services,
        env.bob_ctx,
        board_slug="alpha",
        title="Approve release",
        summary_md="Ready to ship",
        assigned_to="alice",
    )

    app = create_app(env.services, enable_background_tasks=False)

    # First login on Browser A redirects directly to /account
    browser_a, sess_a_orig, loc_a = _login_browser(app, handle="alice", password=initial_pw)
    assert loc_a == "/account"

    # Second concurrent Browser B for the same user
    browser_b, sess_b, loc_b = _login_browser(app, handle="alice", password=initial_pw)
    assert loc_b == "/account"
    assert sess_b != sess_a_orig

    # While must_change_password=1, all other Web UI GETs redirect to /account
    for blocked_path in ("/", "/approvals", "/b/alpha", "/search"):
        r = browser_a.get(blocked_path, follow_redirects=False)
        assert r.status_code == 303, f"Expected 303 on {blocked_path}, got {r.status_code}"
        assert r.headers["location"] == "/account"
        assert r.headers.get("cache-control") == "no-store"

    # Account page renders with must-change banner and no-store cache header
    acc = browser_a.get("/account", follow_redirects=False)
    assert acc.status_code == 200
    assert acc.headers.get("cache-control") == "no-store"
    assert "Password change required" in acc.text
    csrf_a = _extract_csrf(acc.text)

    # Web UI mutations outside /account/password & /logout are rejected 403 while must_change_password=1
    mut = browser_a.post(
        "/approvals/alpha/A-1/resolve",
        data={"csrf_token": csrf_a, "option": "approve"},
        follow_redirects=False,
    )
    assert mut.status_code == 403
    assert mut.json()["error"]["code"] == "password_change_required"

    # API reads & writes with ab_session are ALSO rejected 403 while must_change_password=1 (B1 regression)
    api_get = browser_a.get("/api/v1/boards", follow_redirects=False)
    assert api_get.status_code == 403
    assert api_get.json()["error"]["code"] == "password_change_required"

    api_post = browser_a.post(
        "/api/v1/boards/alpha/messages",
        headers={"X-CSRF-Token": csrf_a},
        json={"body_md": "should be blocked before rotation"},
        follow_redirects=False,
    )
    assert api_post.status_code == 403
    assert api_post.json()["error"]["code"] == "password_change_required"

    # Bearer tokens remain unaffected
    tok_get = TestClient(app).get(
        "/api/v1/boards",
        headers={"Authorization": f"Bearer {env.bob_token}"},
    )
    assert tok_get.status_code == 200

    # Rotate password on Browser A using 160-char passphrase
    rot = browser_a.post(
        "/account/password",
        headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        data={
            "csrf_token": csrf_a,
            "current_password": initial_pw,
            "new_password": new_pw,
            "confirm_password": new_pw,
        },
        follow_redirects=False,
    )
    assert rot.status_code == 303
    assert rot.headers["location"].startswith("/approvals?ok=Password+updated")
    assert rot.headers.get("cache-control") == "no-store"
    set_cookie_hdr = rot.headers.get("set-cookie", "")
    assert "ab_session=" in set_cookie_hdr
    assert "HttpOnly" in set_cookie_hdr
    assert "SameSite=strict" in set_cookie_hdr
    assert "Domain=" not in set_cookie_hdr

    sess_a_new = rot.cookies.get("ab_session")
    assert sess_a_new and sess_a_new != sess_a_orig

    # Browser A's rotated session works across Web UI and /api/v1/* once must_change_password is cleared
    approvals_resp = browser_a.get("/approvals", follow_redirects=False)
    assert approvals_resp.status_code == 200
    assert "@alice" in approvals_resp.text
    api_after = browser_a.get("/api/v1/boards", follow_redirects=False)
    assert api_after.status_code == 200

    # Concurrent Browser B is immediately revoked
    r_b = browser_b.get("/approvals", follow_redirects=False)
    assert r_b.status_code == 303
    assert r_b.headers["location"] == "/login"

    # Old Browser A cookie is also revoked (fresh client presenting sess_a_orig)
    stale_client = TestClient(app)
    stale_client.cookies.set("ab_session", sess_a_orig)
    r_stale = stale_client.get("/approvals", follow_redirects=False)
    assert r_stale.status_code == 303
    assert r_stale.headers["location"] == "/login"

    # Old password fails login; new 160-char password succeeds and redirects to /
    anon = TestClient(app)
    bad_login = anon.post(
        "/login",
        data={"handle": "alice", "password": initial_pw, "totp_code": ""},
        follow_redirects=False,
    )
    assert bad_login.status_code == 401
    _browser_c, _sess_c, loc_c = _login_browser(app, handle="alice", password=new_pw)
    assert loc_c == "/"

    # Verify neither old nor new password ever appears in audit_log
    audit_rows = env.services.db.read_conn().execute(
        "SELECT action, target, detail_json FROM audit_log"
    ).fetchall()
    audit_blob = "\n".join(f"{r['action']} {r['target']} {r['detail_json']}" for r in audit_rows)
    assert initial_pw not in audit_blob
    assert new_pw not in audit_blob
    assert any(r["action"] == "auth.password_change" for r in audit_rows)


def test_password_change_same_origin_csrf_and_https_proxy_checks(env: BoardTestEnv) -> None:
    pw1 = "starting-password-9999"
    pw2 = "rotated-password-8888"
    create_principal(
        env.services,
        env.owner_ctx,
        handle="carol",
        kind="human",
        display_name="Carol",
        is_server_owner=False,
        password=pw1,
    )
    set_membership(env.services, env.owner_ctx, board_slug="alpha", principal_handle="carol", role="agent")

    app = create_app(env.services, enable_background_tasks=False)
    browser, _sess, _ = _login_browser(app, handle="carol", password=pw1)
    csrf = _extract_csrf(browser.get("/account").text)

    form = {
        "csrf_token": csrf,
        "current_password": pw1,
        "new_password": pw2,
        "confirm_password": pw2,
    }

    # 1. Missing both Origin and Referer -> 403
    r_missing = browser.post("/account/password", data=form, follow_redirects=False)
    assert r_missing.status_code == 403
    assert r_missing.json()["error"]["code"] == "origin_invalid"

    # 2. Cross-origin Origin -> 403
    r_evil = browser.post(
        "/account/password",
        headers={"Origin": "https://evil.example"},
        data=form,
        follow_redirects=False,
    )
    assert r_evil.status_code == 403

    # 3. Null Origin -> 403
    r_null = browser.post(
        "/account/password",
        headers={"Origin": "null"},
        data=form,
        follow_redirects=False,
    )
    assert r_null.status_code == 403

    # 4. Cross-site Sec-Fetch-Site even with matching Origin -> 403
    r_sfs = browser.post(
        "/account/password",
        headers={"Origin": "http://testserver", "Sec-Fetch-Site": "cross-site"},
        data=form,
        follow_redirects=False,
    )
    assert r_sfs.status_code == 403

    # 5. Cross-origin Referer -> 403
    r_bad_ref = browser.post(
        "/account/password",
        headers={"Referer": "https://evil.example/account"},
        data=form,
        follow_redirects=False,
    )
    assert r_bad_ref.status_code == 403

    # 6. Bad CSRF token with valid Origin -> 403
    r_bad_csrf = browser.post(
        "/account/password",
        headers={"Origin": "http://testserver"},
        data={**form, "csrf_token": "wrong-token"},
        follow_redirects=False,
    )
    assert r_bad_csrf.status_code == 403
    assert r_bad_csrf.json()["error"]["code"] == "csrf_invalid"

    # 7. HTTPS public_url behind reverse proxy rejects HTTP Origin downgrade and sets Secure cookie on HTTPS Origin
    env.settings.public_url = "https://board.example.test"
    r_downgrade = browser.post(
        "/account/password",
        headers={"Host": "board.example.test", "Origin": "http://board.example.test"},
        data=form,
        follow_redirects=False,
    )
    assert r_downgrade.status_code == 403

    r_https_ok = browser.post(
        "/account/password",
        headers={"Host": "board.example.test", "Origin": "https://board.example.test"},
        data=form,
        follow_redirects=False,
    )
    assert r_https_ok.status_code == 303
    set_cookie = r_https_ok.headers.get("set-cookie", "")
    assert "Secure" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "SameSite=strict" in set_cookie
    assert "Domain=" not in set_cookie


def test_password_change_validation_lockout_and_no_echo(env: BoardTestEnv) -> None:
    pw1 = "correct-initial-pass-42"
    create_principal(
        env.services,
        env.owner_ctx,
        handle="dave",
        kind="human",
        display_name="Dave",
        is_server_owner=False,
        password=pw1,
    )
    set_membership(env.services, env.owner_ctx, board_slug="alpha", principal_handle="dave", role="agent")

    app = create_app(env.services, enable_background_tasks=False)
    browser, _sess, _ = _login_browser(app, handle="dave", password=pw1)
    csrf = _extract_csrf(browser.get("/account").text)
    hdrs = {"Origin": "http://testserver"}

    # Too short (<12 chars)
    r_short = browser.post(
        "/account/password",
        headers=hdrs,
        data={
            "csrf_token": csrf,
            "current_password": pw1,
            "new_password": "short-11chr",
            "confirm_password": "short-11chr",
        },
    )
    assert r_short.status_code == 400
    assert "at least 12 characters" in r_short.text
    assert pw1 not in r_short.text
    assert "short-11chr" not in r_short.text

    # Mismatch
    r_mis = browser.post(
        "/account/password",
        headers=hdrs,
        data={
            "csrf_token": csrf,
            "current_password": pw1,
            "new_password": "new-pass-one-1234",
            "confirm_password": "new-pass-two-1234",
        },
    )
    assert r_mis.status_code == 400
    assert "do not match" in r_mis.text

    # Same as current
    r_same = browser.post(
        "/account/password",
        headers=hdrs,
        data={
            "csrf_token": csrf,
            "current_password": pw1,
            "new_password": pw1,
            "confirm_password": pw1,
        },
    )
    assert r_same.status_code == 400
    assert "differ from the current" in r_same.text

    # Over 1024 chars rejected cleanly
    huge_pw = "a" * 1025
    r_huge = browser.post(
        "/account/password",
        headers=hdrs,
        data={
            "csrf_token": csrf,
            "current_password": pw1,
            "new_password": huge_pw,
            "confirm_password": huge_pw,
        },
    )
    assert r_huge.status_code == 400

    # Rate limit / persistent lockout after login_max_failures wrong current-password attempts
    env.settings.login_max_failures = 3
    wrong_pw = "wrong-current-pass-999"
    for _ in range(3):
        r_bad = browser.post(
            "/account/password",
            headers=hdrs,
            data={
                "csrf_token": csrf,
                "current_password": wrong_pw,
                "new_password": "brand-new-pass-5678",
                "confirm_password": "brand-new-pass-5678",
            },
        )
        assert r_bad.status_code == 401
        assert wrong_pw not in r_bad.text

    # Now locked: even with the correct current password, returns 429 with Retry-After
    r_locked = browser.post(
        "/account/password",
        headers=hdrs,
        data={
            "csrf_token": csrf,
            "current_password": pw1,
            "new_password": "brand-new-pass-5678",
            "confirm_password": "brand-new-pass-5678",
        },
    )
    assert r_locked.status_code == 429
    assert int(r_locked.headers["retry-after"]) >= 1

    # Audit log never contains any plaintext password
    audit_rows = env.services.db.read_conn().execute("SELECT detail_json FROM audit_log").fetchall()
    joined = "\n".join(r["detail_json"] for r in audit_rows)
    for secret in (pw1, wrong_pw, "brand-new-pass-5678"):
        assert secret not in joined


def test_admin_password_reset_and_require_flag_permissions(env: BoardTestEnv) -> None:
    pw1 = "first-human-pass-1234"
    pw2 = "reset-human-pass-5678"
    create_principal(
        env.services,
        env.owner_ctx,
        handle="erin",
        kind="human",
        display_name="Erin",
        is_server_owner=False,
        password=pw1,
    )
    set_membership(env.services, env.owner_ctx, board_slug="alpha", principal_handle="erin", role="agent")

    # Non-owner agent cannot call admin password helpers
    with pytest.raises(PermissionDeniedError):
        admin_set_human_password(
            env.services, env.bob_ctx, handle="erin", password=pw2, must_change_password=True
        )
    with pytest.raises(PermissionDeniedError):
        set_must_change_password(env.services, env.bob_ctx, handle="erin", must_change_password=True)

    app = create_app(env.services, enable_background_tasks=False)
    browser, _sess, loc = _login_browser(app, handle="erin", password=pw1)
    assert loc == "/"

    # Setting must_change_password on an active account forces /account immediately on next request
    set_must_change_password(env.services, env.owner_ctx, handle="erin", must_change_password=True)
    r_forced = browser.get("/approvals", follow_redirects=False)
    assert r_forced.status_code == 303
    assert r_forced.headers["location"] == "/account"

    # Admin password reset revokes existing sessions and applies must_change_password
    res = admin_set_human_password(
        env.services, env.owner_ctx, handle="erin", password=pw2, must_change_password=True
    )
    assert res["revoked_sessions"] >= 1
    assert res["must_change_password"] is True

    r_revoked = browser.get("/account", follow_redirects=False)
    assert r_revoked.status_code == 303
    assert r_revoked.headers["location"] == "/login"

    _browser2, _sess2, loc2 = _login_browser(app, handle="erin", password=pw2)
    assert loc2 == "/account"
