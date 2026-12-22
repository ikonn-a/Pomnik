import createCipher from '../wasm/cipher.js';
import {dialogs, historyPage, preview, removeDialog, saveForwards, transaction} from './history.js';
import {search} from './search/index.js';
import {revokeConsent} from './consents.js';

const FILE = 'pomnik.db';
const JOURNAL = FILE + '-journal';
const encoder = new TextEncoder();
const knownErrors = new Set(['stale_attempt', 'storage_full', 'db_corrupt', 'db_unavailable', 'source_unavailable',
  'scope_gone', 'import_gone', 'import_incomplete', 'cancelled', 'result_too_large']);
let sqlite, db, root, owner, fixture;
let handles = [];

function check(code) {
  if (code === 0) return;
  if ((code & 255) === 13) throw new Error('storage_full');
  if ((code & 255) === 11) throw new Error('db_corrupt');
  throw new Error('db_unavailable');
}

function allocate(size) {
  const pointer = sqlite._malloc(size);
  if (!pointer) throw new Error('storage_full');
  return pointer;
}

function buffer(value, use) {
  const bytes = typeof value === 'string' ? encoder.encode(value) : value;
  const pointer = allocate(bytes.byteLength + 1);
  try {
    sqlite.HEAPU8.set(bytes, pointer);
    sqlite.HEAPU8[pointer + bytes.byteLength] = 0;
    return use(pointer, bytes.byteLength);
  } finally {
    sqlite.HEAPU8.fill(0, pointer, pointer + bytes.byteLength + 1);
    sqlite._free(pointer);
  }
}

function column(stmt, i) {
  switch (sqlite._sqlite3_column_type(stmt, i)) {
    case 1:
    case 2: return sqlite._sqlite3_column_double(stmt, i);
    case 3: return sqlite.UTF8ToString(sqlite._sqlite3_column_text(stmt, i));
    case 4: {
      const start = sqlite._sqlite3_column_blob(stmt, i);
      return sqlite.HEAPU8.slice(start, start + sqlite._sqlite3_column_bytes(stmt, i));
    }
    default: return null;
  }
}

function statement(sql, ...params) {
  const out = allocate(4);
  let stmt;
  try {
    check(buffer(sql, ptr => sqlite._prepare(ptr, out)));
    stmt = sqlite.HEAPU32[out >>> 2];
    params.forEach((value, i) => {
      if (value === null) check(sqlite._sqlite3_bind_null(stmt, i + 1));
      else if (Number.isSafeInteger(value)) check(sqlite._bind_number(stmt, i + 1, value));
      else if (typeof value === 'string' || value instanceof Uint8Array) {
        const bind = typeof value === 'string' ? sqlite._bind_text : sqlite._bind_blob;
        check(buffer(value, (ptr, length) => bind(stmt, i + 1, ptr, length)));
      } else throw new Error('db_unavailable');
    });
    const rows = [];
    for (;;) {
      const rc = sqlite._sqlite3_step(stmt);
      if (rc === 101) return rows;
      if (rc !== 100) check(rc);
      const row = {};
      for (let i = 0; i < sqlite._sqlite3_column_count(stmt); i++) {
        const name = sqlite.UTF8ToString(sqlite._sqlite3_column_name(stmt, i));
        row[name] = column(stmt, i);
      }
      rows.push(row);
    }
  } finally {
    if (stmt) sqlite._sqlite3_finalize(stmt);
    sqlite._free(out);
  }
}

function scalar(sql) {
  const row = db.get(sql);
  return row && Object.values(row)[0];
}

async function probe() {
  if (!navigator.storage?.getDirectory || !self.isSecureContext || !self.WebAssembly) {
    throw new Error('db_unavailable');
  }
  root = await navigator.storage.getDirectory();
  let exists = true;
  try {
    await root.getFileHandle(FILE);
  } catch (error) {
    if (error.name !== 'NotFoundError') throw error;
    exists = false;
  }
  const {usage, quota} = await navigator.storage.estimate();
  return {exists, free: quota - usage};
}

async function close() {
  let removeEmpty = false;
  try {
    if (sqlite) check(sqlite._close_store());
    removeEmpty = handles.length === 2 && handles[1].getSize() === 0;
  } finally {
    handles.forEach(handle => handle.close());
    handles = [];
    sqlite = db = owner = fixture = undefined;
    if (removeEmpty) {
      try { await root.removeEntry(JOURNAL); } catch { /* Another worker may own it now. */ }
    }
  }
}

