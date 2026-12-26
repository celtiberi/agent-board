"""Shared template, session, CSRF, and redirect helpers for the Web UI."""

from __future__ import annotations

import hmac
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from agent_board.errors import PermissionDeniedError
from agent_board.services import approvals as approvals_svc
from agent_board.services import auth as auth_svc
from agent_board.services.context import AppServices, AuthContext
from agent_board.web.rendering import (
    format_chicago_time,
    render_markdown_safe,
    render_search_snippet_safe,
)

_WEB_DIR = Path(__file__).resolve().parent
_TEMPLATES = Jinja2Templates(directory=str(_WEB_DIR / "templates"))
_TEMPLATES.env.autoescape = True
_TEMPLATES.env.filters["md"] = render_markdown_safe
_TEMPLATES.env.filters["snippet"] = render_search_snippet_safe
_TEMPLATES.env.filters["chicago_time"] = format_chicago_time
_TEMPLATES.env.filters["urlencode"] = lambda v: quote_plus(str(v or ""))

# One-time ephemeral reveal cache keyed by session token hash (only shown once after creation)
_ONE_TIME_FLASH: dict[str, dict[str, Any]] = {}


def _services(request: Request) -> AppServices:
    return request.app.state.services


def _session_ctx(request: Request) -> AuthContext | None:
    cookie = request.cookies.get("ab_session")
    ip = request.client.host if request.client else None
    services = _services(request)
    ctx = auth_svc.authenticate_session(services, cookie, ip=ip)
    if ctx is not None:
        return ctx
    return auth_svc.authenticate_trusted_web_ip(services, ip=ip)


def _require_csrf(ctx: AuthContext, submitted_token: str | None) -> None:
    if not submitted_token or not ctx.csrf_token or not hmac.compare_digest(submitted_token, ctx.csrf_token):
        raise PermissionDeniedError("Invalid or missing CSRF token", code="csrf_invalid")


def _normalize_origin(scheme: str, netloc: str) -> tuple[str, str] | None:
    clean_scheme = (scheme or "").strip().lower()
    clean_netloc = (netloc or "").strip().lower()
    if clean_scheme not in ("http", "https") or not clean_netloc:
        return None
    if clean_scheme == "https" and clean_netloc.endswith(":443"):
        clean_netloc = clean_netloc[:-4]
    elif clean_scheme == "http" and clean_netloc.endswith(":80"):
        clean_netloc = clean_netloc[:-3]
    return clean_scheme, clean_netloc


def _require_same_origin(request: Request, services: AppServices) -> None:
    """Enforce strict same-origin headers (Sec-Fetch-Site + Origin/Referer) on sensitive POSTs."""
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
        raise PermissionDeniedError("Cross-origin request rejected", code="origin_invalid")

    allowed: set[tuple[str, str]] = set()
    host_hdr = (request.headers.get("host") or "").strip()
    if services.settings.is_https_public:
        if services.settings.public_url:
            pub = urlparse(services.settings.public_url)
            norm = _normalize_origin(pub.scheme, pub.netloc)
            if norm is not None:
                allowed.add(norm)
        if host_hdr:
            norm = _normalize_origin("https", host_hdr)
            if norm is not None:
                allowed.add(norm)
    else:
        req_scheme = (request.url.scheme or "http").lower()
        if host_hdr:
            norm = _normalize_origin(req_scheme, host_hdr)
            if norm is not None:
                allowed.add(norm)
        if services.settings.public_url:
            pub = urlparse(services.settings.public_url)
            norm = _normalize_origin(pub.scheme, pub.netloc)
            if norm is not None:
                allowed.add(norm)

    origin_hdr = request.headers.get("origin")
    if origin_hdr is not None:
        raw_origin = origin_hdr.strip()
        if not raw_origin or raw_origin.lower() == "null":
            raise PermissionDeniedError("Cross-origin request rejected", code="origin_invalid")
        parsed = urlparse(raw_origin)
        candidate = _normalize_origin(parsed.scheme, parsed.netloc)
        if candidate is None or candidate not in allowed:
            raise PermissionDeniedError("Cross-origin request rejected", code="origin_invalid")
        return

    referer_hdr = request.headers.get("referer")
    if referer_hdr is not None:
        parsed = urlparse(referer_hdr.strip())
        candidate = _normalize_origin(parsed.scheme, parsed.netloc)
        if candidate is None or candidate not in allowed:
            raise PermissionDeniedError("Cross-origin request rejected", code="origin_invalid")
        return

    raise PermissionDeniedError("Missing Origin or Referer header", code="origin_invalid")


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=303)


def _render(
    request: Request,
    template_name: str,
    *,
    ctx: AuthContext | None,
    status_code: int = 200,
    flash_ok: str | None = None,
    flash_error: str | None = None,
    **kwargs: Any,
) -> HTMLResponse:
    pending_approvals_count = 0
    if ctx is not None:
        try:
            pending_approvals_count = approvals_svc.count_pending_approvals(_services(request), ctx)
        except Exception:
            pending_approvals_count = 0
    return _TEMPLATES.TemplateResponse(
        request,
        template_name,
        context={
            "ctx": ctx,
            "pending_approvals_count": pending_approvals_count,
            "flash_ok": flash_ok or request.query_params.get("ok"),
            "flash_error": flash_error or request.query_params.get("err"),
            **kwargs,
        },
        status_code=status_code,
    )
