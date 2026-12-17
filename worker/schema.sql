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
  raw_text    TEXT NOT NULL DEFAULT '',
  is_read     INTEGER NOT NULL DEFAULT 0,
  is_starred  INTEGER NOT NULL DEFAULT 0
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

-- Maps sent Telegram messages (notification / email view) to emails so
-- replying «حذف» to such a message can delete that email. Both bots also
-- CREATE TABLE IF NOT EXISTS at runtime.
CREATE TABLE IF NOT EXISTS bot_messages (
  chat_id    INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  email_id   INTEGER NOT NULL,
  created_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (chat_id, message_id)
);

-- Existing databases: both bots add is_read/is_starred at runtime
-- (PRAGMA table_info + ALTER TABLE), no manual migration needed.

-- Valid addresses for catch-all routing: the Email Worker drops mail to
-- addresses not listed here. Both bots CREATE TABLE IF NOT EXISTS at
-- runtime and migrate existing tg-bot rules/recipients into it once.
CREATE TABLE IF NOT EXISTS addresses (
  address    TEXT PRIMARY KEY,
  created_at TEXT NOT NULL DEFAULT ''
);