async function open({key, create, user, dbId, deadline = Infinity}) {
  if (db || !Number.isSafeInteger(user) || user <= 0 ||
      !/^p1-(?:[0-9a-f]{8}-){7}[0-9a-f]{8}$/.test(new TextDecoder().decode(key))) {
    throw new Error('db_unavailable');
  }
  const info = await probe();
  if (create === info.exists || (create && !/^b_[0-9a-f]{32}$/.test(dbId))) throw new Error('db_unavailable');
  if (create && !(info.free >= 1024 * 1024)) throw new Error('storage_full');
  let schema;
  if (create) {
    const response = await fetch('/sql/001.sql', {cache: 'no-store'});
    if (!response.ok) throw new Error('db_unavailable');
    schema = await response.text();
  }
  try {
    // Load the engine before touching the directory. A failed download must
    // not leave an empty file which looks like the owner's original database.
    sqlite = await createCipher({handles, print: () => {}, printErr: () => {}});
    if (create && Date.now() >= deadline) throw new Error('stale_attempt');
    for (const name of [FILE, JOURNAL]) {
      const file = await root.getFileHandle(name, {create: create || name === JOURNAL});
      handles.push(await file.createSyncAccessHandle());
    }
    if (create ? handles.some(h => h.getSize() > 0) : handles[0].getSize() < 4096) {
      throw new Error('db_unavailable');
    }
    check(buffer(key, (ptr, length) => sqlite._open_store(ptr, length, Number(create))));
    db = {
      exec: sql => check(buffer(sql, ptr => sqlite._exec_sql(ptr))),
      all: statement, get: (...args) => statement(...args)[0], run: statement,
    };
    db.exec('PRAGMA cipher_log_level=NONE; PRAGMA foreign_keys=ON; PRAGMA synchronous=FULL; ' +
            'PRAGMA temp_store=MEMORY;');
    if (!String(scalar('PRAGMA cipher_version')).startsWith('4.') ||
        Number(scalar('PRAGMA kdf_iter')) !== 256000 ||
        scalar('PRAGMA cipher_kdf_algorithm') !== 'PBKDF2_HMAC_SHA512' ||
        Number(scalar('PRAGMA cipher_use_hmac')) !== 1 ||
        scalar('PRAGMA foreign_keys') !== 1 || scalar('PRAGMA synchronous') !== 2 ||
        scalar('PRAGMA temp_store') !== 2 || scalar('PRAGMA journal_mode') !== 'delete' ||
        scalar("SELECT sqlite_compileoption_used('ENABLE_FTS5')") !== 1) {
      throw new Error('db_unavailable');
    }
    const version = scalar('PRAGMA user_version');
    if (create) {
      if (version !== 0 || scalar('SELECT count(*) FROM sqlite_schema') !== 0) throw new Error('db_unavailable');
      transaction(db, () => {
        db.exec(schema);
        db.run('INSERT INTO identity VALUES(1, ?, ?)', user, dbId);
      });
    } else if (version !== 1) throw new Error('db_unavailable');
    const identity = db.get('SELECT * FROM identity WHERE singleton = 1');
    if (identity?.owner_id !== user || !/^b_[0-9a-f]{32}$/.test(identity.db_id) ||
        scalar('PRAGMA user_version') !== 1) throw new Error('db_unavailable');
    if (db.all('PRAGMA cipher_integrity_check').length || scalar('PRAGMA integrity_check') !== 'ok' ||
        db.all('PRAGMA foreign_key_check').length) throw new Error('db_corrupt');
    db.exec("INSERT INTO message_fts(message_fts,rank) VALUES('integrity-check',1)");
    owner = user;
    return {dbId: identity.db_id};
  } catch (error) {
    await close();
    throw error;
  }
}

async function execute({action, job, decision, data}) {
  if (action === 'probe') return probe();
  if (action === 'open') return open(data);
  if (action === 'close') return close();
  if (!db) throw new Error('db_unavailable');
  switch (action) {
    case 'page':
      if (!fixture) {
        const response = await fetch('/demo.json', {cache: 'no-store'});
        if (!response.ok) throw new Error('source_unavailable');
        fixture = await response.json();
      }
      return historyPage(db, job, fixture);
    case 'preview': return preview(db, job);
    case 'confirm': return saveForwards(db, job, decision);
    case 'search': return search(db, job);
    case 'dialogs': return dialogs(db);
    case 'delete': return removeDialog(db, job);
    case 'revoke': return revokeConsent(db, data.dialog, owner);
    default: throw new Error('source_unavailable');
  }
}

let pending = Promise.resolve();
self.onmessage = ({data: request}) => {
  pending = pending.then(async () => {
    try {
      const result = await execute(request);
      postMessage({id: request.id, result});
    } catch (error) {
      const code = error.name === 'QuotaExceededError' ? 'storage_full' : error.message;
      postMessage({id: request.id, error: knownErrors.has(code) ? code : 'db_unavailable'});
    } finally {
      request.data?.key?.fill(0);
    }
  });
};
