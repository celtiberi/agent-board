"""REST routes for the Human Decision Queue (A-n structured approvals)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Query
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from agent_board.http.deps import get_services, require_api_read, require_api_write
from agent_board.services import approvals as approvals_svc
from agent_board.services.context import AppServices, AuthContext

router = APIRouter()


class ApprovalOptionInput(BaseModel):
    id: str
    label: str
    style: str | None = None


class CreateApprovalRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    title: str
    summary_md: str = Field(validation_alias=AliasChoices("summary_md", "summary"))
    assigned_to: str
    options: list[ApprovalOptionInput] | None = None
    context_refs: list[str] | None = None
    priority: str = "normal"
    thread_id: str | None = None
    thread_title: str | None = None
    expires_in_hours: int | None = None


class ResolveApprovalRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    option: str
    comment_md: str | None = Field(
        default=None,
        validation_alias=AliasChoices("comment_md", "comment"),
    )


class CancelApprovalRequest(BaseModel):
    reason: str | None = None


@router.get("/approvals")
def list_cross_board_approvals(
    status: str = Query(default="pending"),
    assigned_to: str | None = Query(default=None),
    requested_by: str | None = Query(default=None),
    board: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    items = approvals_svc.list_approvals(
        services,
        ctx,
        board_slug=board,
        status=status,
        assigned_to=assigned_to,
        requested_by=requested_by,
        limit=limit,
    )
    return {"approvals": items, "count": len(items)}


@router.post("/boards/{slug}/approvals", status_code=201)
def create_approval(
    slug: str,
    body: CreateApprovalRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    raw_options = [o.model_dump() for o in body.options] if body.options is not None else None
    return approvals_svc.request_approval(
        services,
        ctx,
        board_slug=slug,
        title=body.title,
        summary_md=body.summary_md,
        assigned_to=body.assigned_to,
        options=raw_options,
        context_refs=body.context_refs,
        priority=body.priority,
        thread_id=body.thread_id,
        thread_title=body.thread_title,
        expires_in_hours=body.expires_in_hours,
        idempotency_key=idempotency_key,
    )


@router.get("/boards/{slug}/approvals")
def list_board_approvals(
    slug: str,
    status: str = Query(default="pending"),
    assigned_to: str | None = Query(default=None),
    requested_by: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    items = approvals_svc.list_approvals(
        services,
        ctx,
        board_slug=slug,
        status=status,
        assigned_to=assigned_to,
        requested_by=requested_by,
        limit=limit,
    )
    return {"approvals": items, "count": len(items)}


@router.get("/boards/{slug}/approvals/{ref}")
def get_board_approval(
    slug: str,
    ref: str,
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return approvals_svc.get_approval(services, ctx, board_slug=slug, ref=ref)


@router.post("/boards/{slug}/approvals/{ref}/resolve")
def resolve_board_approval(
    slug: str,
    ref: str,
    body: ResolveApprovalRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return approvals_svc.resolve_approval(
        services,
        ctx,
        board_slug=slug,
        ref=ref,
        option=body.option,
        comment_md=body.comment_md,
        idempotency_key=idempotency_key,
    )


@router.post("/boards/{slug}/approvals/{ref}/cancel")
def cancel_board_approval(
    slug: str,
    ref: str,
    body: CancelApprovalRequest | None = Body(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return approvals_svc.cancel_approval(
        services,
        ctx,
        board_slug=slug,
        ref=ref,
        reason=body.reason if body is not None else None,
        idempotency_key=idempotency_key,
    )
