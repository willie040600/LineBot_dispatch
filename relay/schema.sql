-- LINE 收件中繼站：事件先落地，辦公室看板拉取並確認（ack）後才刪除。
CREATE TABLE IF NOT EXISTS inbox_events (
  event_id TEXT PRIMARY KEY,
  received_at TEXT NOT NULL,
  payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inbox_received ON inbox_events(received_at, event_id);
