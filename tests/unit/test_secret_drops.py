"""Unit and REST API tests for one-time E2E-encrypted Secret Drops (Change 6)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import stat
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from agent_board import board_cli
from agent_board.app import create_app
from agent_board.cli_runtime import _write_private_bytes, _write_private_file, install_local_agent_profile
from agent_board.crypto_drops import (
    GCM_TAG_BYTES,
    MAX_DROP_PLAINTEXT_BYTES,
    b64url_decode,
    b64url_encode,
    decrypt_drop,
    encrypt_drop,
    generate_x25519_keypair,
    public_key_from_private,
    validate_x25519_public_key,
)
from agent_board.errors import NotFoundError, ValidationError
from agent_board.http import routes_drops
from agent_board.ids import dt_to_iso, utc_now
from agent_board.services import auth as auth_svc
from agent_board.services import boards as boards_svc
from agent_board.services import drops as drops_svc
from agent_board.services.context import AppServices
from agent_board.store import audit as audit_store
from agent_board.store import drops as drops_store


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _build_test_client(services: AppServices) -> TestClient:
    app_wrapper = create_app(services, enable_background_tasks=False)
    api = app_wrapper.app
    existing_paths = {getattr(route, "path", None) for route in api.routes}
    if "/api/v1/drops" not in existing_paths:
        api.include_router(routes_drops.router, prefix="/api/v1")
    return TestClient(app_wrapper)


def _flip_b64url_bit(encoded: str, byte_index: int = 0, bit_mask: int = 0x01) -> str:
    raw = bytearray(b64url_decode(encoded))
    raw[byte_index] ^= bit_mask
    return b64url_encode(bytes(raw))


# ---------------------------------------------------------------------------
# Cryptography unit tests
# ---------------------------------------------------------------------------


def test_x25519_keypair_and_roundtrip_up_to_256kib() -> None:
    priv_a, pub_a = generate_x25519_keypair()
    priv_b, pub_b = generate_x25519_keypair()

    assert priv_a != priv_b
    assert pub_a != pub_b
    assert len(pub_a) == 43
    assert "=" not in pub_a and "+" not in pub_a and "/" not in pub_a
    assert public_key_from_private(priv_a) == pub_a
    assert len(validate_x25519_public_key(pub_a)) == 32

    for payload in (
        b"x",
        b"DATABASE_URL=postgres://user:pass@db.example.internal:5432/acme\n",
        bytes(range(256)),
        b"A" * MAX_DROP_PLAINTEXT_BYTES,
    ):
        encrypted = encrypt_drop(
            payload,
            recipient_pubkey_b64=pub_a,
            sender_id="01SENDER000000000000000001",
            recipient_id="01RECIP0000000000000000002",
            label="prod-env",
        )
        assert encrypted["size_bytes"] == len(payload)
        assert len(b64url_decode(encrypted["nonce_b64"])) == 12
        assert len(b64url_decode(encrypted["ciphertext_b64"])) == len(payload) + GCM_TAG_BYTES

        decrypted = decrypt_drop(
            ephemeral_pubkey=encrypted["ephemeral_pubkey"],
            nonce_b64=encrypted["nonce_b64"],
            ciphertext_b64=encrypted["ciphertext_b64"],
            recipient_privkey_b64=priv_a,
            sender_id="01SENDER000000000000000001",
            recipient_id="01RECIP0000000000000000002",
            label="prod-env",
        )
        assert decrypted == payload

    # Ephemeral keys & nonces are fresh on every call
    enc1 = encrypt_drop(b"same-secret", recipient_pubkey_b64=pub_a, sender_id="s1", recipient_id="r1")
    enc2 = encrypt_drop(b"same-secret", recipient_pubkey_b64=pub_a, sender_id="s1", recipient_id="r1")
    assert enc1["ephemeral_pubkey"] != enc2["ephemeral_pubkey"]
    assert enc1["nonce_b64"] != enc2["nonce_b64"]
    assert enc1["ciphertext_b64"] != enc2["ciphertext_b64"]

    # Boundary rejections
    with pytest.raises(ValidationError):
        encrypt_drop(b"", recipient_pubkey_b64=pub_a, sender_id="s1", recipient_id="r1")
    with pytest.raises(ValidationError):
        encrypt_drop(
            b"X" * (MAX_DROP_PLAINTEXT_BYTES + 1),
            recipient_pubkey_b64=pub_a,
            sender_id="s1",
            recipient_id="r1",
        )


def test_decrypt_rejects_wrong_key_tampered_ciphertext_and_tampered_aad() -> None:
    recip_priv, recip_pub = generate_x25519_keypair()
    other_priv, _other_pub = generate_x25519_keypair()
    _, bogus_ephemeral_pub = generate_x25519_keypair()

    encrypted = encrypt_drop(
        b"super-sensitive-api-credential",
        recipient_pubkey_b64=recip_pub,
        sender_id="sender-01",
        recipient_id="recip-02",
        label="deploy-token",
    )

    # Wrong recipient private key
    with pytest.raises(ValueError, match="authentication failed"):
        decrypt_drop(
            ephemeral_pubkey=encrypted["ephemeral_pubkey"],
            nonce_b64=encrypted["nonce_b64"],
            ciphertext_b64=encrypted["ciphertext_b64"],
            recipient_privkey_b64=other_priv,
            sender_id="sender-01",
            recipient_id="recip-02",
            label="deploy-token",
        )

    # Tampered ciphertext body
    with pytest.raises(ValueError, match="authentication failed"):
        decrypt_drop(
            ephemeral_pubkey=encrypted["ephemeral_pubkey"],
            nonce_b64=encrypted["nonce_b64"],
            ciphertext_b64=_flip_b64url_bit(encrypted["ciphertext_b64"], byte_index=0),
            recipient_privkey_b64=recip_priv,
            sender_id="sender-01",
            recipient_id="recip-02",
            label="deploy-token",
        )

    # Tampered GCM authentication tag (last byte)
    with pytest.raises(ValueError, match="authentication failed"):
        decrypt_drop(
            ephemeral_pubkey=encrypted["ephemeral_pubkey"],
            nonce_b64=encrypted["nonce_b64"],
            ciphertext_b64=_flip_b64url_bit(encrypted["ciphertext_b64"], byte_index=-1),
            recipient_privkey_b64=recip_priv,
            sender_id="sender-01",
            recipient_id="recip-02",
            label="deploy-token",
        )

    # Tampered nonce
    with pytest.raises(ValueError, match="authentication failed"):
        decrypt_drop(
            ephemeral_pubkey=encrypted["ephemeral_pubkey"],
            nonce_b64=_flip_b64url_bit(encrypted["nonce_b64"], byte_index=0),
            ciphertext_b64=encrypted["ciphertext_b64"],
            recipient_privkey_b64=recip_priv,
            sender_id="sender-01",
            recipient_id="recip-02",
            label="deploy-token",
        )

    # Tampered ephemeral public key
    with pytest.raises(ValueError, match="authentication failed"):
        decrypt_drop(
            ephemeral_pubkey=bogus_ephemeral_pub,
            nonce_b64=encrypted["nonce_b64"],
            ciphertext_b64=encrypted["ciphertext_b64"],
            recipient_privkey_b64=recip_priv,
            sender_id="sender-01",
            recipient_id="recip-02",
            label="deploy-token",
        )

    # Tampered AAD: sender_id, recipient_id, and label
    for overrides in (
        {"sender_id": "attacker-99"},
        {"recipient_id": "other-recip-99"},
        {"label": "tampered-label"},
    ):
        params: dict[str, Any] = {
            "ephemeral_pubkey": encrypted["ephemeral_pubkey"],
            "nonce_b64": encrypted["nonce_b64"],
            "ciphertext_b64": encrypted["ciphertext_b64"],
            "recipient_privkey_b64": recip_priv,
            "sender_id": "sender-01",
            "recipient_id": "recip-02",
            "label": "deploy-token",
            **overrides,
        }
        with pytest.raises(ValueError, match="authentication failed"):
            decrypt_drop(**params)

    # Malformed inputs to decrypt_drop raise clear ValueError
    with pytest.raises(ValueError):
        decrypt_drop(
            ephemeral_pubkey=b64url_encode(bytes(32)),
            nonce_b64=encrypted["nonce_b64"],
            ciphertext_b64=encrypted["ciphertext_b64"],
            recipient_privkey_b64=recip_priv,
            sender_id="sender-01",
            recipient_id="recip-02",
            label="deploy-token",
        )
    with pytest.raises(ValueError):
        decrypt_drop(
            ephemeral_pubkey=encrypted["ephemeral_pubkey"],
            nonce_b64=b64url_encode(b"short-nonce"),
            ciphertext_b64=encrypted["ciphertext_b64"],
            recipient_privkey_b64=recip_priv,
            sender_id="sender-01",
            recipient_id="recip-02",
            label="deploy-token",
        )
    with pytest.raises(ValueError):
        decrypt_drop(
            ephemeral_pubkey=encrypted["ephemeral_pubkey"],
            nonce_b64=encrypted["nonce_b64"],
            ciphertext_b64=b64url_encode(b"\x00" * GCM_TAG_BYTES),
            recipient_privkey_b64=recip_priv,
            sender_id="sender-01",
            recipient_id="recip-02",
            label="deploy-token",
        )


def test_validate_x25519_public_key_rejects_low_order_and_malformed_keys() -> None:
    low_order_raw_keys = [
        bytes(32),  # all-zero
        bytes(31) + b"\x80",  # all-zero with bit 255 set
        b"\x01" + bytes(31),  # u = 1
        bytes.fromhex("e0eb7a7c3b41b8ae1656e3faf19fc46ada098deb9c32b1fd866205165f49b800"),
        bytes.fromhex("5f9c95bca3508c24b1d0b1559c83ef5b04445cc4581c8e86d8224eddd09f1157"),
        bytes.fromhex("ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"),
        bytes.fromhex("edffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"),
        bytes.fromhex("eeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"),
    ]
    for raw in low_order_raw_keys:
        with pytest.raises(ValidationError, match="low-order"):
            validate_x25519_public_key(b64url_encode(raw))

    _, valid_pub = generate_x25519_keypair()
    valid_raw = b64url_decode(valid_pub)

    # Padded base64url rejected
    padded = base64.urlsafe_b64encode(valid_raw).decode("ascii")
    assert padded.endswith("=")
    with pytest.raises(ValidationError):
        validate_x25519_public_key(padded)

    # Wrong lengths rejected
    with pytest.raises(ValidationError):
        validate_x25519_public_key(b64url_encode(valid_raw[:-1]))
    with pytest.raises(ValidationError):
        validate_x25519_public_key(b64url_encode(valid_raw + b"\x01"))

    # Empty, whitespace, standard base64 alphabet rejected
    for bad in ("", "   ", f" {valid_pub}", f"{valid_pub}\n", "A" * 42 + "+", "A" * 42 + "/"):
        with pytest.raises(ValidationError):
            validate_x25519_public_key(bad)

    # Non-canonical trailing unused bits in final sextet rejected
    # For 32 bytes (256 bits), 43 base64url chars hold 258 bits; flip lowest bit of last char
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    last_idx = alphabet.index(valid_pub[-1])
    non_canonical = valid_pub[:-1] + alphabet[last_idx ^ 0x01]
    assert non_canonical != valid_pub
    with pytest.raises(ValidationError, match="Non-canonical"):
        validate_x25519_public_key(non_canonical)


# ---------------------------------------------------------------------------
# REST API & Service tests
# ---------------------------------------------------------------------------


def test_api_register_rotate_and_fetch_public_key(env) -> None:
    client = _build_test_client(env.services)

    # Unauthenticated rejected
    r_unauth = client.get("/api/v1/principals/bob/public-key")
    assert r_unauth.status_code == 401

    # Missing key -> 404 no_public_key
    r_missing = client.get("/api/v1/principals/bob/public-key", headers=_auth(env.dev_token))
    assert r_missing.status_code == 404
    assert r_missing.json()["error"]["code"] == "no_public_key"

    # Unknown principal -> 404 principal_not_found
    r_unknown = client.get("/api/v1/principals/nobody/public-key", headers=_auth(env.dev_token))
    assert r_unknown.status_code == 404
    assert r_unknown.json()["error"]["code"] == "principal_not_found"

    # Readonly token cannot register public key
    _, ro_pub = generate_x25519_keypair()
    r_ro = client.post("/api/v1/me/public-key", headers=_auth(env.ro_token), json={"public_key_x25519": ro_pub})
    assert r_ro.status_code == 403

    # Low-order all-zero public key rejected with 400
    r_zero = client.post(
        "/api/v1/me/public-key",
        headers=_auth(env.bob_token),
        json={"public_key_x25519": b64url_encode(bytes(32))},
    )
    assert r_zero.status_code == 400

    # Register key for bob
    _, bob_pub_1 = generate_x25519_keypair()
    r_reg = client.post(
        "/api/v1/me/public-key",
        headers=_auth(env.bob_token),
        json={"public_key_x25519": bob_pub_1},
    )
    assert r_reg.status_code == 200
    reg_body = r_reg.json()
    assert reg_body["principal_id"] == env.bob_ctx.principal_id
    assert reg_body["handle"] == "bob"
    assert reg_body["public_key_x25519"] == bob_pub_1
    assert reg_body["updated_at"]

    # Any authenticated principal (including readonly) can fetch bob's public key
    for token in (env.dev_token, env.ro_token, env.owner_token):
        r_get = client.get("/api/v1/principals/bob/public-key", headers=_auth(token))
        assert r_get.status_code == 200
        assert r_get.json()["public_key_x25519"] == bob_pub_1
        assert r_get.json()["principal_id"] == env.bob_ctx.principal_id

    # Rotate key for bob
    _, bob_pub_2 = generate_x25519_keypair()
    r_rot = client.post(
        "/api/v1/me/public-key",
        headers=_auth(env.bob_token),
        json={"public_key_x25519": bob_pub_2},
    )
    assert r_rot.status_code == 200
    r_get2 = client.get("/api/v1/principals/bob/public-key", headers=_auth(env.dev_token))
    assert r_get2.status_code == 200
    assert r_get2.json()["public_key_x25519"] == bob_pub_2

    # Disabled principal's key is no longer served
    auth_svc.set_principal_disabled(env.services, env.owner_ctx, handle="bob", disabled=True)
    r_disabled = client.get("/api/v1/principals/bob/public-key", headers=_auth(env.dev_token))
    assert r_disabled.status_code == 404


def test_api_drop_e2e_create_list_claim_burn_and_event_bus(env) -> None:
    client = _build_test_client(env.services)
    dev_priv, dev_pub = generate_x25519_keypair()

    # Recipient registers public key
    r_reg = client.post(
        "/api/v1/me/public-key",
        headers=_auth(env.dev_token),
        json={"public_key_x25519": dev_pub},
    )
    assert r_reg.status_code == 200

    # Sender fetches recipient's public key and encrypts locally
    r_key = client.get("/api/v1/principals/mac-dev-ai/public-key", headers=_auth(env.bob_token))
    assert r_key.status_code == 200
    recipient_info = r_key.json()

    secret_plaintext = b"API_KEY=example-secret-value-9988776655\nROTATE_BY=2027-01-01\n"
    enc = encrypt_drop(
        secret_plaintext,
        recipient_pubkey_b64=recipient_info["public_key_x25519"],
        sender_id=env.bob_ctx.principal_id,
        recipient_id=recipient_info["principal_id"],
        label="staging-api-key",
    )

    event_before = env.services.event_bus.current_event_id()
    r_create = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={
            "recipient_handle": "mac-dev-ai",
            "ephemeral_pubkey": enc["ephemeral_pubkey"],
            "nonce_b64": enc["nonce_b64"],
            "ciphertext_b64": enc["ciphertext_b64"],
            "size_bytes": enc["size_bytes"],
            "label": "staging-api-key",
            "ttl_seconds": 600,
            "board_slug": "alpha",
        },
    )
    assert r_create.status_code == 201
    created = r_create.json()
    drop_id = created["id"]
    assert drop_id.startswith("drp_")
    assert created["recipient"] == "mac-dev-ai"
    assert created["board_slug"] == "alpha"
    assert created["label"] == "staging-api-key"
    assert created["size_bytes"] == len(secret_plaintext)
    assert "ciphertext_b64" not in created
    assert "nonce_b64" not in created
    assert "ephemeral_pubkey" not in created

    # EventBus emitted metadata-only drop.created event for recipient (label omitted for ring hygiene)
    bus_events = env.services.event_bus.events_since(env.dev_ctx.principal_id, event_before)
    assert bus_events is not None and len(bus_events) == 1
    ev = bus_events[0]
    assert ev.event_type == "drop.created"
    assert ev.payload["drop_id"] == drop_id
    assert ev.payload["sender"] == "bob"
    assert "label" not in ev.payload
    ev_serialized = json.dumps(ev.payload)
    assert "staging-api-key" not in ev_serialized
    assert enc["ciphertext_b64"] not in ev_serialized
    assert enc["nonce_b64"] not in ev_serialized
    assert enc["ephemeral_pubkey"] not in ev_serialized
    assert "example-secret-value-9988776655" not in ev_serialized

    # Sender listing own incoming drops sees nothing
    r_sender_list = client.get("/api/v1/drops", headers=_auth(env.bob_token))
    assert r_sender_list.status_code == 200
    assert r_sender_list.json()["drops"] == []

    # Recipient listing incoming drops gets metadata ONLY — zero ciphertext!
    r_list = client.get("/api/v1/drops", headers=_auth(env.dev_token))
    assert r_list.status_code == 200
    assert r_list.headers.get("cache-control") == "no-store"
    listed = r_list.json()["drops"]
    assert len(listed) == 1
    item = listed[0]
    assert item["id"] == drop_id
    assert item["sender_handle"] == "bob"
    assert item["board_slug"] == "alpha"
    assert item["label"] == "staging-api-key"
    assert item["size_bytes"] == len(secret_plaintext)
    assert set(item.keys()) == {"id", "sender_handle", "board_slug", "label", "size_bytes", "expires_at", "created_at"}
    assert enc["ciphertext_b64"] not in r_list.text
    assert enc["nonce_b64"] not in r_list.text
    assert enc["ephemeral_pubkey"] not in r_list.text

    # Recipient claims drop (burn-on-read) and decrypts cleanly
    r_claim = client.post(f"/api/v1/drops/{drop_id}/claim", headers=_auth(env.dev_token))
    assert r_claim.status_code == 200
    assert r_claim.headers.get("cache-control") == "no-store"
    claimed = r_claim.json()
    assert claimed["id"] == drop_id
    assert claimed["sender_id"] == env.bob_ctx.principal_id
    assert claimed["sender_handle"] == "bob"
    assert claimed["recipient_id"] == env.dev_ctx.principal_id
    assert claimed["recipient_handle"] == "mac-dev-ai"
    assert claimed["label"] == "staging-api-key"

    recovered = decrypt_drop(
        ephemeral_pubkey=claimed["ephemeral_pubkey"],
        nonce_b64=claimed["nonce_b64"],
        ciphertext_b64=claimed["ciphertext_b64"],
        recipient_privkey_b64=dev_priv,
        sender_id=claimed["sender_id"],
        recipient_id=claimed["recipient_id"],
        label=claimed["label"],
    )
    assert recovered == secret_plaintext

    # Second claim returns 404 (burned on first read)
    r_second = client.post(f"/api/v1/drops/{drop_id}/claim", headers=_auth(env.dev_token))
    assert r_second.status_code == 404
    assert r_second.json()["error"]["code"] == "drop_not_found"

    # Pending list is now empty
    r_after = client.get("/api/v1/drops", headers=_auth(env.dev_token))
    assert r_after.status_code == 200
    assert r_after.json()["drops"] == []


def test_zero_trust_wrong_recipient_and_server_owner_denied_without_burning(env) -> None:
    client = _build_test_client(env.services)
    dev_priv, dev_pub = generate_x25519_keypair()

    # Create a third agent (alice)
    auth_svc.create_principal(env.services, env.owner_ctx, handle="alice", kind="agent", display_name="Alice")
    alice_token = auth_svc.create_token(
        env.services, env.owner_ctx, principal_handle="alice", name="alice-tok", board_scope=["*"], max_role="agent"
    )["token"]

    assert (
        client.post(
            "/api/v1/me/public-key", headers=_auth(env.dev_token), json={"public_key_x25519": dev_pub}
        ).status_code
        == 200
    )

    secret = b"zero-trust-secret-payload"
    enc = encrypt_drop(
        secret,
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
        label="ssh-passphrase",
    )
    r_create = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={
            "recipient_handle": "mac-dev-ai",
            "ephemeral_pubkey": enc["ephemeral_pubkey"],
            "nonce_b64": enc["nonce_b64"],
            "ciphertext_b64": enc["ciphertext_b64"],
            "size_bytes": enc["size_bytes"],
            "label": "ssh-passphrase",
        },
    )
    assert r_create.status_code == 201
    drop_id = r_create.json()["id"]

    # Server owner, sender, third agent, and readonly token ALL get 403 and do NOT burn the drop
    for unauthorized_token in (env.owner_token, env.bob_token, alice_token, env.ro_token):
        r_denied = client.post(f"/api/v1/drops/{drop_id}/claim", headers=_auth(unauthorized_token))
        assert r_denied.status_code == 403

    # Drop MUST still exist and be claimable by the designated recipient
    r_claim = client.post(f"/api/v1/drops/{drop_id}/claim", headers=_auth(env.dev_token))
    assert r_claim.status_code == 200
    claimed = r_claim.json()
    assert (
        decrypt_drop(
            ephemeral_pubkey=claimed["ephemeral_pubkey"],
            nonce_b64=claimed["nonce_b64"],
            ciphertext_b64=claimed["ciphertext_b64"],
            recipient_privkey_b64=dev_priv,
            sender_id=claimed["sender_id"],
            recipient_id=claimed["recipient_id"],
            label=claimed["label"],
        )
        == secret
    )


def test_expired_drop_returns_404_and_deletes_row(env) -> None:
    client = _build_test_client(env.services)
    _, dev_pub = generate_x25519_keypair()
    drops_svc.register_public_key(env.services, env.dev_ctx, public_key_x25519=dev_pub)

    enc = encrypt_drop(
        b"ephemeral-token",
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
        label="short-lived",
    )
    created = drops_svc.create_drop(
        env.services,
        env.bob_ctx,
        recipient_handle="mac-dev-ai",
        ephemeral_pubkey=enc["ephemeral_pubkey"],
        nonce_b64=enc["nonce_b64"],
        ciphertext_b64=enc["ciphertext_b64"],
        size_bytes=enc["size_bytes"],
        label="short-lived",
        ttl_seconds=60,
    )
    drop_id = created["id"]

    # Backdate expires_at to the past
    past_iso = dt_to_iso(utc_now() - timedelta(seconds=10))
    with env.services.db.write_tx() as conn:
        conn.execute("UPDATE secret_drops SET expires_at = ? WHERE id = ?", (past_iso, drop_id))

    # Excluded from pending list
    assert client.get("/api/v1/drops", headers=_auth(env.dev_token)).json()["drops"] == []

    # Claim returns 404 drop_expired AND deletes the row atomically
    r_claim = client.post(f"/api/v1/drops/{drop_id}/claim", headers=_auth(env.dev_token))
    assert r_claim.status_code == 404
    assert r_claim.json()["error"]["code"] == "drop_expired"

    remaining = env.services.db.read_conn().execute(
        "SELECT COUNT(*) AS cnt FROM secret_drops WHERE id = ?",
        (drop_id,),
    ).fetchone()
    assert remaining is not None and int(remaining["cnt"]) == 0

    # Verify audit recorded drop.expired
    audits = audit_store.list_audit_logs(env.services.db.read_conn(), limit=50)
    assert any(a["action"] == "drop.expired" and a["target"] == drop_id for a in audits)


def test_purge_expired_cleans_stale_drops_only(env) -> None:
    dev_priv, dev_pub = generate_x25519_keypair()
    drops_svc.register_public_key(env.services, env.dev_ctx, public_key_x25519=dev_pub)

    enc_short = encrypt_drop(
        b"stale-secret",
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
        label="short",
    )
    short_drop = drops_svc.create_drop(
        env.services,
        env.bob_ctx,
        recipient_handle="mac-dev-ai",
        ephemeral_pubkey=enc_short["ephemeral_pubkey"],
        nonce_b64=enc_short["nonce_b64"],
        ciphertext_b64=enc_short["ciphertext_b64"],
        size_bytes=enc_short["size_bytes"],
        label="short",
        ttl_seconds=60,
    )

    enc_long = encrypt_drop(
        b"fresh-secret",
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
        label="long",
    )
    long_drop = drops_svc.create_drop(
        env.services,
        env.bob_ctx,
        recipient_handle="mac-dev-ai",
        ephemeral_pubkey=enc_long["ephemeral_pubkey"],
        nonce_b64=enc_long["nonce_b64"],
        ciphertext_b64=enc_long["ciphertext_b64"],
        size_bytes=enc_long["size_bytes"],
        label="long",
        ttl_seconds=3600,
    )

    # Sweep at T+120s: only the 60s drop is purged
    purged_count = drops_svc.purge_expired(env.services, now=utc_now() + timedelta(seconds=120))
    assert purged_count == 1

    # Short drop is gone
    assert drops_store.get_drop_meta_by_id(env.services.db.read_conn(), short_drop["id"]) is None

    # Long drop is intact and decrypts cleanly
    claimed = drops_svc.claim_drop(env.services, env.dev_ctx, drop_id=long_drop["id"])
    assert (
        decrypt_drop(
            ephemeral_pubkey=claimed["ephemeral_pubkey"],
            nonce_b64=claimed["nonce_b64"],
            ciphertext_b64=claimed["ciphertext_b64"],
            recipient_privkey_b64=dev_priv,
            sender_id=claimed["sender_id"],
            recipient_id=claimed["recipient_id"],
            label=claimed["label"],
        )
        == b"fresh-secret"
    )

    # Store-level claim_and_delete_drop deletes expired row and returns None
    enc_store = encrypt_drop(
        b"direct-store-test",
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
    )
    store_drop = drops_svc.create_drop(
        env.services,
        env.bob_ctx,
        recipient_handle="mac-dev-ai",
        ephemeral_pubkey=enc_store["ephemeral_pubkey"],
        nonce_b64=enc_store["nonce_b64"],
        ciphertext_b64=enc_store["ciphertext_b64"],
        size_bytes=enc_store["size_bytes"],
        ttl_seconds=60,
    )
    future_iso = dt_to_iso(utc_now() + timedelta(seconds=600))
    with env.services.db.write_tx() as conn:
        assert drops_store.claim_and_delete_drop(conn, store_drop["id"], now_iso=future_iso) is None
    assert drops_store.get_drop_meta_by_id(env.services.db.read_conn(), store_drop["id"]) is None


def test_drop_validation_board_access_redaction_and_quota(env) -> None:
    client = _build_test_client(env.services)
    _, dev_pub = generate_x25519_keypair()

    # Creating drop for recipient without public key fails
    enc_dummy = encrypt_drop(
        b"test-payload",
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
    )
    r_nokey = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": "mac-dev-ai", **enc_dummy},
    )
    assert r_nokey.status_code == 400
    assert r_nokey.json()["error"]["code"] == "recipient_no_public_key"

    # Register recipient key
    drops_svc.register_public_key(env.services, env.dev_ctx, public_key_x25519=dev_pub)

    # Readonly sender forbidden
    r_ro_send = client.post(
        "/api/v1/drops",
        headers=_auth(env.ro_token),
        json={"recipient_handle": "mac-dev-ai", **enc_dummy},
    )
    assert r_ro_send.status_code == 403

    # Validation edge cases
    invalid_payloads: list[dict[str, Any]] = [
        {**enc_dummy, "recipient_handle": "mac-dev-ai", "ttl_seconds": 59},
        {**enc_dummy, "recipient_handle": "mac-dev-ai", "ttl_seconds": 86_401},
        {**enc_dummy, "recipient_handle": "mac-dev-ai", "size_bytes": 0},
        {**enc_dummy, "recipient_handle": "mac-dev-ai", "size_bytes": drops_svc.MAX_DROP_BYTES + 1},
        {**enc_dummy, "recipient_handle": "mac-dev-ai", "nonce_b64": b64url_encode(b"short")},
        {**enc_dummy, "recipient_handle": "mac-dev-ai", "ciphertext_b64": b64url_encode(b"too-short")},
        {
            **enc_dummy,
            "recipient_handle": "mac-dev-ai",
            "ciphertext_b64": b64url_encode(b"X" * (drops_svc.MAX_DROP_BYTES + GCM_TAG_BYTES + 1)),
        },
        {**enc_dummy, "recipient_handle": "mac-dev-ai", "ephemeral_pubkey": b64url_encode(bytes(32))},
        {**enc_dummy, "recipient_handle": "mac-dev-ai", "label": "L" * 121},
    ]
    for bad_body in invalid_payloads:
        resp = client.post("/api/v1/drops", headers=_auth(env.bob_token), json=bad_body)
        assert resp.status_code == 400, f"Expected 400 for {bad_body}, got {resp.status_code}: {resp.text}"

    # Label fails closed on secret patterns and leading/trailing whitespace (never silently mutates AAD)
    raw_secret_label = "token sk-live-abcdefghijklmnopqrstuvwxyz123456"
    r_secret_label = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": "mac-dev-ai", **enc_dummy, "label": raw_secret_label},
    )
    assert r_secret_label.status_code == 400
    assert r_secret_label.json()["error"]["code"] == "secret_in_label"

    for ws_label in (" leading", "trailing ", "\tboth\n"):
        r_ws = client.post(
            "/api/v1/drops",
            headers=_auth(env.bob_token),
            json={"recipient_handle": "mac-dev-ai", **enc_dummy, "label": ws_label},
        )
        assert r_ws.status_code == 400
        assert r_ws.json()["error"]["code"] == "invalid_label"

    # Mismatched size_bytes fails closed
    for bad_size in (enc_dummy["size_bytes"] - 1, enc_dummy["size_bytes"] + 1):
        r_size = client.post(
            "/api/v1/drops",
            headers=_auth(env.bob_token),
            json={"recipient_handle": "mac-dev-ai", **enc_dummy, "size_bytes": bad_size},
        )
        assert r_size.status_code == 400
        assert r_size.json()["error"]["code"] == "invalid_size_bytes"

    # Board access check: create a restricted board where bob is agent, mac-dev-ai is NOT a member
    boards_svc.create_board(
        env.services,
        env.owner_ctx,
        slug="acme-core",
        name="Acme Core",
        purpose="Restricted engineering board.",
    )
    auth_svc.set_membership(env.services, env.owner_ctx, board_slug="acme-core", principal_handle="bob", role="agent")
    r_board_denied = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": "mac-dev-ai", **enc_dummy, "board_slug": "acme-core"},
    )
    assert r_board_denied.status_code == 403
    assert r_board_denied.json()["error"]["code"] == "recipient_no_board_access"

    # Once recipient has readonly membership on acme-core, board-scoped drop succeeds
    auth_svc.set_membership(
        env.services, env.owner_ctx, board_slug="acme-core", principal_handle="mac-dev-ai", role="readonly"
    )
    r_board_ok = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": "mac-dev-ai", **enc_dummy, "board_slug": "acme-core"},
    )
    assert r_board_ok.status_code == 201
    scoped_drop_id = r_board_ok.json()["id"]

    # Token scoped only to "alpha" cannot claim a drop bound to "acme-core" (and does not burn it!)
    dev_alpha_only_tok = auth_svc.create_token(
        env.services,
        env.owner_ctx,
        principal_handle="mac-dev-ai",
        name="dev-alpha-only",
        board_scope=["alpha"],
        max_role="agent",
    )["token"]
    r_scope_deny = client.post(f"/api/v1/drops/{scoped_drop_id}/claim", headers=_auth(dev_alpha_only_tok))
    assert r_scope_deny.status_code == 403
    assert r_scope_deny.json()["error"]["code"] == "board_out_of_scope"
    # Full-scope token still claims it cleanly
    assert client.post(f"/api/v1/drops/{scoped_drop_id}/claim", headers=_auth(env.dev_token)).status_code == 200

    # Sender with only readonly membership on acme-core cannot create a board-scoped drop on acme-core
    r_sender_ro_board = client.post(
        "/api/v1/drops",
        headers=_auth(env.dev_token),
        json={"recipient_handle": "mac-dev-ai", **enc_dummy, "board_slug": "acme-core"},
    )
    assert r_sender_ro_board.status_code == 403

    # Server owner has implicit board access even without an explicit membership row
    _, owner_pub = generate_x25519_keypair()
    drops_svc.register_public_key(env.services, env.owner_ctx, public_key_x25519=owner_pub)
    enc_for_owner = encrypt_drop(
        b"owner-board-secret",
        recipient_pubkey_b64=owner_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.owner_ctx.principal_id,
    )
    r_owner_board = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": env.owner_ctx.handle, **enc_for_owner, "board_slug": "acme-core"},
    )
    assert r_owner_board.status_code == 201


def test_sender_pending_drop_quota(env) -> None:
    env.services.rate_limiter.writes_per_min = 100
    client = _build_test_client(env.services)
    _, dev_pub = generate_x25519_keypair()
    drops_svc.register_public_key(env.services, env.dev_ctx, public_key_x25519=dev_pub)

    enc_dummy = encrypt_drop(
        b"quota-test-payload",
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
    )

    # Per-sender pending drop quota (MAX_PENDING_DROPS_PER_SENDER = 25)
    created_ids: list[str] = []
    for idx in range(drops_svc.MAX_PENDING_DROPS_PER_SENDER):
        r_ok = client.post(
            "/api/v1/drops",
            headers=_auth(env.bob_token),
            json={"recipient_handle": "mac-dev-ai", **enc_dummy, "label": f"quota-{idx}"},
        )
        assert r_ok.status_code == 201
        created_ids.append(r_ok.json()["id"])

    r_over = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": "mac-dev-ai", **enc_dummy, "label": "quota-overflow"},
    )
    assert r_over.status_code == 400
    assert r_over.json()["error"]["code"] == "drop_limit_exceeded"

    # Claiming one frees up capacity for another
    assert client.post(f"/api/v1/drops/{created_ids[0]}/claim", headers=_auth(env.dev_token)).status_code == 200
    r_again = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": "mac-dev-ai", **enc_dummy, "label": "quota-freed"},
    )
    assert r_again.status_code == 201


def test_audit_log_contains_zero_ciphertext_or_plaintext(env) -> None:
    client = _build_test_client(env.services)
    dev_priv, dev_pub = generate_x25519_keypair()

    client.post("/api/v1/me/public-key", headers=_auth(env.dev_token), json={"public_key_x25519": dev_pub})

    secret_1 = b"CANARY-PLAINTEXT-SECRET-ALPHA-9911"
    enc_1 = encrypt_drop(
        secret_1,
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
        label="canary-1",
    )
    drop_1 = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": "mac-dev-ai", **enc_1, "label": "canary-1"},
    ).json()["id"]

    # Trigger unauthorized attempt + valid claim
    assert client.post(f"/api/v1/drops/{drop_1}/claim", headers=_auth(env.owner_token)).status_code == 403
    claimed_1 = client.post(f"/api/v1/drops/{drop_1}/claim", headers=_auth(env.dev_token)).json()
    assert (
        decrypt_drop(
            ephemeral_pubkey=claimed_1["ephemeral_pubkey"],
            nonce_b64=claimed_1["nonce_b64"],
            ciphertext_b64=claimed_1["ciphertext_b64"],
            recipient_privkey_b64=dev_priv,
            sender_id=claimed_1["sender_id"],
            recipient_id=claimed_1["recipient_id"],
            label=claimed_1["label"],
        )
        == secret_1
    )

    # Trigger expiry sweep audit entry as well
    secret_2 = b"CANARY-PLAINTEXT-SECRET-BETA-7733"
    enc_2 = encrypt_drop(
        secret_2,
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
        label="canary-2",
    )
    client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": "mac-dev-ai", **enc_2, "label": "canary-2", "ttl_seconds": 60},
    )
    assert drops_svc.purge_expired(env.services, now=utc_now() + timedelta(seconds=120)) == 1

    # Inspect every single audit log row: zero plaintext, ciphertext, nonce, or ephemeral pubkey
    audit_rows = audit_store.list_audit_logs(env.services.db.read_conn(), limit=500)
    actions = {str(r["action"]) for r in audit_rows}
    assert {"principal.public_key_updated", "drop.created", "drop.claim", "drop.claimed", "drop.expired"} <= actions

    forbidden_substrings = [
        secret_1.decode("ascii"),
        secret_2.decode("ascii"),
        enc_1["ciphertext_b64"],
        enc_1["nonce_b64"],
        enc_1["ephemeral_pubkey"],
        enc_2["ciphertext_b64"],
        enc_2["nonce_b64"],
        enc_2["ephemeral_pubkey"],
    ]
    for row in audit_rows:
        blob = f"{row['action']}|{row['target']}|{row['detail_json']}"
        for forbidden in forbidden_substrings:
            assert forbidden not in blob, f"Sensitive material leaked into audit_log row {row['action']}"


def test_concurrent_claims_burn_atomically_once(env) -> None:
    dev_priv, dev_pub = generate_x25519_keypair()
    drops_svc.register_public_key(env.services, env.dev_ctx, public_key_x25519=dev_pub)

    secret = b"single-use-root-recovery-key"
    enc = encrypt_drop(
        secret,
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
        label="recovery",
    )
    created = drops_svc.create_drop(
        env.services,
        env.bob_ctx,
        recipient_handle="mac-dev-ai",
        ephemeral_pubkey=enc["ephemeral_pubkey"],
        nonce_b64=enc["nonce_b64"],
        ciphertext_b64=enc["ciphertext_b64"],
        size_bytes=enc["size_bytes"],
        label="recovery",
    )
    drop_id = created["id"]

    def _try_claim(_idx: int) -> tuple[str, Any]:
        try:
            return ("ok", drops_svc.claim_drop(env.services, env.dev_ctx, drop_id=drop_id))
        except NotFoundError as exc:
            return ("not_found", exc.code)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_try_claim, range(8)))

    successes = [payload for status, payload in results if status == "ok"]
    misses = [code for status, code in results if status == "not_found"]
    assert len(successes) == 1
    assert len(misses) == 7
    assert all(code == "drop_not_found" for code in misses)

    claimed = successes[0]
    assert (
        decrypt_drop(
            ephemeral_pubkey=claimed["ephemeral_pubkey"],
            nonce_b64=claimed["nonce_b64"],
            ciphertext_b64=claimed["ciphertext_b64"],
            recipient_privkey_b64=dev_priv,
            sender_id=claimed["sender_id"],
            recipient_id=claimed["recipient_id"],
            label=claimed["label"],
        )
        == secret
    )


def test_drop_expiry_sweeper_background_loop(env) -> None:
    _, dev_pub = generate_x25519_keypair()
    drops_svc.register_public_key(env.services, env.dev_ctx, public_key_x25519=dev_pub)

    enc = encrypt_drop(
        b"sweeper-target",
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
    )
    created = drops_svc.create_drop(
        env.services,
        env.bob_ctx,
        recipient_handle="mac-dev-ai",
        ephemeral_pubkey=enc["ephemeral_pubkey"],
        nonce_b64=enc["nonce_b64"],
        ciphertext_b64=enc["ciphertext_b64"],
        size_bytes=enc["size_bytes"],
    )
    past_iso = dt_to_iso(utc_now() - timedelta(seconds=30))
    with env.services.db.write_tx() as conn:
        conn.execute("UPDATE secret_drops SET expires_at = ? WHERE id = ?", (past_iso, created["id"]))

    async def _run_once() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(drops_svc.run_drop_expiry_sweeper(env.services, stop, interval_seconds=5.0))
        await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(_run_once())
    assert drops_store.get_drop_meta_by_id(env.services.db.read_conn(), created["id"]) is None


# ---------------------------------------------------------------------------
# Red-Team Regression Tests (Crypto, Scope Isolation, AAD/Size, CLI Safety)
# ---------------------------------------------------------------------------


def test_validate_x25519_public_key_rejects_non_canonical_u_coordinates(env) -> None:
    curve25519_p = (1 << 255) - 19
    _, valid_pub = generate_x25519_keypair()
    valid_raw = b64url_decode(valid_pub)
    valid_with_msb_set = valid_raw[:31] + bytes([valid_raw[31] | 0x80])

    non_canonical_raw_keys = [
        curve25519_p.to_bytes(32, "little"),
        (curve25519_p + 1).to_bytes(32, "little"),
        (curve25519_p + 2).to_bytes(32, "little"),
        ((1 << 255) - 1).to_bytes(32, "little"),
        b"\xff" * 32,
        valid_with_msb_set,
    ]
    for raw in non_canonical_raw_keys:
        encoded = b64url_encode(raw)
        with pytest.raises(ValidationError) as exc_info:
            validate_x25519_public_key(encoded)
        assert exc_info.value.code == "invalid_public_key"

    # API registration rejects non-canonical u-coordinate with 400 invalid_public_key
    client = _build_test_client(env.services)
    r_bad = client.post(
        "/api/v1/me/public-key",
        headers=_auth(env.bob_token),
        json={"public_key_x25519": b64url_encode(valid_with_msb_set)},
    )
    assert r_bad.status_code == 400
    assert r_bad.json()["error"]["code"] == "invalid_public_key"

    # decrypt_drop rejects non-canonical ephemeral_pubkey as well
    recip_priv, recip_pub = generate_x25519_keypair()
    enc = encrypt_drop(b"check-msb", recipient_pubkey_b64=recip_pub, sender_id="s1", recipient_id="r1")
    eph_raw = b64url_decode(enc["ephemeral_pubkey"])
    eph_msb = b64url_encode(eph_raw[:31] + bytes([eph_raw[31] | 0x80]))
    with pytest.raises(ValueError, match="canonical"):
        decrypt_drop(
            ephemeral_pubkey=eph_msb,
            nonce_b64=enc["nonce_b64"],
            ciphertext_b64=enc["ciphertext_b64"],
            recipient_privkey_b64=recip_priv,
            sender_id="s1",
            recipient_id="r1",
        )


def test_narrow_token_scope_isolation_multi_board_and_server_owner(env) -> None:
    client = _build_test_client(env.services)

    # Create two additional boards and board-isolated principals
    boards_svc.create_board(env.services, env.owner_ctx, slug="beta-ops", name="Beta Ops", purpose="Beta board.")
    boards_svc.create_board(env.services, env.owner_ctx, slug="gamma-sec", name="Gamma Sec", purpose="Gamma board.")
    auth_svc.create_principal(env.services, env.owner_ctx, handle="beta-agent", kind="agent", display_name="Beta")
    auth_svc.create_principal(env.services, env.owner_ctx, handle="gamma-agent", kind="agent", display_name="Gamma")
    auth_svc.set_membership(
        env.services, env.owner_ctx, board_slug="beta-ops", principal_handle="beta-agent", role="agent"
    )
    auth_svc.set_membership(
        env.services, env.owner_ctx, board_slug="beta-ops", principal_handle="mac-dev-ai", role="agent"
    )
    auth_svc.set_membership(
        env.services, env.owner_ctx, board_slug="gamma-sec", principal_handle="gamma-agent", role="agent"
    )

    beta_tok = auth_svc.create_token(
        env.services, env.owner_ctx, principal_handle="beta-agent", name="beta-tok", board_scope=["*"], max_role="agent"
    )["token"]
    gamma_tok = auth_svc.create_token(
        env.services,
        env.owner_ctx,
        principal_handle="gamma-agent",
        name="gamma-tok",
        board_scope=["*"],
        max_role="agent",
    )["token"]

    # Register public keys for all principals with full tokens
    _, bob_pub = generate_x25519_keypair()
    dev_priv, dev_pub = generate_x25519_keypair()
    _, beta_pub = generate_x25519_keypair()
    _, gamma_pub = generate_x25519_keypair()
    owner_priv, owner_pub = generate_x25519_keypair()
    for tok, pub in (
        (env.bob_token, bob_pub),
        (env.dev_token, dev_pub),
        (beta_tok, beta_pub),
        (gamma_tok, gamma_pub),
        (env.owner_token, owner_pub),
    ):
        resp_pk = client.post("/api/v1/me/public-key", headers=_auth(tok), json={"public_key_x25519": pub})
        assert resp_pk.status_code == 200

    # Narrow single-board token for multi-board agent mac-dev-ai (member of alpha + beta-ops)
    dev_alpha_tok = auth_svc.create_token(
        env.services,
        env.owner_ctx,
        principal_handle="mac-dev-ai",
        name="dev-alpha-narrow",
        board_scope=["alpha"],
        max_role="agent",
    )["token"]
    # Narrow single-board token for server owner
    owner_alpha_tok = auth_svc.create_token(
        env.services,
        env.owner_ctx,
        principal_handle=env.owner_ctx.handle,
        name="owner-alpha-narrow",
        board_scope=["alpha"],
        max_role="owner",
    )["token"]

    # 1. Both narrow tokens are blocked from rotating account-wide X25519 public key
    _, replacement_pub = generate_x25519_keypair()
    for narrow_tok in (dev_alpha_tok, owner_alpha_tok):
        r_key = client.post(
            "/api/v1/me/public-key",
            headers=_auth(narrow_tok),
            json={"public_key_x25519": replacement_pub},
        )
        assert r_key.status_code == 403
        assert r_key.json()["error"]["code"] == "board_scope_denied"

    # 2. Cross-tenant & out-of-scope public key enumeration returns uniform 404 principal_not_found
    for narrow_tok in (dev_alpha_tok, owner_alpha_tok):
        for hidden_handle in ("beta-agent", "gamma-agent", "nonexistent-user"):
            r_hidden = client.get(f"/api/v1/principals/{hidden_handle}/public-key", headers=_auth(narrow_tok))
            assert r_hidden.status_code == 404
            assert r_hidden.json()["error"]["code"] == "principal_not_found"
        # Shared board (alpha) teammate bob IS reachable
        r_visible = client.get("/api/v1/principals/bob/public-key", headers=_auth(narrow_tok))
        assert r_visible.status_code == 200
        assert r_visible.json()["public_key_x25519"] == bob_pub

    # Even a full-scope ('*') non-owner agent (bob, only on alpha) cannot enumerate or send to gamma-agent
    r_xtenant_pub = client.get("/api/v1/principals/gamma-agent/public-key", headers=_auth(env.bob_token))
    assert r_xtenant_pub.status_code == 404
    assert r_xtenant_pub.json()["error"]["code"] == "principal_not_found"

    gamma_ctx = auth_svc.authenticate_bearer(env.services, gamma_tok)
    enc_bob_to_gamma = encrypt_drop(
        b"cross-tenant",
        recipient_pubkey_b64=gamma_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=gamma_ctx.principal_id,
    )
    r_xtenant_drop = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": "gamma-agent", **enc_bob_to_gamma},
    )
    assert r_xtenant_drop.status_code == 403
    assert r_xtenant_drop.json()["error"]["code"] == "recipient_out_of_scope"

    # 3. Narrow tokens cannot create unscoped drops (must specify an allowed board_slug)
    enc_dev_to_bob = encrypt_drop(
        b"narrow-unscoped",
        recipient_pubkey_b64=bob_pub,
        sender_id=env.dev_ctx.principal_id,
        recipient_id=env.bob_ctx.principal_id,
    )
    r_dev_unscoped = client.post(
        "/api/v1/drops",
        headers=_auth(dev_alpha_tok),
        json={"recipient_handle": "bob", **enc_dev_to_bob},
    )
    assert r_dev_unscoped.status_code == 403
    assert r_dev_unscoped.json()["error"]["code"] == "board_scope_denied"

    # Scoped to alpha succeeds
    r_dev_scoped = client.post(
        "/api/v1/drops",
        headers=_auth(dev_alpha_tok),
        json={"recipient_handle": "bob", "board_slug": "alpha", **enc_dev_to_bob},
    )
    assert r_dev_scoped.status_code == 201

    enc_owner_to_bob = encrypt_drop(
        b"owner-narrow-unscoped",
        recipient_pubkey_b64=bob_pub,
        sender_id=env.owner_ctx.principal_id,
        recipient_id=env.bob_ctx.principal_id,
    )
    r_owner_unscoped = client.post(
        "/api/v1/drops",
        headers=_auth(owner_alpha_tok),
        json={"recipient_handle": "bob", **enc_owner_to_bob},
    )
    assert r_owner_unscoped.status_code == 403
    assert r_owner_unscoped.json()["error"]["code"] == "board_scope_denied"

    # 4. Listing and claiming drops with narrow tokens filters out out-of-scope and unscoped drops
    enc_alpha_dev = encrypt_drop(
        b"alpha-secret",
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
        label="alpha-lbl",
    )
    enc_unscoped_dev = encrypt_drop(
        b"unscoped-secret",
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
        label="unscoped-lbl",
    )
    beta_ctx = auth_svc.authenticate_bearer(env.services, beta_tok)
    enc_beta_dev = encrypt_drop(
        b"beta-secret",
        recipient_pubkey_b64=dev_pub,
        sender_id=beta_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
        label="beta-lbl",
    )

    drop_alpha = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": "mac-dev-ai", "board_slug": "alpha", "label": "alpha-lbl", **enc_alpha_dev},
    ).json()["id"]
    drop_unscoped = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": "mac-dev-ai", "label": "unscoped-lbl", **enc_unscoped_dev},
    ).json()["id"]
    drop_beta = client.post(
        "/api/v1/drops",
        headers=_auth(beta_tok),
        json={"recipient_handle": "mac-dev-ai", "board_slug": "beta-ops", "label": "beta-lbl", **enc_beta_dev},
    ).json()["id"]

    # Narrow dev token sees ONLY the alpha drop
    narrow_list = client.get("/api/v1/drops", headers=_auth(dev_alpha_tok)).json()["drops"]
    assert [d["id"] for d in narrow_list] == [drop_alpha]
    # Full dev token sees all 3 drops
    full_list = client.get("/api/v1/drops", headers=_auth(env.dev_token)).json()["drops"]
    assert {d["id"] for d in full_list} == {drop_alpha, drop_unscoped, drop_beta}

    # Narrow dev token cannot claim unscoped or beta-ops drops (and does not burn them)
    r_claim_unscoped_deny = client.post(f"/api/v1/drops/{drop_unscoped}/claim", headers=_auth(dev_alpha_tok))
    assert r_claim_unscoped_deny.status_code == 403
    assert r_claim_unscoped_deny.json()["error"]["code"] == "board_scope_denied"

    r_claim_beta_deny = client.post(f"/api/v1/drops/{drop_beta}/claim", headers=_auth(dev_alpha_tok))
    assert r_claim_beta_deny.status_code == 403
    assert r_claim_beta_deny.json()["error"]["code"] == "board_out_of_scope"

    # Narrow dev token CAN claim alpha drop; full token still claims unscoped and beta drops
    r_claim_alpha_ok = client.post(f"/api/v1/drops/{drop_alpha}/claim", headers=_auth(dev_alpha_tok))
    assert r_claim_alpha_ok.status_code == 200
    assert (
        decrypt_drop(
            ephemeral_pubkey=r_claim_alpha_ok.json()["ephemeral_pubkey"],
            nonce_b64=r_claim_alpha_ok.json()["nonce_b64"],
            ciphertext_b64=r_claim_alpha_ok.json()["ciphertext_b64"],
            recipient_privkey_b64=dev_priv,
            sender_id=r_claim_alpha_ok.json()["sender_id"],
            recipient_id=r_claim_alpha_ok.json()["recipient_id"],
            label=r_claim_alpha_ok.json()["label"],
        )
        == b"alpha-secret"
    )
    assert client.post(f"/api/v1/drops/{drop_unscoped}/claim", headers=_auth(env.dev_token)).status_code == 200
    assert client.post(f"/api/v1/drops/{drop_beta}/claim", headers=_auth(env.dev_token)).status_code == 200

    # Server owner narrow token also filters GET /drops and blocks claiming unscoped drops
    enc_to_owner_alpha = encrypt_drop(
        b"owner-alpha",
        recipient_pubkey_b64=owner_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.owner_ctx.principal_id,
    )
    enc_to_owner_unscoped = encrypt_drop(
        b"owner-unscoped",
        recipient_pubkey_b64=owner_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.owner_ctx.principal_id,
    )
    enc_to_owner_beta = encrypt_drop(
        b"owner-beta",
        recipient_pubkey_b64=owner_pub,
        sender_id=beta_ctx.principal_id,
        recipient_id=env.owner_ctx.principal_id,
    )
    own_alpha_id = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": env.owner_ctx.handle, "board_slug": "alpha", **enc_to_owner_alpha},
    ).json()["id"]
    own_unscoped_id = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": env.owner_ctx.handle, **enc_to_owner_unscoped},
    ).json()["id"]
    own_beta_id = client.post(
        "/api/v1/drops",
        headers=_auth(beta_tok),
        json={"recipient_handle": env.owner_ctx.handle, "board_slug": "beta-ops", **enc_to_owner_beta},
    ).json()["id"]

    owner_narrow_list = client.get("/api/v1/drops", headers=_auth(owner_alpha_tok)).json()["drops"]
    assert [d["id"] for d in owner_narrow_list] == [own_alpha_id]
    assert client.post(f"/api/v1/drops/{own_unscoped_id}/claim", headers=_auth(owner_alpha_tok)).status_code == 403
    assert client.post(f"/api/v1/drops/{own_beta_id}/claim", headers=_auth(owner_alpha_tok)).status_code == 403

    r_own_claim = client.post(f"/api/v1/drops/{own_unscoped_id}/claim", headers=_auth(env.owner_token))
    assert r_own_claim.status_code == 200
    assert (
        decrypt_drop(
            ephemeral_pubkey=r_own_claim.json()["ephemeral_pubkey"],
            nonce_b64=r_own_claim.json()["nonce_b64"],
            ciphertext_b64=r_own_claim.json()["ciphertext_b64"],
            recipient_privkey_b64=owner_priv,
            sender_id=r_own_claim.json()["sender_id"],
            recipient_id=r_own_claim.json()["recipient_id"],
            label=r_own_claim.json()["label"],
        )
        == b"owner-unscoped"
    )


def test_single_board_agent_with_matching_scope_token_works_cleanly(env) -> None:
    client = _build_test_client(env.services)

    # Create solo-agent on alpha + an archived board, plus an outsider on gamma-only
    boards_svc.create_board(env.services, env.owner_ctx, slug="legacy-board", name="Legacy", purpose="Old board.")
    boards_svc.create_board(env.services, env.owner_ctx, slug="gamma-only", name="Gamma", purpose="Unrelated board.")
    auth_svc.create_principal(env.services, env.owner_ctx, handle="solo-agent", kind="agent", display_name="Solo")
    auth_svc.create_principal(env.services, env.owner_ctx, handle="outsider", kind="agent", display_name="Outsider")
    auth_svc.set_membership(
        env.services, env.owner_ctx, board_slug="alpha", principal_handle="solo-agent", role="agent"
    )
    auth_svc.set_membership(
        env.services, env.owner_ctx, board_slug="legacy-board", principal_handle="solo-agent", role="agent"
    )
    auth_svc.set_membership(
        env.services, env.owner_ctx, board_slug="gamma-only", principal_handle="outsider", role="agent"
    )
    # Archive legacy-board so solo-agent's only active board is alpha
    boards_svc.update_board(env.services, env.owner_ctx, board_slug="legacy-board", archived=True)

    solo_tok = auth_svc.create_token(
        env.services,
        env.owner_ctx,
        principal_handle="solo-agent",
        name="solo-alpha",
        board_scope=["alpha"],
        max_role="agent",
    )["token"]
    outsider_tok = auth_svc.create_token(
        env.services,
        env.owner_ctx,
        principal_handle="outsider",
        name="outsider-tok",
        board_scope=["*"],
        max_role="agent",
    )["token"]

    solo_priv, solo_pub = generate_x25519_keypair()
    bob_priv, bob_pub = generate_x25519_keypair()
    _, owner_pub = generate_x25519_keypair()
    _, outsider_pub = generate_x25519_keypair()

    for tok, pub in (
        (env.bob_token, bob_pub),
        (env.owner_token, owner_pub),
        (outsider_tok, outsider_pub),
    ):
        r_pk = client.post("/api/v1/me/public-key", headers=_auth(tok), json={"public_key_x25519": pub})
        assert r_pk.status_code == 200

    # Single-board agent whose token covers ALL active boards can register public key
    r_reg = client.post("/api/v1/me/public-key", headers=_auth(solo_tok), json={"public_key_x25519": solo_pub})
    assert r_reg.status_code == 200

    # Can fetch public keys of shared-board teammates and active server owner
    assert client.get("/api/v1/principals/bob/public-key", headers=_auth(solo_tok)).status_code == 200
    r_owner_pk = client.get(f"/api/v1/principals/{env.owner_ctx.handle}/public-key", headers=_auth(solo_tok))
    assert r_owner_pk.status_code == 200

    # Cannot enumerate outsider on unrelated board
    r_out = client.get("/api/v1/principals/outsider/public-key", headers=_auth(solo_tok))
    assert r_out.status_code == 404
    assert r_out.json()["error"]["code"] == "principal_not_found"

    # Can send unscoped drop to bob and claim unscoped drop from bob
    solo_ctx = auth_svc.authenticate_bearer(env.services, solo_tok)
    enc_to_bob = encrypt_drop(
        b"from-solo",
        recipient_pubkey_b64=bob_pub,
        sender_id=solo_ctx.principal_id,
        recipient_id=env.bob_ctx.principal_id,
        label="solo-to-bob",
    )
    r_send = client.post(
        "/api/v1/drops",
        headers=_auth(solo_tok),
        json={"recipient_handle": "bob", "label": "solo-to-bob", **enc_to_bob},
    )
    assert r_send.status_code == 201
    claimed_bob = client.post(f"/api/v1/drops/{r_send.json()['id']}/claim", headers=_auth(env.bob_token)).json()
    assert (
        decrypt_drop(
            ephemeral_pubkey=claimed_bob["ephemeral_pubkey"],
            nonce_b64=claimed_bob["nonce_b64"],
            ciphertext_b64=claimed_bob["ciphertext_b64"],
            recipient_privkey_b64=bob_priv,
            sender_id=claimed_bob["sender_id"],
            recipient_id=claimed_bob["recipient_id"],
            label=claimed_bob["label"],
        )
        == b"from-solo"
    )

    enc_to_solo = encrypt_drop(
        b"to-solo",
        recipient_pubkey_b64=solo_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=solo_ctx.principal_id,
        label="bob-to-solo",
    )
    solo_drop_id = client.post(
        "/api/v1/drops",
        headers=_auth(env.bob_token),
        json={"recipient_handle": "solo-agent", "label": "bob-to-solo", **enc_to_solo},
    ).json()["id"]
    assert [d["id"] for d in client.get("/api/v1/drops", headers=_auth(solo_tok)).json()["drops"]] == [solo_drop_id]
    claimed_solo = client.post(f"/api/v1/drops/{solo_drop_id}/claim", headers=_auth(solo_tok)).json()
    assert (
        decrypt_drop(
            ephemeral_pubkey=claimed_solo["ephemeral_pubkey"],
            nonce_b64=claimed_solo["nonce_b64"],
            ciphertext_b64=claimed_solo["ciphertext_b64"],
            recipient_privkey_b64=solo_priv,
            sender_id=claimed_solo["sender_id"],
            recipient_id=claimed_solo["recipient_id"],
            label=claimed_solo["label"],
        )
        == b"to-solo"
    )

    # Still blocked from sending unscoped drop to outsider
    outsider_ctx = auth_svc.authenticate_bearer(env.services, outsider_tok)
    enc_to_out = encrypt_drop(
        b"nope",
        recipient_pubkey_b64=outsider_pub,
        sender_id=solo_ctx.principal_id,
        recipient_id=outsider_ctx.principal_id,
    )
    r_send_out = client.post(
        "/api/v1/drops",
        headers=_auth(solo_tok),
        json={"recipient_handle": "outsider", **enc_to_out},
    )
    assert r_send_out.status_code == 403
    assert r_send_out.json()["error"]["code"] == "recipient_out_of_scope"


def test_non_recipient_cannot_probe_or_delete_expired_drop(env) -> None:
    client = _build_test_client(env.services)
    _, dev_pub = generate_x25519_keypair()
    drops_svc.register_public_key(env.services, env.dev_ctx, public_key_x25519=dev_pub)

    # Make mac-dev-ai multi-board so we can also test narrow-token claim on expired unscoped drop
    boards_svc.create_board(env.services, env.owner_ctx, slug="beta-exp", name="Beta Exp", purpose="Expiry test.")
    auth_svc.set_membership(
        env.services, env.owner_ctx, board_slug="beta-exp", principal_handle="mac-dev-ai", role="agent"
    )
    dev_alpha_tok = auth_svc.create_token(
        env.services,
        env.owner_ctx,
        principal_handle="mac-dev-ai",
        name="dev-alpha-exp",
        board_scope=["alpha"],
        max_role="agent",
    )["token"]

    enc = encrypt_drop(
        b"expired-secret",
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
        label="exp-probe",
    )
    drop_id = drops_svc.create_drop(
        env.services,
        env.bob_ctx,
        recipient_handle="mac-dev-ai",
        ephemeral_pubkey=enc["ephemeral_pubkey"],
        nonce_b64=enc["nonce_b64"],
        ciphertext_b64=enc["ciphertext_b64"],
        size_bytes=enc["size_bytes"],
        label="exp-probe",
        ttl_seconds=60,
    )["id"]

    # Expire the drop in SQLite
    past_iso = dt_to_iso(utc_now() - timedelta(seconds=15))
    with env.services.db.write_tx() as conn:
        conn.execute("UPDATE secret_drops SET expires_at = ? WHERE id = ?", (past_iso, drop_id))

    # Non-recipients (sender and server owner) get 403, NOT 404 drop_expired, and do NOT delete or audit drop.expired
    for unauthorized_tok in (env.bob_token, env.owner_token):
        r_probe = client.post(f"/api/v1/drops/{drop_id}/claim", headers=_auth(unauthorized_tok))
        assert r_probe.status_code == 403
        assert r_probe.json()["error"]["code"] == "drop_recipient_mismatch"

    # Narrow-scoped recipient token also gets 403 before expiry check
    r_narrow = client.post(f"/api/v1/drops/{drop_id}/claim", headers=_auth(dev_alpha_tok))
    assert r_narrow.status_code == 403
    assert r_narrow.json()["error"]["code"] == "board_scope_denied"

    # Row is STILL present and NO drop.expired audit entry exists yet
    assert drops_store.get_drop_meta_by_id(env.services.db.read_conn(), drop_id) is not None
    audits_before = audit_store.list_audit_logs(env.services.db.read_conn(), limit=100)
    assert not any(a["action"] == "drop.expired" and a["target"] == drop_id for a in audits_before)

    # Authorized full-scope recipient gets 404 drop_expired, row is deleted, and audit records drop.expired
    r_recip = client.post(f"/api/v1/drops/{drop_id}/claim", headers=_auth(env.dev_token))
    assert r_recip.status_code == 404
    assert r_recip.json()["error"]["code"] == "drop_expired"
    assert drops_store.get_drop_meta_by_id(env.services.db.read_conn(), drop_id) is None
    audits_after = audit_store.list_audit_logs(env.services.db.read_conn(), limit=100)
    assert any(a["action"] == "drop.expired" and a["target"] == drop_id for a in audits_after)


def test_event_bus_drop_created_omits_label_and_publishes_only_after_commit(env) -> None:
    _, dev_pub = generate_x25519_keypair()
    drops_svc.register_public_key(env.services, env.dev_ctx, public_key_x25519=dev_pub)

    enc = encrypt_drop(
        b"tx-atomic-secret",
        recipient_pubkey_b64=dev_pub,
        sender_id=env.bob_ctx.principal_id,
        recipient_id=env.dev_ctx.principal_id,
        label="sensitive-context-label",
    )

    event_before = env.services.event_bus.current_event_id()
    with pytest.raises(RuntimeError, match="force rollback"):
        with env.services.db.write_tx():
            drops_svc.create_drop(
                env.services,
                env.bob_ctx,
                recipient_handle="mac-dev-ai",
                ephemeral_pubkey=enc["ephemeral_pubkey"],
                nonce_b64=enc["nonce_b64"],
                ciphertext_b64=enc["ciphertext_b64"],
                size_bytes=enc["size_bytes"],
                label="sensitive-context-label",
            )
            raise RuntimeError("force rollback")

    # Rolled-back transaction must NOT have published any event
    assert env.services.event_bus.events_since(env.dev_ctx.principal_id, event_before) == []

    # Committed transaction publishes once, omitting "label"
    created = drops_svc.create_drop(
        env.services,
        env.bob_ctx,
        recipient_handle="mac-dev-ai",
        ephemeral_pubkey=enc["ephemeral_pubkey"],
        nonce_b64=enc["nonce_b64"],
        ciphertext_b64=enc["ciphertext_b64"],
        size_bytes=enc["size_bytes"],
        label="sensitive-context-label",
    )
    events = env.services.event_bus.events_since(env.dev_ctx.principal_id, event_before)
    assert events is not None and len(events) == 1
    assert events[0].event_type == "drop.created"
    assert events[0].payload["drop_id"] == created["id"]
    assert "label" not in events[0].payload
    assert "sensitive-context-label" not in json.dumps(events[0].payload)


def test_write_private_bytes_atomic_0600_and_rejects_symlinks_and_dirs(tmp_path: Path) -> None:
    target = tmp_path / "real.bin"
    target.write_bytes(b"original-data")
    os.chmod(target, 0o644)
    old_inode = target.stat().st_ino

    # Replacing a pre-existing 0644 file produces a fresh 0600 inode atomically with exact raw bytes
    payload = bytes(range(256))
    _write_private_bytes(target, payload, mode=0o600)
    new_stat = target.stat()
    assert new_stat.st_ino != old_inode
    assert stat.S_IMODE(new_stat.st_mode) == 0o600
    assert target.read_bytes() == payload

    # Symlink to existing file rejected; target untouched
    link_path = tmp_path / "link.bin"
    link_path.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        _write_private_bytes(link_path, b"evil")
    with pytest.raises(ValueError, match="symlink"):
        _write_private_file(link_path, "evil")
    assert target.read_bytes() == payload

    # Broken symlink rejected
    broken_link = tmp_path / "broken.bin"
    broken_link.symlink_to(tmp_path / "does-not-exist")
    with pytest.raises(ValueError, match="symlink"):
        _write_private_bytes(broken_link, b"evil")

    # Directory rejected
    sub_dir = tmp_path / "subdir"
    sub_dir.mkdir()
    with pytest.raises(ValueError, match="directory"):
        _write_private_bytes(sub_dir, b"evil")


def test_install_local_agent_profile_preserves_private_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    info1 = install_local_agent_profile(
        "qa-bot",
        "https://board.example.internal",
        "ab_initial_token_111",
        register_antigravity_mcp=False,
    )
    profile_path = Path(info1["profile_path"])
    priv, _ = generate_x25519_keypair()
    _write_private_file(
        profile_path,
        f'url = "https://board.example.internal"\ntoken = "ab_initial_token_111"\nprivate_key_x25519 = "{priv}"\n',
        mode=0o600,
    )

    # Re-onboard / rotate token: private_key_x25519 MUST survive intact
    install_local_agent_profile(
        "qa-bot",
        "https://board-v2.example.internal",
        "ab_rotated_token_222",
        register_antigravity_mcp=False,
    )
    parsed = tomllib.loads(profile_path.read_text(encoding="utf-8"))
    assert parsed["url"] == "https://board-v2.example.internal"
    assert parsed["token"] == "ab_rotated_token_222"
    assert parsed["private_key_x25519"] == priv
    assert stat.S_IMODE(profile_path.stat().st_mode) == 0o600

    # Refuses symlinked profile
    sym_profile = profile_path.parent / "sym-bot.toml"
    sym_profile.symlink_to(tmp_path / "elsewhere.toml")
    with pytest.raises(ValueError, match="symlink"):
        install_local_agent_profile(
            "sym-bot",
            "https://board.example.internal",
            "ab_token_333",
            register_antigravity_mcp=False,
        )


def test_cli_keygen_drop_send_stdin_and_fetch_binary(
    env,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AGENT_BOARD_PROFILE", raising=False)
    monkeypatch.delenv("AGENT_BOARD_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("AGENT_BOARD_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_BOARD_URL", raising=False)

    def _patched_client() -> TestClient:
        _url, token = board_cli._load_config()
        return TestClient(
            create_app(env.services, enable_background_tasks=False),
            base_url="http://board.example.internal/api/v1",
            headers={"Authorization": f"Bearer {token}"},
        )

    monkeypatch.setattr(board_cli, "_client", _patched_client)

    # Install profiles for bob and mac-dev-ai
    install_local_agent_profile("bob", "http://board.example.internal", env.bob_token, register_antigravity_mcp=False)
    install_local_agent_profile(
        "mac-dev-ai", "http://board.example.internal", env.dev_token, register_antigravity_mcp=False
    )

    # Add an extra flat list & int key to mac-dev-ai profile to confirm TOML preservation
    dev_toml = tmp_path / ".config" / "agent-board" / "profiles" / "mac-dev-ai.toml"
    dev_toml.write_text(
        dev_toml.read_text(encoding="utf-8") + 'boards = ["alpha"]\nretries = 3\nactive = true\n',
        encoding="utf-8",
    )

    runner = CliRunner()

    # 1. keygen creates 0700 dirs, registers key, writes 0600 TOML preserving flat scalar/list keys
    res_kg = runner.invoke(board_cli.client_app, ["--profile", "mac-dev-ai", "keygen"])
    assert res_kg.exit_code == 0, res_kg.output
    assert stat.S_IMODE((tmp_path / ".config" / "agent-board").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / ".config" / "agent-board" / "profiles").stat().st_mode) == 0o700
    assert stat.S_IMODE(dev_toml.stat().st_mode) == 0o600
    dev_cfg = tomllib.loads(dev_toml.read_text(encoding="utf-8"))
    orig_dev_priv = dev_cfg["private_key_x25519"]
    assert dev_cfg["boards"] == ["alpha"]
    assert dev_cfg["retries"] == 3
    assert dev_cfg["active"] is True

    # 2. keygen --force with a failing server call (readonly token) NEVER overwrites existing local private key
    install_local_agent_profile(
        "viewer", "http://board.example.internal", env.ro_token, register_antigravity_mcp=False
    )
    viewer_toml = tmp_path / ".config" / "agent-board" / "profiles" / "viewer.toml"
    viewer_orig_priv, _ = generate_x25519_keypair()
    _write_private_file(
        viewer_toml,
        viewer_toml.read_text(encoding="utf-8") + f'private_key_x25519 = "{viewer_orig_priv}"\n',
        mode=0o600,
    )
    res_kg_fail = runner.invoke(board_cli.client_app, ["--profile", "viewer", "keygen", "--force"])
    assert res_kg_fail.exit_code != 0
    assert tomllib.loads(viewer_toml.read_text(encoding="utf-8"))["private_key_x25519"] == viewer_orig_priv

    # 3. keygen refuses to clobber profile TOML containing a nested table
    nested_toml = tmp_path / ".config" / "agent-board" / "profiles" / "bob.toml"
    bob_original_text = nested_toml.read_text(encoding="utf-8")
    _write_private_file(nested_toml, bob_original_text + "\n[extra]\nnested = 1\n", mode=0o600)
    res_kg_nested = runner.invoke(board_cli.client_app, ["--profile", "bob", "keygen"])
    assert res_kg_nested.exit_code != 0
    assert "[extra]" in nested_toml.read_text(encoding="utf-8")
    # Restore clean bob profile
    _write_private_file(nested_toml, bob_original_text, mode=0o600)

    # 4. drop send --stdin with raw non-UTF-8 binary payload + padded label trims label before encrypt_drop
    binary_secret = b"\x00\x01\xfe\xff\x80\x90raw-binary-key\n"
    res_send = runner.invoke(
        board_cli.client_app,
        [
            "--profile",
            "bob",
            "drop",
            "send",
            "--to",
            "mac-dev-ai",
            "--stdin",
            "--label",
            "  binary-cert  ",
            "--board",
            "alpha",
            "--notify",
        ],
        input=binary_secret,
    )
    assert res_send.exit_code == 0, res_send.output
    send_json = json.loads(res_send.output)
    assert send_json["label"] == "binary-cert"
    drop_id_1 = send_json["id"]
    notify_msg = (
        env.services.db.read_conn()
        .execute("SELECT body_md FROM messages ORDER BY seq DESC LIMIT 1")
        .fetchone()
    )
    assert notify_msg is not None
    assert "(binary-cert)" in str(notify_msg["body_md"])
    assert "(  binary-cert  )" not in str(notify_msg["body_md"])

    # 5. drop fetch --out refuses symlink without burning the drop, then writes 0600 file cleanly
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"untouched")
    bad_out = tmp_path / "sym-out.bin"
    bad_out.symlink_to(victim)
    res_fetch_sym = runner.invoke(
        board_cli.client_app,
        ["--profile", "mac-dev-ai", "drop", "fetch", drop_id_1, "--out", str(bad_out)],
    )
    assert res_fetch_sym.exit_code != 0
    assert victim.read_bytes() == b"untouched"

    out_file = tmp_path / "decrypted.bin"
    out_file.write_bytes(b"stale")
    os.chmod(out_file, 0o644)
    stale_inode = out_file.stat().st_ino
    res_fetch_file = runner.invoke(
        board_cli.client_app,
        ["--profile", "mac-dev-ai", "drop", "fetch", drop_id_1, "--out", str(out_file)],
    )
    assert res_fetch_file.exit_code == 0, res_fetch_file.output
    assert out_file.read_bytes() == binary_secret
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    assert out_file.stat().st_ino != stale_inode

    # 6. drop send --file - reads raw bytes from stdin, and drop fetch (no --out) writes raw binary to stdout.buffer
    res_send_dash = runner.invoke(
        board_cli.client_app,
        ["--profile", "bob", "drop", "send", "--to", "mac-dev-ai", "--file", "-", "--label", "raw-stdout"],
        input=binary_secret,
    )
    assert res_send_dash.exit_code == 0, res_send_dash.output
    drop_id_2 = json.loads(res_send_dash.output)["id"]

    res_fetch_stdout = runner.invoke(
        board_cli.client_app,
        ["--profile", "mac-dev-ai", "drop", "fetch", drop_id_2],
    )
    assert res_fetch_stdout.exit_code == 0
    assert res_fetch_stdout.stdout_bytes == binary_secret
    assert tomllib.loads(dev_toml.read_text(encoding="utf-8"))["private_key_x25519"] == orig_dev_priv
