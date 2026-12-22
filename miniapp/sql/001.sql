-- Начальная схема. До её применения нужно открыть новую зашифрованную базу,
-- включить внешние ключи и начать транзакцию.
CREATE TABLE identity (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    owner_id INTEGER NOT NULL CHECK (owner_id > 0),
    db_id TEXT NOT NULL UNIQUE
);

CREATE TABLE dialogs (
    ref TEXT PRIMARY KEY NOT NULL,
    peer_id INTEGER NOT NULL UNIQUE CHECK (peer_id > 0),
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 128)
);

-- Только завершённый импорт истории даёт покрытие периода.
CREATE TABLE imports (
    id TEXT PRIMARY KEY NOT NULL,
    dialog TEXT NOT NULL REFERENCES dialogs(ref) ON DELETE CASCADE,
    source TEXT NOT NULL CHECK (source IN ('history', 'forwards')),
    date_from TEXT,
    date_to TEXT,
    time_zone TEXT,
    cursor INTEGER NOT NULL DEFAULT 0 CHECK (cursor >= 0),
    saved INTEGER NOT NULL DEFAULT 0 CHECK (saved >= 0),
    skipped INTEGER NOT NULL DEFAULT 0 CHECK (skipped >= 0),
    completed_at TEXT,
    CHECK (
        (source = 'history' AND date_from IS NOT NULL AND date_to IS NOT NULL
            AND date_from <= date_to AND time_zone IS NOT NULL)
        OR (source = 'forwards' AND date_from IS NULL AND date_to IS NULL AND time_zone IS NULL)
    )
);

CREATE INDEX imports_by_dialog ON imports(dialog, completed_at);

-- После удаления сохраняем только непрозрачные ID отменённых загрузок.
CREATE TABLE cancelled_imports (id TEXT PRIMARY KEY NOT NULL);
CREATE TRIGGER reject_cancelled BEFORE INSERT ON imports
WHEN EXISTS (SELECT 1 FROM cancelled_imports WHERE id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'import_gone');
END;

CREATE TABLE messages (
    row_id INTEGER PRIMARY KEY AUTOINCREMENT,
    dialog TEXT NOT NULL REFERENCES dialogs(ref) ON DELETE CASCADE,
    source TEXT NOT NULL CHECK (source IN ('history', 'forwards')),
    chat_id INTEGER NOT NULL CHECK (chat_id > 0),
    source_id INTEGER NOT NULL CHECK (source_id > 0),
    author_id INTEGER, -- NULL только для пересылки со скрытым автором
    sent_at TEXT NOT NULL,
    body TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 4096),
    parent_id INTEGER CHECK (parent_id > 0 AND parent_id <> source_id),
    CHECK (author_id IS NOT NULL OR source = 'forwards'),
    UNIQUE (source, chat_id, source_id),
    UNIQUE (dialog, row_id)
);
CREATE INDEX messages_by_dialog ON messages(dialog, sent_at, source_id);
CREATE TRIGGER check_origin BEFORE INSERT ON messages
WHEN NOT EXISTS (
    SELECT 1 FROM dialogs d CROSS JOIN identity i
     WHERE d.ref = NEW.dialog AND d.peer_id <> i.owner_id
       AND (NEW.author_id IN (i.owner_id, d.peer_id)
            OR (NEW.source = 'forwards' AND NEW.author_id IS NULL))
       AND (NEW.source = 'forwards' OR NEW.chat_id = d.peer_id)
)
BEGIN
    SELECT RAISE(ABORT, 'wrong_origin');
END;
CREATE TRIGGER keep_message_id BEFORE UPDATE OF
    row_id, dialog, source, chat_id, source_id ON messages
BEGIN
    SELECT RAISE(ABORT, 'immutable_message_id');
END;
CREATE TRIGGER check_author BEFORE UPDATE OF author_id ON messages
WHEN NEW.author_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM dialogs d CROSS JOIN identity i
     WHERE d.ref = NEW.dialog AND NEW.author_id IN (i.owner_id, d.peer_id)
)
BEGIN
    SELECT RAISE(ABORT, 'wrong_author');
END;

-- Исходная реплика может загрузиться позже ответа. Для пересылок parent_id
-- ставится только при явном подтверждении связи.
CREATE VIEW reply_edges AS
SELECT child.dialog, parent.row_id AS parent, child.row_id AS child
FROM messages AS child JOIN messages AS parent
  ON parent.dialog = child.dialog AND parent.source = child.source
 AND parent.chat_id = child.chat_id AND parent.source_id = child.parent_id
 AND (parent.sent_at, parent.source_id) < (child.sent_at, child.source_id);

CREATE VIRTUAL TABLE message_fts USING fts5(
    body, content='messages', content_rowid='row_id', tokenize='unicode61'
);
CREATE TRIGGER message_insert AFTER INSERT ON messages BEGIN
    INSERT INTO message_fts(rowid, body) VALUES (NEW.row_id, NEW.body);
END;
CREATE TRIGGER message_delete AFTER DELETE ON messages BEGIN
    INSERT INTO message_fts(message_fts, rowid, body) VALUES ('delete', OLD.row_id, OLD.body);
END;
CREATE TRIGGER message_update AFTER UPDATE OF body ON messages
WHEN NEW.body <> OLD.body BEGIN
    INSERT INTO message_fts(message_fts, rowid, body) VALUES ('delete', OLD.row_id, OLD.body);
    INSERT INTO message_fts(rowid, body) VALUES (NEW.row_id, NEW.body);
