-- One-time E2E-encrypted Secret Drops (X25519 + HKDF-SHA256 + AES-256-GCM)

ALTER TABLE principals ADD COLUMN public_key_x25519 TEXT NULL;
ALTER TABLE principals ADD COLUMN public_key_updated_at TEXT NULL;

CREATE TABLE IF NOT EXISTS secret_drops (
    id TEXT PRIMARY KEY,
    sender_id TEXT NOT NULL REFERENCES principals(id),
    recipient_id TEXT NOT NULL REFERENCES principals(id),
    board_id TEXT NULL REFERENCES boards(id),
    label TEXT NOT NULL DEFAULT '',
    ephemeral_pubkey TEXT NOT NULL,
    nonce_b64 TEXT NOT NULL,
    ciphertext_b64 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes > 0 AND size_bytes <= 262144),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_secret_drops_recipient ON secret_drops(recipient_id, expires_at);
CREATE INDEX IF NOT EXISTS idx_secret_drops_expires ON secret_drops(expires_at);
