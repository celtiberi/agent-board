"""Web UI routes for human account settings and self-service password rotation (/account)."""

from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import Response

from agent_board.errors import DomainError, RateLimitError
from agent_board.services import auth as auth_svc
from agent_board.services import boards as boards_svc
from agent_board.web.common import (
    _redirect,
    _render,
    _require_csrf,
    _require_same_origin,
    _services,
    _session_ctx,
)


def register_account_web_routes(router: APIRouter) -> None:
    """Attach `/account` and `/account/password` Web UI handlers."""

    @router.get("/account", response_model=None)
    def web_account_page(request: Request) -> Response:
        ctx = _session_ctx(request)
        if ctx is None:
            return _redirect("/login")
        services = _services(request)
        boards = boards_svc.list_boards(services, ctx)
        resp = _render(
            request,
            "account.html",
            ctx=ctx,
            boards=boards,
            min_password_chars=auth_svc.MIN_SELF_SERVICE_PASSWORD_CHARS,
            error=None,
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @router.post("/account/password", response_model=None)
    def web_change_password(
        request: Request,
        csrf_token: str = Form(default=""),
        current_password: str = Form(default=""),
        new_password: str = Form(default=""),
        confirm_password: str = Form(default=""),
    ) -> Response:
        ctx = _session_ctx(request)
        if ctx is None:
            return _redirect("/login")
        services = _services(request)
        _require_same_origin(request, services)
        _require_csrf(ctx, csrf_token)

        was_must_change = ctx.must_change_password
        try:
            new_session_tok, _updated_ctx, revoked_other = auth_svc.change_human_password(
                services,
                ctx,
                current_password=current_password,
                new_password=new_password,
                confirm_password=confirm_password,
            )
        except DomainError as exc:
            boards = boards_svc.list_boards(services, ctx)
            resp = _render(
                request,
                "account.html",
                ctx=ctx,
                status_code=exc.status_code,
                boards=boards,
                min_password_chars=auth_svc.MIN_SELF_SERVICE_PASSWORD_CHARS,
                error=exc.message,
            )
            resp.headers["Cache-Control"] = "no-store"
            if isinstance(exc, RateLimitError):
                resp.headers["Retry-After"] = str(exc.retry_after)
            return resp

        ok_msg = "Password+updated"
        if revoked_other > 0:
            ok_msg += f"+({revoked_other}+other+session{'s' if revoked_other != 1 else ''}+revoked)"
        target = f"/approvals?ok={ok_msg}" if was_must_change else f"/account?ok={ok_msg}"
        resp = _redirect(target)
        resp.headers["Cache-Control"] = "no-store"
        if new_session_tok is not None:
            resp.set_cookie(
                key="ab_session",
                value=new_session_tok,
                httponly=True,
                samesite="strict",
                secure=services.settings.is_https_public,
                max_age=14 * 86400,
                path="/",
            )
        return resp