END;

-- Для каждой пары подтверждений создаётся новое согласие.
CREATE TABLE consents (
    id TEXT PRIMARY KEY NOT NULL,
    dialog TEXT NOT NULL REFERENCES dialogs(ref) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL,
    peer_id INTEGER NOT NULL CHECK (peer_id <> owner_id),
    policy_version TEXT NOT NULL,
    purpose TEXT NOT NULL,
    owner_accepted_at TEXT NOT NULL,
    owner_proof TEXT NOT NULL,
    peer_accepted_at TEXT NOT NULL,
    peer_proof TEXT NOT NULL,
    sealed_at TEXT,
    revoked_at TEXT,
    revoked_by INTEGER,
    CHECK ((revoked_at IS NULL AND revoked_by IS NULL) OR
           (revoked_at IS NOT NULL AND revoked_by IS NOT NULL AND revoked_by IN (owner_id, peer_id))),
    UNIQUE (dialog, id)
);

CREATE TABLE consent_scope (
    dialog TEXT NOT NULL,
    consent_id TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    PRIMARY KEY (consent_id, message_id),
    FOREIGN KEY (dialog, consent_id) REFERENCES consents(dialog, id) ON DELETE CASCADE,
    FOREIGN KEY (dialog, message_id) REFERENCES messages(dialog, row_id) ON DELETE CASCADE
);
CREATE INDEX grants_by_message ON consent_scope(dialog, message_id);
CREATE TRIGGER grant_scope BEFORE INSERT ON consent_scope
WHEN NOT EXISTS (
    SELECT 1 FROM consents c JOIN dialogs d ON d.ref = c.dialog
    JOIN messages m ON m.dialog = d.ref CROSS JOIN identity i
    WHERE c.id = NEW.consent_id AND c.dialog = NEW.dialog AND m.row_id = NEW.message_id
      AND c.sealed_at IS NULL AND c.revoked_at IS NULL
      AND c.peer_id = d.peer_id AND c.owner_id = i.owner_id
      AND m.author_id IN (c.owner_id, c.peer_id)
)
BEGIN
    SELECT RAISE(ABORT, 'invalid_scope');
END;
CREATE TRIGGER immutable_scope BEFORE UPDATE ON consent_scope BEGIN
    SELECT RAISE(ABORT, 'immutable_scope');
END;

CREATE TABLE vectors (
    consent_id TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    profile TEXT NOT NULL,
    embedding BLOB NOT NULL CHECK (typeof(embedding) = 'blob' AND length(embedding) = 1536),
    PRIMARY KEY (consent_id, message_id, profile),
    FOREIGN KEY (consent_id, message_id) REFERENCES consent_scope(consent_id, message_id)
        ON DELETE CASCADE
);

CREATE TRIGGER revoke_vectors AFTER UPDATE OF revoked_at ON consents
WHEN NEW.revoked_at IS NOT NULL BEGIN
    DELETE FROM vectors WHERE consent_id = NEW.id;
END;
CREATE TRIGGER preserve_revocation BEFORE UPDATE ON consents
WHEN OLD.revoked_at IS NOT NULL BEGIN
    SELECT RAISE(ABORT, 'revoked');
END;
CREATE TRIGGER seal_once BEFORE UPDATE OF sealed_at ON consents
WHEN OLD.sealed_at IS NOT NULL OR NEW.sealed_at IS NULL
     OR NOT EXISTS (SELECT 1 FROM consent_scope WHERE consent_id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'invalid_seal');
END;
CREATE TRIGGER preserve_snapshot BEFORE UPDATE OF
    id, dialog, owner_id, peer_id, policy_version, purpose,
    owner_accepted_at, owner_proof, peer_accepted_at, peer_proof ON consents
BEGIN
    SELECT RAISE(ABORT, 'immutable_consent');
END;
CREATE TRIGGER immutable_vector BEFORE UPDATE ON vectors BEGIN
    SELECT RAISE(ABORT, 'replace_vector');
END;
CREATE TRIGGER invalidate_edit AFTER UPDATE ON messages
WHEN OLD.body <> NEW.body OR OLD.author_id IS NOT NEW.author_id OR OLD.sent_at <> NEW.sent_at
BEGIN
    DELETE FROM consent_scope WHERE message_id = NEW.row_id;
END;

-- К моменту записи вектора участник мог отозвать согласие.
CREATE TRIGGER check_vector BEFORE INSERT ON vectors
WHEN NOT EXISTS (
    SELECT 1 FROM consent_scope AS s
    JOIN consents AS c ON c.id = s.consent_id
    JOIN messages AS m ON m.row_id = s.message_id
    JOIN dialogs AS d ON d.ref = s.dialog
    JOIN identity AS i ON i.singleton = 1
    WHERE s.consent_id = NEW.consent_id AND s.message_id = NEW.message_id
      AND c.sealed_at IS NOT NULL AND c.revoked_at IS NULL
      AND c.owner_id = i.owner_id AND c.peer_id = d.peer_id
      AND m.author_id IN (c.owner_id, c.peer_id)
      AND c.policy_version = 'v1' AND c.purpose = 'local_search'
)
BEGIN
    SELECT RAISE(ABORT, 'consent_required');
END;

PRAGMA user_version = 1;
