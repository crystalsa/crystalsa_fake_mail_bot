-- crystalsa-mail-bridge — D1 schema
-- Run once:  wrangler d1 execute crystalsa-mail --remote --file=./schema.sql

CREATE TABLE IF NOT EXISTS emails (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  received_at TEXT NOT NULL,
  sender      TEXT NOT NULL DEFAULT '',
  recipient   TEXT NOT NULL DEFAULT '',
  subject     TEXT NOT NULL DEFAULT '',
  message_id  TEXT NOT NULL DEFAULT '',
  raw_size    INTEGER NOT NULL DEFAULT 0,
  raw_text    TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_emails_received_at ON emails (received_at DESC);
CREATE INDEX IF NOT EXISTS idx_emails_recipient   ON emails (recipient);

-- Shared failover state between primary bot (Wispbyte) and backup Worker.
-- Both sides also CREATE TABLE IF NOT EXISTS at runtime, so existing
-- deployments upgrade without running this file again.
CREATE TABLE IF NOT EXISTS bot_state (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
