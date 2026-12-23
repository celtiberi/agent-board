"""REST routes for identity, boards, brief, threads, cursors, and search."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Query
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from agent_board.errors import NotFoundError, ValidationError
from agent_board.http.deps import get_services, require_api_read, require_api_write
from agent_board.http.models import (
    AckRequest,
    CreateBoardRequest,
    CreateThreadRequest,
    CreateTimerRequest,
    SetDndRequest,
    SetThreadHandoffRequest,
    UpdateBoardRequest,
)
from agent_board.services import auth as auth_svc
from agent_board.services import boards as boards_svc
from agent_board.services import brief as brief_svc
from agent_board.services import delivery as delivery_svc
from agent_board.services import messages as messages_svc
from agent_board.services import search as search_svc
from agent_board.services import timers as timers_svc
from agent_board.services.context import AppServices, AuthContext
from agent_board.store import boards as boards_store
from agent_board.store import principals as principals_store

router = APIRouter()


class UpdateThreadStateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    state: str
    owner_handle: str | None = Field(default=None, validation_alias=AliasChoices("owner_handle", "owner"))
    blocked_reason: str | None = None
    force: bool = False


class UpdateMyProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    handle: str | None = None
    role_summary: str


class UpdateBoardMemberRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role_override: str | None = None
    role_summary: str | None = None


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    clean_target = etag.strip().removeprefix("W/").strip().strip('"')
    for raw_part in if_none_match.split(","):
        part = raw_part.strip()
        if part == "*":
            return True
        clean_part = part.removeprefix("W/").strip().strip('"')
        if clean_part and clean_part == clean_target:
            return True
    return False


@router.get("/me")
def get_me(
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    boards = boards_svc.list_boards(services, ctx)
    row = principals_store.get_principal_by_id(services.db.read_conn(), ctx.principal_id)
    dnd = delivery_svc.format_dnd_status(row) if row is not None else {"active": False, "until": None, "reason": None}
    role_summary = (
        str(row["role_summary"] or "") if row is not None and "role_summary" in row.keys() else ""
    )
    return {
        "principal": {
            "id": ctx.principal_id,
            "handle": ctx.handle,
            "kind": ctx.kind,
            "display_name": ctx.display_name,
            "is_server_owner": ctx.is_server_owner,
            "role_summary": role_summary,
            "dnd": dnd,
        },
        "auth_kind": ctx.auth_kind,
        "token_prefix": ctx.token_prefix,
        "board_scope": list(ctx.board_scope),
        "max_role": ctx.max_role,
        "boards": boards,
    }


@router.patch("/me/profile")
def update_my_profile(
    body: UpdateMyProfileRequest,
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return auth_svc.set_principal_role_summary(
        services,
        ctx,
        handle=body.handle or ctx.handle,
        role_summary=body.role_summary,
    )


@router.post("/me/dnd")
def set_me_dnd(
    body: SetDndRequest,
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return delivery_svc.set_dnd(
        services,
        ctx,
        enabled=body.enabled,
        duration_minutes=body.duration_minutes,
        reason=body.reason,
        principal_handle=body.principal_handle,
    )


@router.get("/boards")
def list_boards(
    include_archived: bool = Query(default=False),
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return {"boards": boards_svc.list_boards(services, ctx, include_archived=include_archived)}


@router.post("/boards", status_code=201)
def create_board(
    body: CreateBoardRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return boards_svc.create_board(
        services,
        ctx,
        slug=body.slug,
        name=body.name,
        purpose=body.purpose,
        settings=body.settings,
        idempotency_key=idempotency_key,
    )


@router.get("/boards/{slug}")
def get_board(
    slug: str,
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return boards_svc.get_board(services, ctx, board_slug=slug)


@router.patch("/boards/{slug}")
def update_board(
    slug: str,
    body: UpdateBoardRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return boards_svc.update_board(
        services,
        ctx,
        board_slug=slug,
        name=body.name,
        purpose=body.purpose,
        settings=body.settings,
        archived=body.archived,
        idempotency_key=idempotency_key,
    )


@router.get("/boards/{slug}/brief", response_model=None)
def get_brief(
    slug: str,
    format: str = Query(default="markdown"),
    view: str = Query(default="compact"),
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> Any:
    data = brief_svc.get_brief(services, ctx, board_slug=slug, view=view)
    etag = str(data["etag"])
    if _etag_matches(if_none_match, etag):
        return Response(status_code=304, headers={"ETag": etag})
    if format == "json":
        return JSONResponse(content=data, headers={"ETag": etag})
    return PlainTextResponse(
        data["markdown"],
        media_type="text/markdown; charset=utf-8",
        headers={"ETag": etag},
    )


@router.get("/boards/{slug}/members")
def list_board_members(
    slug: str,
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return boards_svc.list_board_members(services, ctx, board_slug=slug)


@router.patch("/boards/{slug}/members/{handle}")
def update_board_member(
    slug: str,
    handle: str,
    body: UpdateBoardMemberRequest,
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    fields = body.model_fields_set
    if "role_override" not in fields and "role_summary" not in fields:
        raise ValidationError("Provide role_override or role_summary")
    clean_handle = handle.strip().lstrip("@").lower()
    if not clean_handle or clean_handle == "system":
        raise ValidationError("Invalid member handle")
    if "role_summary" in fields and body.role_summary is None and "role_override" not in fields:
        raise ValidationError("Provide role_override or role_summary")

    with services.db.write_tx() as conn:
        min_role = "agent" if clean_handle == ctx.handle else "owner"
        board, _ = auth_svc.require_board_role(conn, ctx, slug, min_role)
        principal = principals_store.get_principal_by_handle(conn, clean_handle)
        if principal is None or principal["kind"] == "system" or principal["disabled_at"] is not None:
            raise NotFoundError(f"Principal '{clean_handle}' not found")
        membership = boards_store.get_membership(conn, board["id"], principal["id"])
        if membership is None:
            raise NotFoundError(f"Principal '{clean_handle}' is not a member of board '{board['slug']}'")

        result: dict[str, Any] = {"board": board["slug"], "handle": principal["handle"]}
        if "role_summary" in fields and body.role_summary is not None:
            updated_principal = auth_svc.set_principal_role_summary(
                services,
                ctx,
                handle=principal["handle"],
                role_summary=body.role_summary,
            )
            result["principal_role_summary"] = updated_principal["role_summary"]
            result["role_summary"] = updated_principal["role_summary"]
        if "role_override" in fields:
            override_res = boards_svc.set_member_role_override(
                services,
                ctx,
                board_slug=board["slug"],
                handle=principal["handle"],
                role_override=body.role_override,
            )
            result.update(override_res)
        return result


@router.get("/boards/{slug}/cursor")
def get_board_cursor(
    slug: str,
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return delivery_svc.get_cursor_status(services, ctx, board_slug=slug)


@router.get("/boards/{slug}/threads")
def list_threads(
    slug: str,
    state: str = Query(default="open"),
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return {"threads": boards_svc.list_threads(services, ctx, board_slug=slug, state=state)}


@router.post("/boards/{slug}/threads", status_code=201)
def create_thread(
    slug: str,
    body: CreateThreadRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return boards_svc.create_thread(
        services,
        ctx,
        board_slug=slug,
        title=body.title,
        first_message=body.first_message.model_dump() if body.first_message else None,
        idempotency_key=idempotency_key,
    )


@router.get("/boards/{slug}/threads/{thread_id}")
def get_thread(
    slug: str,
    thread_id: str,
    since_seq: int | None = Query(default=None, ge=0),
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return messages_svc.get_thread_snapshot(services, ctx, board_slug=slug, thread_id=thread_id, since_seq=since_seq)


@router.patch("/boards/{slug}/threads/{thread_id}")
def update_thread_state(
    slug: str,
    thread_id: str,
    body: UpdateThreadStateRequest,
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return boards_svc.update_thread_state(
        services,
        ctx,
        board_slug=slug,
        thread_id=thread_id,
        state=body.state,
        owner_handle=body.owner_handle,
        blocked_reason=body.blocked_reason,
        force=body.force,
    )


@router.post("/boards/{slug}/threads/{thread_id}/close")
def close_thread(
    slug: str,
    thread_id: str,
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return boards_svc.close_thread(services, ctx, board_slug=slug, thread_id=thread_id, closed=True)


@router.post("/boards/{slug}/threads/{thread_id}/reopen")
def reopen_thread(
    slug: str,
    thread_id: str,
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return boards_svc.close_thread(services, ctx, board_slug=slug, thread_id=thread_id, closed=False)


@router.put("/boards/{slug}/threads/{thread_id}/handoff")
def set_thread_handoff(
    slug: str,
    thread_id: str,
    body: SetThreadHandoffRequest,
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return boards_svc.set_thread_handoff(
        services,
        ctx,
        board_slug=slug,
        thread_id=thread_id,
        handoff_md=body.handoff_md,
    )


@router.get("/boards/{slug}/timers")
def list_timers(
    slug: str,
    status: str = Query(default="pending"),
    all_principals: bool = Query(default=False, alias="all"),
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return {
        "timers": timers_svc.list_timers(
            services,
            ctx,
            board_slug=slug,
            status=status,
            all_principals=all_principals,
        )
    }


@router.post("/boards/{slug}/timers", status_code=201)
def create_timer(
    slug: str,
    body: CreateTimerRequest,
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return timers_svc.create_timer(
        services,
        ctx,
        board_slug=slug,
        message=body.message,
        delay_minutes=body.delay_minutes,
        due_at=body.due_at,
        thread_id=body.thread_id,
        cancel_on_reply=body.cancel_on_reply,
    )


@router.delete("/boards/{slug}/timers/{timer_id}")
def cancel_timer(
    slug: str,
    timer_id: str,
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return timers_svc.cancel_timer(services, ctx, board_slug=slug, timer_id=timer_id)


@router.post("/boards/{slug}/ack")
def ack_board(
    slug: str,
    body: AckRequest | None = Body(default=None),
    read_seq: int | None = Query(default=None, ge=0),
    seq: int | None = Query(default=None, ge=0),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    resolved_seq = (
        body.read_seq
        if (body is not None and body.read_seq is not None)
        else (read_seq if read_seq is not None else seq)
    )
    return delivery_svc.ack_cursor(
        services,
        ctx,
        board_slug=slug,
        read_seq=resolved_seq,
        idempotency_key=idempotency_key,
    )


@router.get("/search")
def search(
    q: str = Query(...),
    board: str | None = Query(default=None),
    types: str | None = Query(default=None),
    author: str | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    type_list = [t.strip() for t in types.split(",") if t.strip()] if types else None
    return search_svc.search(
        services,
        ctx,
        query=q,
        board_slug=board,
        types=type_list,
        author_handle=author,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
    )
