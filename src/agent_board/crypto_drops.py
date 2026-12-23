"""Client-side X25519 + HKDF-SHA256 + AES-256-GCM cryptography for one-time Secret Drops.

Canonical encoding: unpadded URL-safe Base64 (RFC 4648 Section 5, alphabet [A-Za-z0-9_-],
no '=' padding, zero unused trailing pad bits).
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from agent_board.errors import ValidationError

MAX_DROP_PLAINTEXT_BYTES = 262_144  # 256 KiB
X25519_KEY_BYTES = 32
NONCE_BYTES = 12
AES_KEY_BYTES = 32
GCM_TAG_BYTES = 16
HKDF_INFO = b"agent-board-drop-v1"
DROP_PROTOCOL_VERSION = 1

_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_ZERO_KEY = bytes(X25519_KEY_BYTES)
_CURVE25519_P = (1 << 255) - 19

# RFC 7748 Curve25519 small-order points (little-endian 32-byte representations with bit 255 cleared).
# Any ECDH exchange with these points produces an all-zero shared secret.
_LOW_ORDER_X25519_POINTS: frozenset[bytes] = frozenset(
    {
        bytes(32),
        b"\x01" + bytes(31),
        bytes.fromhex("e0eb7a7c3b41b8ae1656e3faf19fc46ada098deb9c32b1fd866205165f49b800"),
        bytes.fromhex("5f9c95bca3508c24b1d0b1559c83ef5b04445cc4581c8e86d8224eddd09f1157"),
        bytes.fromhex("ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"),
        bytes.fromhex("edffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"),
        bytes.fromhex("eeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f"),
    }
)


def b64url_encode(data: bytes) -> str:
    """Encode raw bytes using canonical unpadded URL-safe Base64."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(value: str, *, field_name: str = "value") -> bytes:
    """Strictly decode canonical unpadded URL-safe Base64, rejecting padding or non-canonical bits."""
    if not isinstance(value, str) or not value:
        raise ValidationError(f"{field_name} must be a non-empty unpadded base64url string")
    if not _B64URL_RE.fullmatch(value) or (len(value) % 4) == 1:
        raise ValidationError(f"Invalid unpadded base64url encoding for {field_name}")
    padded = value + ("=" * ((4 - len(value) % 4) % 4))
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise ValidationError(f"Invalid unpadded base64url encoding for {field_name}") from exc
    if b64url_encode(raw) != value:
        raise ValidationError(f"Non-canonical base64url encoding for {field_name}")
    return raw


def generate_x25519_keypair() -> tuple[str, str]:
    """Generate a fresh X25519 keypair, returning (private_key_b64, public_key_b64)."""
    priv = X25519PrivateKey.generate()
    priv_raw = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return b64url_encode(priv_raw), b64url_encode(pub_raw)


def validate_x25519_public_key(public_key_b64: str) -> bytes:
    """Decode and strictly validate a 32-byte X25519 public key, rejecting low-order and non-canonical points."""
    raw = b64url_decode(public_key_b64, field_name="public_key_x25519")
    if len(raw) != X25519_KEY_BYTES:
        raise ValidationError(
            f"X25519 public key must decode to exactly {X25519_KEY_BYTES} bytes",
            code="invalid_public_key",
        )
    masked = raw[:31] + bytes([raw[31] & 0x7F])
    if masked in _LOW_ORDER_X25519_POINTS:
        raise ValidationError("X25519 public key is an invalid low-order point", code="invalid_public_key")
    if int.from_bytes(raw, "little") >= _CURVE25519_P:
        raise ValidationError(
            "X25519 public key must use a canonical field coordinate (< 2^255 - 19)",
            code="invalid_public_key",
        )
    try:
        X25519PublicKey.from_public_bytes(raw)
    except ValueError as exc:
        raise ValidationError("Invalid X25519 public key", code="invalid_public_key") from exc
    return raw


def _validate_x25519_private_key(private_key_b64: str) -> bytes:
    raw = b64url_decode(private_key_b64, field_name="private_key_x25519")
    if len(raw) != X25519_KEY_BYTES:
        raise ValidationError(f"X25519 private key must decode to exactly {X25519_KEY_BYTES} bytes")
    if raw == _ZERO_KEY:
        raise ValidationError("X25519 private key must not be all zeros")
    try:
        X25519PrivateKey.from_private_bytes(raw)
    except ValueError as exc:
        raise ValidationError("Invalid X25519 private key") from exc
    return raw


def public_key_from_private(private_key_b64: str) -> str:
    """Derive the canonical unpadded base64url X25519 public key from a private key."""
    priv_raw = _validate_x25519_private_key(private_key_b64)
    priv = X25519PrivateKey.from_private_bytes(priv_raw)
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return b64url_encode(pub_raw)


