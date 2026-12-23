-- Human Decision Queue (structured A-n approval requests)

ALTER TABLE boards ADD COLUMN next_approval_num INTEGER NOT NULL DEFAULT 1 CHECK (next_approval_num >= 1);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    board_id TEXT NOT NULL REFERENCES boards(id),
    number INTEGER NOT NULL CHECK (number >= 1),
    title TEXT NOT NULL,
    summary_md TEXT NOT NULL,
    options_json TEXT NOT NULL CHECK (json_valid(options_json)),
    context_refs_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(context_refs_json)),
    requested_by TEXT NOT NULL REFERENCES principals(id),
    assigned_to TEXT NOT NULL REFERENCES principals(id),
    priority TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('normal', 'urgent')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'resolved', 'cancelled', 'expired')),
    selected_option TEXT NULL,
    comment_md TEXT NULL,
    resolved_by TEXT NULL REFERENCES principals(id),
    resolved_at TEXT NULL,
    expires_at TEXT NULL,
    thread_id TEXT NOT NULL REFERENCES threads(id),
    request_message_id TEXT NOT NULL REFERENCES messages(id),
    resolution_message_id TEXT NULL REFERENCES messages(id),
    created_at TEXT NOT NULL,
    UNIQUE (board_id, number)
);

CREATE INDEX IF NOT EXISTS idx_approvals_assignee_status
    ON approvals(assigned_to, status, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_approvals_board_status
    ON approvals(board_id, status, number);
