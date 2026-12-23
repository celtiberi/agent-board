"""REST routes for X25519 public keys and one-time E2E-encrypted Secret Drops."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Response
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from agent_board.http.deps import get_services, require_api_read, require_api_write
from agent_board.services import drops as drops_svc
from agent_board.services.context import AppServices, AuthContext

router = APIRouter()


class RegisterPublicKeyRequest(BaseModel):
    public_key_x25519: str


class CreateDropRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    recipient_handle: str = Field(validation_alias=AliasChoices("recipient_handle", "recipient"))
    ephemeral_pubkey: str
    nonce_b64: str
    ciphertext_b64: str
    size_bytes: int
    label: str = ""
    ttl_seconds: int = drops_svc.DEFAULT_TTL_SECONDS
    board_slug: str | None = Field(default=None, validation_alias=AliasChoices("board_slug", "board"))


@router.post("/me/public-key")
def register_my_public_key(
    body: RegisterPublicKeyRequest,
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return drops_svc.register_public_key(
        services,
        ctx,
        public_key_x25519=body.public_key_x25519,
    )


@router.get("/principals/{handle}/public-key")
def get_principal_public_key(
    handle: str,
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return drops_svc.get_principal_public_key(services, ctx, handle=handle)


@router.post("/drops", status_code=201)
def create_secret_drop(
    body: CreateDropRequest,
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    return drops_svc.create_drop(
        services,
        ctx,
        recipient_handle=body.recipient_handle,
        ephemeral_pubkey=body.ephemeral_pubkey,
        nonce_b64=body.nonce_b64,
        ciphertext_b64=body.ciphertext_b64,
        size_bytes=body.size_bytes,
        label=body.label,
        ttl_seconds=body.ttl_seconds,
        board_slug=body.board_slug,
    )


@router.get("/drops")
def list_my_secret_drops(
    response: Response,
    ctx: AuthContext = Depends(require_api_read),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return {"drops": drops_svc.list_my_drops(services, ctx)}


@router.post("/drops/{drop_id}/claim")
def claim_secret_drop(
    drop_id: str,
    response: Response,
    ctx: AuthContext = Depends(require_api_write),
    services: AppServices = Depends(get_services),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return drops_svc.claim_drop(services, ctx, drop_id=drop_id)
