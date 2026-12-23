"""Web UI routes for the Human Decision Queue (/approvals)."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import RedirectResponse, Response

from agent_board.services import approvals as approvals_svc
from agent_board.services import boards as boards_svc
from agent_board.web.common import (
    _redirect,
    _render,
    _require_csrf,
    _services,
    _session_ctx,
)

_ALLOWED_WEB_STATUSES = frozenset({"pending", "resolved", "cancelled", "expired", "all"})
_ALLOWED_WEB_SCOPES = frozenset({"mine", "all"})


def _approvals_redirect_url(
    *,
    status: str = "pending",
    scope: str = "mine",
    board: str = "",
    ok: str | None = None,
) -> str:
    params: list[tuple[str, str]] = []
    if status in _ALLOWED_WEB_STATUSES and status != "pending":
        params.append(("status", status))
    if scope in _ALLOWED_WEB_SCOPES and scope != "mine":
        params.append(("scope", scope))
    clean_board = board.strip()
    if clean_board:
        params.append(("board", clean_board))
    if ok:
        params.append(("ok", ok))
    if not params:
        return "/approvals"
    return f"/approvals?{urlencode(params)}"


def register_approval_web_routes(router: APIRouter) -> None:
    """Attach `/approvals` Web UI handlers onto the shared Web UI router."""

    @router.get("/approvals", response_model=None)
    def web_approvals_queue(
        request: Request,
        status: str = Query(default="pending"),
        scope: str = Query(default="mine"),
        board: str = Query(default=""),
    ) -> Response:
        ctx = _session_ctx(request)
        if ctx is None:
            return _redirect("/login")

        clean_status = status.strip().lower()
        if clean_status not in _ALLOWED_WEB_STATUSES:
            clean_status = "pending"
        clean_scope = scope.strip().lower()
        if clean_scope not in _ALLOWED_WEB_SCOPES:
            clean_scope = "mine"
        clean_board = board.strip().lower()

        services = _services(request)
        visible_boards = boards_svc.list_boards(services, ctx, include_archived=True)
        role_by_slug = {b["slug"]: b["role"] for b in visible_boards}

        items = approvals_svc.list_approvals(
            services,
            ctx,
            board_slug=clean_board or None,
            status=clean_status,
            assigned_to="me" if clean_scope == "mine" else None,
            limit=200,
        )

        pending_mine_count = len(
            approvals_svc.list_approvals(
                services,
                ctx,
                board_slug=clean_board or None,
                status="pending",
                assigned_to="me",
                limit=500,
            )
        )
        pending_all_count = len(
            approvals_svc.list_approvals(
                services,
                ctx,
                board_slug=clean_board or None,
                status="pending",
                assigned_to=None,
                limit=500,
            )
        )

        decorated: list[dict[str, Any]] = []
        for item in items:
            board_role = role_by_slug.get(item["board_slug"])
            is_owner = ctx.has_server_owner_privilege or board_role == "owner"
            is_write_role = is_owner or board_role == "agent"
            is_pending = item["status"] == "pending"

            selected_label: str | None = None
            if item["selected_option"] is not None:
                for opt in item["options"]:
                    if opt["id"] == item["selected_option"]:
                        selected_label = opt["label"]
                        break

            decorated.append(
                {
                    **item,
                    "selected_option_label": selected_label or item["selected_option"],
                    "can_resolve": is_pending
                    and is_write_role
                    and (is_owner or ctx.principal_id == item["assigned_to"]),
                    "can_cancel": is_pending
                    and is_write_role
                    and (is_owner or ctx.principal_id in (item["requested_by"], item["assigned_to"])),
                }
            )

        return _render(
            request,
            "approvals.html",
            ctx=ctx,
            approvals=decorated,
            status=clean_status,
            scope=clean_scope,
            board_filter=clean_board,
            boards=[b for b in visible_boards if b["archived_at"] is None],
            pending_mine_count=pending_mine_count,
            pending_all_count=pending_all_count,
        )

    @router.post("/approvals/{slug}/{ref}/resolve")
    def web_resolve_approval(
        request: Request,
        slug: str,
        ref: str,
        csrf_token: str = Form(default=""),
        option: str = Form(...),
        comment_md: str = Form(default=""),
        return_status: str = Form(default="pending"),
        return_scope: str = Form(default="mine"),
        return_board: str = Form(default=""),
    ) -> RedirectResponse:
        ctx = _session_ctx(request)
        if ctx is None:
            return _redirect("/login")
        _require_csrf(ctx, csrf_token)
        resolved = approvals_svc.resolve_approval(
            _services(request),
            ctx,
            board_slug=slug,
            ref=ref,
            option=option,
            comment_md=comment_md.strip() or None,
        )
        return _redirect(
            _approvals_redirect_url(
                status=return_status,
                scope=return_scope,
                board=return_board,
                ok=f"Resolved {resolved['ref']} ({resolved['selected_option']})",
            )
        )

    @router.post("/approvals/{slug}/{ref}/cancel")
    def web_cancel_approval(
        request: Request,
        slug: str,
        ref: str,
        csrf_token: str = Form(default=""),
        reason: str = Form(default=""),
        return_status: str = Form(default="pending"),
        return_scope: str = Form(default="mine"),
        return_board: str = Form(default=""),
    ) -> RedirectResponse:
        ctx = _session_ctx(request)
        if ctx is None:
            return _redirect("/login")
        _require_csrf(ctx, csrf_token)
        cancelled = approvals_svc.cancel_approval(
            _services(request),
            ctx,
            board_slug=slug,
            ref=ref,
            reason=reason.strip() or None,
        )
        return _redirect(
            _approvals_redirect_url(
                status=return_status,
                scope=return_scope,
                board=return_board,
                ok=f"Cancelled {cancelled['ref']}",
            )
        )
