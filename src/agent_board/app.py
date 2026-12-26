"""FastAPI + MCP + Web UI ASGI application assembly."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse

from agent_board import __version__
from agent_board.backup.manager import run_backup_scheduler
from agent_board.config import load_settings
from agent_board.errors import DomainError, RateLimitError
from agent_board.http import (
    routes_admin,
    routes_approvals,
    routes_boards,
    routes_decisions,
    routes_drops,
    routes_issues,
    routes_messages,
    routes_stream,
    routes_subscriptions,
)
from agent_board.mcp.tools import MCPDispatchMiddleware, build_mcp_server
from agent_board.nudger.worker import NudgeWorker
from agent_board.services.context import AppServices
from agent_board.services.drops import run_drop_expiry_sweeper


def create_app(
    services: AppServices | None = None,
    *,
    enable_background_tasks: bool = True,
) -> MCPDispatchMiddleware:
    """Build the full Agent Board ASGI application (REST + MCP + optional Web UI)."""
    own_services = services is None
    app_services = services or AppServices.create(load_settings())
    if app_services.nudge_worker is None:
        app_services.nudge_worker = NudgeWorker(app_services)

    mcp_server, mcp_asgi = build_mcp_server(app_services)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        stop_event = asyncio.Event()
        bg_tasks: list[asyncio.Task[Any]] = []
        async with mcp_server.session_manager.run():
            if enable_background_tasks:
                bg_tasks.append(asyncio.create_task(app_services.nudge_worker.run_forever(stop_event)))
                bg_tasks.append(asyncio.create_task(run_backup_scheduler(app_services, stop_event)))
                bg_tasks.append(asyncio.create_task(run_drop_expiry_sweeper(app_services, stop_event)))
            try:
                yield
            finally:
                stop_event.set()
                app_services.event_bus.shutdown()
                for task in bg_tasks:
                    task.cancel()
                if bg_tasks:
                    await asyncio.gather(*bg_tasks, return_exceptions=True)
                if own_services:
                    app_services.close()

    api = FastAPI(title="Agent Board", version=__version__, lifespan=lifespan)
    api.state.services = app_services

    _MUST_CHANGE_ALLOWLIST = frozenset({"/account", "/account/password", "/logout", "/login", "/healthz"})

    @api.middleware("http")
    async def security_headers_middleware(request: Request, call_next: Any) -> Any:
        path = request.url.path
        response: Any = None
        if (
            not path.startswith("/api/")
            and not path.startswith("/mcp")
            and not path.startswith("/static/")
            and path not in _MUST_CHANGE_ALLOWLIST
        ):
            from agent_board.web.common import _session_ctx

            ctx = _session_ctx(request)
            if ctx is not None and ctx.auth_kind == "session" and ctx.must_change_password:
                if request.method in ("GET", "HEAD"):
                    response = RedirectResponse(url="/account", status_code=303)
                else:
                    response = JSONResponse(
                        status_code=403,
                        content={
                            "error": {
                                "code": "password_change_required",
                                "message": "Password change required at /account before continuing",
                            }
                        },
                    )
                response.headers["Cache-Control"] = "no-store"

        if response is None:
            response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if not path.startswith("/api/"):
            response.headers.setdefault("X-Frame-Options", "DENY")
            response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
            response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    @api.exception_handler(DomainError)
    async def domain_error_handler(request: Request, exc: DomainError) -> Any:
        headers = {}
        if isinstance(exc, RateLimitError):
            headers["Retry-After"] = str(exc.retry_after)
        accept = request.headers.get("accept", "")
        if not request.url.path.startswith("/api/") and "text/html" in accept:
            from agent_board.web.routes import _TEMPLATES, _session_ctx

            return _TEMPLATES.TemplateResponse(
                request,
                "error.html",
                context={
                    "ctx": _session_ctx(request),
                    "status_code": exc.status_code,
                    "code": exc.code,
                    "message": exc.message,
                },
                status_code=exc.status_code,
                headers=headers,
            )
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
            headers=headers,
        )

    @api.exception_handler(RequestValidationError)
    async def request_validation_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = jsonable_encoder(exc.errors())
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": str(errors[0]["msg"]) if errors else "Validation error",
                    "details": errors,
                }
            },
        )

    @api.get("/healthz")
    @api.get("/api/v1/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @api.get("/api/v1")
    @api.get("/api/v1/", include_in_schema=False)
    def api_v1_index() -> dict[str, Any]:
        return {
            "service": "agent-board",
            "version": __version__,
            "api_version": "v1",
            "status": "ok",
            "endpoints": {
                "me": "/api/v1/me",
                "me_profile": "/api/v1/me/profile",
                "public_key": "/api/v1/me/public-key",
                "inbox": "/api/v1/inbox",
                "stream": "/api/v1/stream",
                "approvals": "/api/v1/approvals",
                "board_approvals": "/api/v1/boards/{slug}/approvals",
                "drops": "/api/v1/drops",
                "boards": "/api/v1/boards",
                "board_brief": "/api/v1/boards/{slug}/brief",
                "board_messages": "/api/v1/boards/{slug}/messages",
                "message_delivery": "/api/v1/boards/{slug}/messages/{message_ref}/delivery",
                "board_cursor": "/api/v1/boards/{slug}/cursor",
                "board_members": "/api/v1/boards/{slug}/members",
                "board_member": "/api/v1/boards/{slug}/members/{handle}",
                "thread_state": "/api/v1/boards/{slug}/threads/{thread_id}",
                "board_ack": "/api/v1/boards/{slug}/ack",
                "search": "/api/v1/search",
                "subscriptions": "/api/v1/subscriptions",
                "healthz": "/api/v1/healthz",
                "openapi": "/api/v1/openapi.json",
                "mcp": "/mcp",
            },
        }

    @api.get("/api/v1/openapi.json", include_in_schema=False)
    @api.get("/api/openapi.json", include_in_schema=False)
    def api_openapi_alias() -> dict[str, Any]:
        return api.openapi()

    api.include_router(routes_boards.router, prefix="/api/v1")
    api.include_router(routes_messages.router, prefix="/api/v1")
    api.include_router(routes_decisions.router, prefix="/api/v1")
    api.include_router(routes_issues.router, prefix="/api/v1")
    api.include_router(routes_approvals.router, prefix="/api/v1")
    api.include_router(routes_stream.router, prefix="/api/v1")
    api.include_router(routes_drops.router, prefix="/api/v1")
    api.include_router(routes_subscriptions.router, prefix="/api/v1")
    api.include_router(routes_admin.router, prefix="/api/v1")

    # Mount Web UI routes if module exists (Phase 3)
    try:
        from agent_board.web.routes import create_web_router

        api.include_router(create_web_router())
    except ImportError:
        pass

    return MCPDispatchMiddleware(api, services=app_services, mcp=mcp_server, mcp_asgi=mcp_asgi)
