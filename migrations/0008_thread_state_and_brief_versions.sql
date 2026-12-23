-- Thread workflow states, brief version counters, and principal role summaries

ALTER TABLE threads ADD COLUMN state TEXT NOT NULL DEFAULT 'open'
    CHECK (state IN ('open', 'claimed', 'blocked', 'done'));
ALTER TABLE threads ADD COLUMN owner_id TEXT NULL REFERENCES principals(id);
ALTER TABLE threads ADD COLUMN blocked_reason TEXT NULL;
ALTER TABLE threads ADD COLUMN updated_at TEXT NULL;

UPDATE threads
SET state = 'done', updated_at = COALESCE(closed_at, created_at)
WHERE closed_at IS NOT NULL;

UPDATE threads
SET updated_at = created_at
WHERE updated_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_threads_board_state ON threads(board_id, state, updated_at);

ALTER TABLE boards ADD COLUMN purpose_version INTEGER NOT NULL DEFAULT 1 CHECK (purpose_version >= 1);
ALTER TABLE boards ADD COLUMN roster_version INTEGER NOT NULL DEFAULT 1 CHECK (roster_version >= 1);

ALTER TABLE principals ADD COLUMN role_summary TEXT NOT NULL DEFAULT '';
ALTER TABLE memberships ADD COLUMN role_override TEXT NULL;