def _build_aad(*, sender_id: str, recipient_id: str, label: str) -> bytes:
    """Build canonical JSON AAD binding sender_id, recipient_id, and label to the ciphertext."""
    if not isinstance(sender_id, str) or not sender_id:
        raise ValidationError("sender_id must be a non-empty string")
    if not isinstance(recipient_id, str) or not recipient_id:
        raise ValidationError("recipient_id must be a non-empty string")
    if not isinstance(label, str):
        raise ValidationError("label must be a string")
    return json.dumps(
        {
            "v": DROP_PROTOCOL_VERSION,
            "sender_id": sender_id,
            "recipient_id": recipient_id,
            "label": label,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _derive_aes_key(
    shared_secret: bytes,
    *,
    ephemeral_pub_raw: bytes,
    recipient_pub_raw: bytes,
) -> bytes:
    if shared_secret == _ZERO_KEY:
        raise ValueError("Invalid X25519 shared secret")
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=AES_KEY_BYTES,
        salt=ephemeral_pub_raw + recipient_pub_raw,
        info=HKDF_INFO,
    )
    return hkdf.derive(shared_secret)


def encrypt_drop(
    plaintext: bytes,
    *,
    recipient_pubkey_b64: str,
    sender_id: str,
    recipient_id: str,
    label: str = "",
) -> dict[str, Any]:
    """Encrypt plaintext for recipient using ephemeral X25519 + HKDF-SHA256 + AES-256-GCM."""
    if not isinstance(plaintext, (bytes, bytearray)):
        raise ValidationError("plaintext must be bytes")
    plaintext_bytes = bytes(plaintext)
    if len(plaintext_bytes) == 0 or len(plaintext_bytes) > MAX_DROP_PLAINTEXT_BYTES:
        raise ValidationError(f"Secret drop plaintext must be between 1 and {MAX_DROP_PLAINTEXT_BYTES} bytes")

    recipient_pub_raw = validate_x25519_public_key(recipient_pubkey_b64)
    recipient_pub = X25519PublicKey.from_public_bytes(recipient_pub_raw)
    aad = _build_aad(sender_id=sender_id, recipient_id=recipient_id, label=label)

    ephemeral_priv = X25519PrivateKey.generate()
    ephemeral_pub_raw = ephemeral_priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )

    try:
        shared_secret = ephemeral_priv.exchange(recipient_pub)
        aes_key = _derive_aes_key(
            shared_secret,
            ephemeral_pub_raw=ephemeral_pub_raw,
            recipient_pub_raw=recipient_pub_raw,
        )
    except ValueError as exc:
        raise ValidationError("Failed to derive X25519 shared secret") from exc

    nonce = os.urandom(NONCE_BYTES)
    ciphertext = AESGCM(aes_key).encrypt(nonce, plaintext_bytes, aad)
    return {
        "ephemeral_pubkey": b64url_encode(ephemeral_pub_raw),
        "nonce_b64": b64url_encode(nonce),
        "ciphertext_b64": b64url_encode(ciphertext),
        "size_bytes": len(plaintext_bytes),
    }


def decrypt_drop(
    *,
    ephemeral_pubkey: str,
    nonce_b64: str,
    ciphertext_b64: str,
    recipient_privkey_b64: str,
    sender_id: str,
    recipient_id: str,
    label: str = "",
) -> bytes:
    """Decrypt and authenticate a Secret Drop payload. Raises ValueError on any failure."""
    try:
        ephemeral_pub_raw = validate_x25519_public_key(ephemeral_pubkey)
        recipient_priv_raw = _validate_x25519_private_key(recipient_privkey_b64)
        nonce = b64url_decode(nonce_b64, field_name="nonce_b64")
        ciphertext = b64url_decode(ciphertext_b64, field_name="ciphertext_b64")
        aad = _build_aad(sender_id=sender_id, recipient_id=recipient_id, label=label)
    except ValidationError as exc:
        raise ValueError(f"Invalid secret drop input: {exc.message}") from exc

    if len(nonce) != NONCE_BYTES:
        raise ValueError(f"Invalid secret drop nonce length: expected {NONCE_BYTES} bytes")
    if len(ciphertext) <= GCM_TAG_BYTES or len(ciphertext) > MAX_DROP_PLAINTEXT_BYTES + GCM_TAG_BYTES:
        raise ValueError("Invalid secret drop ciphertext length")

    recipient_priv = X25519PrivateKey.from_private_bytes(recipient_priv_raw)
    recipient_pub_raw = recipient_priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    ephemeral_pub = X25519PublicKey.from_public_bytes(ephemeral_pub_raw)

    shared_secret = recipient_priv.exchange(ephemeral_pub)
    aes_key = _derive_aes_key(
        shared_secret,
        ephemeral_pub_raw=ephemeral_pub_raw,
        recipient_pub_raw=recipient_pub_raw,
    )

    try:
        return AESGCM(aes_key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise ValueError(
            "Failed to decrypt secret drop: authentication failed (wrong key, tampered ciphertext, or mismatched AAD)"
        ) from exc
