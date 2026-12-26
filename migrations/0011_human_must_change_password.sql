-- 0011_human_must_change_password.sql
-- Track whether a human account must rotate its initial password before browsing the Web UI.

ALTER TABLE human_auth ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0;
