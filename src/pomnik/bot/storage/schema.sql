BEGIN IMMEDIATE;
CREATE TABLE configuration (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    owner INTEGER NOT NULL,
    key_version INTEGER NOT NULL,
    next_update INTEGER,
    db_id TEXT,
    reservation TEXT,
    restoring INTEGER NOT NULL DEFAULT 0,
    scope TEXT NOT NULL DEFAULT 'all',
    flow TEXT,
    flow_until INTEGER
);
CREATE TABLE dialogs (
    peer INTEGER PRIMARY KEY,
    ref TEXT NOT NULL UNIQUE,
    blocked INTEGER NOT NULL DEFAULT 0,
    cancelled TEXT
);
CREATE TABLE interrupted (
    import_id TEXT PRIMARY KEY,
    dialog TEXT NOT NULL REFERENCES dialogs(ref) ON DELETE CASCADE,
    period TEXT NOT NULL,
    expires INTEGER NOT NULL
);
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    update_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    chat INTEGER NOT NULL,
    command TEXT NOT NULL,
    peer INTEGER,
    dialog TEXT,
    original TEXT,
    body TEXT,
    expected_period TEXT,
    state TEXT NOT NULL CHECK(state IN ('new','ready','active','paused','done','cancelled')),
    attempt INTEGER NOT NULL DEFAULT 0,
    tries INTEGER NOT NULL DEFAULT 0,
    lease INTEGER,
    created INTEGER NOT NULL,
    expires INTEGER NOT NULL,
    message_ids TEXT NOT NULL DEFAULT '[]',
    sending INTEGER NOT NULL DEFAULT 0,
    outcome TEXT,
    UNIQUE(update_id, position)
);
CREATE INDEX waiting ON jobs(state,expires);
CREATE INDEX peers ON jobs(peer,dialog);
PRAGMA user_version=1;
