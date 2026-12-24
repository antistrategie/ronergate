CREATE TABLE IF NOT EXISTS northland_allowlist (
    discord_user_id   TEXT PRIMARY KEY,
    steam_id          TEXT NOT NULL UNIQUE,
    steam_name        TEXT,
    linked_at         TEXT NOT NULL,
    synced_at         TEXT,
    status            TEXT NOT NULL DEFAULT 'confirmed',
    pending_steam_id  TEXT UNIQUE,
    pending_name      TEXT,
    pending_op_id     TEXT,
    pending_kind      TEXT,
    pending_uncertain INTEGER NOT NULL DEFAULT 0
);
