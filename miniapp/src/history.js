// Синхронный адаптер SQLite принадлежит Worker. Внутри транзакций нет
// ожидания сети, подтверждений пользователя или асинхронных действий.
const PAGE_SIZE = 2;
const MAX_ID = 2 ** 52 - 1;
const pagePlans = new WeakMap();
const historyFields = new Set(["id", "from", "at", "type", "text", "reply_to"]);
const forwardFields = new Set(["bot_message_id", "origin", "author_id", "at", "text"]);
export const utcNow = () => new Date().toISOString().slice(0, 19) + "Z";
const isId = value => Number.isInteger(value) && value > 0 && value <= MAX_ID;
const isText = value => typeof value === "string" && /\S/u.test(value) && [...value].length <= 4096;

export function transaction(db, write) {
  db.exec("BEGIN IMMEDIATE");
  try {
    const result = write();
    db.exec("COMMIT");
    return result;
  } catch (error) {
    // SQLITE_FULL может уже завершить транзакцию откатом.
    try { db.exec("ROLLBACK"); } catch { /* Сохраняем исходную ошибку. */ }
    throw error;
  }
}

function ownerId(db) {
  const identity = db.get("SELECT owner_id FROM identity WHERE singleton = 1");
  if (!identity) throw new Error("db_unavailable");
  return identity.owner_id;
}

function dialogFor(db, peerId, title) {
  const existing = db.get("SELECT ref FROM dialogs WHERE peer_id = ?", peerId);
  if (existing) return existing.ref;
  const ref = `d_${crypto.randomUUID()}`;
  db.run("INSERT INTO dialogs(ref, peer_id, title) VALUES (?, ?, ?)", ref, peerId, title);
  return ref;
}

function periodOf({ date_from, date_to, time_zone }) {
  return { date_from, date_to, time_zone };
}

function lookup(db, id) {
  if (db.get("SELECT 1 FROM cancelled_imports WHERE id = ?", id)) {
    throw new Error("import_gone");
  }
  return db.get(`
    SELECT i.*, d.peer_id FROM imports i JOIN dialogs d ON d.ref = i.dialog
    WHERE i.id = ?`, id);
}

function receipt(row) {
  const result = {
    dialog: row.dialog, import_id: row.id, saved: row.saved, skipped: row.skipped,
  };
  if (row.completed_at) {
    result.last_import_at = row.completed_at;
    if (row.source === "history") result.period = periodOf(row);
    else result.selective = true;
  }
  return result;
}

function putMessage(db, { dialog, source, chat, id, author, at, text, parent }) {
  // row_id нужен для FTS и согласий. REPLACE удалил бы старую запись.
  db.run(`
    INSERT INTO messages(dialog, source, chat_id, source_id, author_id, sent_at, body, parent_id)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(source, chat_id, source_id) DO UPDATE SET
      author_id = excluded.author_id, sent_at = excluded.sent_at,
      body = excluded.body, parent_id = excluded.parent_id
    WHERE messages.dialog = excluded.dialog`,
    dialog, source, chat, id, author, at, text, parent ?? null);
}

export function validTime(value) {
  return typeof value === "string" && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/.test(value)
    && Number.isFinite(Date.parse(value))
    && new Date(value).toISOString() === value.slice(0, -1) + ".000Z";
}

function historySource(fixture, peerId, period, id) {
  if (fixture?.synthetic !== true || !Array.isArray(fixture.dialogs)
    || !isId(fixture.owner_id) || !isId(peerId) || fixture.owner_id === peerId
    || !validTime(period?.date_from + "T00:00:00Z") || !validTime(period?.date_to + "T00:00:00Z")
    || period.date_from > period.date_to || !period.time_zone) {
    throw new Error("source_unavailable");
  }
  const source = fixture.dialogs.find(dialog => dialog.user_id === peerId);
  if (!source || !Array.isArray(source.messages)) throw new Error("source_unavailable");

  // Для одного задания синтетический источник неизменен. Сортируем один раз,
  // а курсор после закрытия Worker восстанавливаем из SQLite.
  const key = JSON.stringify([id, peerId, period.date_from, period.date_to, period.time_zone]);
  const plan = pagePlans.get(fixture);
  if (plan?.key === key && plan.source === source.messages) return plan;

  // Сравниваем календарные дни в указанной зоне. Сутки при переводе
  // часов могут длиться 23 или 25 часов.
  let formatter;
  try {
    formatter = new Intl.DateTimeFormat("en", {
      timeZone: period.time_zone, year: "numeric", month: "2-digit", day: "2-digit",
    });
  } catch {
    throw new Error("source_unavailable");
  }
  const messages = [];
  const ids = new Set();
  for (const message of source.messages) {
    if (!isId(message.id) || ids.has(message.id) || !validTime(message.at)) {
      throw new Error("source_unavailable");
    }
    ids.add(message.id);
    const parts = formatter.formatToParts(new Date(message.at));
    const { year, month, day } = Object.fromEntries(parts.map(p => [p.type, p.value]));
    const localDay = `${year.padStart(4, "0")}-${month}-${day}`;
    if (period.date_from <= localDay && localDay <= period.date_to) {
      messages.push({ message, localDay });
    }
  }
  messages.sort(({ message: a }, { message: b }) =>
    a.at === b.at ? b.id - a.id : a.at < b.at ? 1 : -1);
  const result = { key, source: source.messages, title: source.title, messages };
  pagePlans.set(fixture, result);
  return result;
}

function historyImport(db, job) {
  if (job.command === "resume") {
    const row = lookup(db, job.import_id);
    if (!row || row.source !== "history") throw new Error("import_gone");
    if (row.dialog !== job.dialog) throw new Error("scope_gone");
    return row;
  }
  if (job.command !== "import") throw new Error("source_unavailable");
  const row = lookup(db, job.job_id);
  if (row && (row.source !== "history" || row.peer_id !== job.user_id
    || row.date_from !== job.period.date_from || row.date_to !== job.period.date_to
    || row.time_zone !== job.period.time_zone)) {
    throw new Error("import_gone");
  }
  return row;
}

export function historyPage(db, job, fixture, now = utcNow()) {
  return transaction(db, () => {
    const row = historyImport(db, job);
    if (row?.completed_at) return { done: true, result: receipt(row) };
    const owner = ownerId(db);
    const peer = row?.peer_id ?? job.user_id;
    if (peer === owner) throw new Error("source_unavailable");
    const period = row ? periodOf(row) : job.period;
    const id = row?.id ?? job.job_id;
    const { messages, title } = historySource(fixture, peer, period, id);
    const dialog = row?.dialog ?? dialogFor(db, peer, title);
    if (!row) {
      db.run(`INSERT INTO imports(id, dialog, source, date_from, date_to, time_zone)
              VALUES (?, ?, 'history', ?, ?, ?)`,
        id, dialog, period.date_from, period.date_to, period.time_zone);
    }
    const cursor = row?.cursor ?? 0;
    if (cursor > messages.length) throw new Error("source_unavailable");
    const page = messages.slice(cursor, cursor + PAGE_SIZE);
    let saved = 0;
    for (const { message: m } of page) {
      if (m.type !== "text" || !isText(m.text) || Object.keys(m).some(k => !historyFields.has(k))
        || (m.from !== fixture.owner_id && m.from !== peer)) continue;
      putMessage(db, {
        dialog, source: "history", chat: peer, id: m.id,
        author: m.from === fixture.owner_id ? owner : peer, at: m.at, text: m.text, parent: m.reply_to,
      });
      saved++;
    }
    const next = cursor + page.length;
    const done = next === messages.length;
    db.run(`UPDATE imports SET cursor = ?, saved = saved + ?, skipped = skipped + ?,
              completed_at = ? WHERE id = ? AND cursor = ? AND completed_at IS NULL`,
      next, saved, page.length - saved, done ? now : null, id, cursor);
    const updated = lookup(db, id);
    if (updated?.cursor !== next) throw new Error("import_gone");
    if (done) pagePlans.delete(fixture);
    return {
      done, result: receipt(updated), total: messages.length, currentDay: page.at(-1)?.localDay,
    };
  });
}

function forwarding(db, job) {
  const row = lookup(db, job.job_id);
  if (row) {
    if (row.source !== "forwards" || row.peer_id !== job.user_id || !row.completed_at) {
      throw new Error("import_gone");
    }
    return receipt(row);
  }
  const owner = ownerId(db);
  if (job.command !== "save_forwards" || !isId(job.user_id) || job.user_id === owner
    || !isId(job.bot_chat_id) || !Array.isArray(job.messages) || !job.messages.length
    || job.messages.length > 10 || !isText(job.title) || [...job.title].length > 128) {
    throw new Error("source_unavailable");
  }
  const ids = new Set();
  for (const m of job.messages) {
    const authorAllowed = (m.origin === "hidden_user" && !("author_id" in m))
      || (m.origin === "user" && (m.author_id === owner || m.author_id === job.user_id));
    if (!authorAllowed || Object.keys(m).some(k => !forwardFields.has(k))
      || !validTime(m.at) || !isText(m.text)
      || !isId(m.bot_message_id) || ids.has(m.bot_message_id)) {
      throw new Error("source_unavailable");
    }
    ids.add(m.bot_message_id);
    const existing = db.get(`SELECT d.peer_id FROM messages m JOIN dialogs d ON d.ref = m.dialog
      WHERE m.source = 'forwards' AND m.chat_id = ? AND m.source_id = ?`,
      job.bot_chat_id, m.bot_message_id);
    if (existing && existing.peer_id !== job.user_id) throw new Error("import_gone");
  }
}

export function preview(db, job) {
  const prior = forwarding(db, job);
  if (prior) return { receipt: prior };
  const seen = new Set();
  const messages = job.messages.map(m => {
    const key = JSON.stringify([m.author_id, m.at, m.text]);
    const duplicate = seen.has(key) || Boolean(db.get(`
      SELECT 1 FROM messages m JOIN dialogs d ON d.ref = m.dialog
      WHERE d.peer_id = ? AND m.author_id IS ? AND m.sent_at = ? AND m.body = ?
      LIMIT 1`, job.user_id, m.author_id ?? null, m.at, m.text));
    seen.add(key);
    return { ...m, duplicate };
  });
  return { messages };
}

function selection(messages, decision) {
  if (!Array.isArray(decision?.selected) || !Array.isArray(decision.links)) {
    throw new Error("cancelled");
  }
  const { selected, links } = decision;
  const ids = new Set(selected);
  const chosen = new Map(messages.filter(m => ids.has(m.bot_message_id))
    .map(m => [m.bot_message_id, m]));
  if (!chosen.size || chosen.size !== selected.length) throw new Error("cancelled");
  const parents = new Map();
  for (const { child, parent } of links) {
    const earlier = chosen.get(parent);
    const later = chosen.get(child);
    if (!earlier || !later || parents.has(child) || earlier.at > later.at
      || (earlier.at === later.at && parent >= child)) throw new Error("cancelled");
    parents.set(child, parent);
  }
  return { chosen, parents };
}

export function saveForwards(db, job, decision, now = utcNow()) {
  return transaction(db, () => {
    const prior = forwarding(db, job);
    if (prior) return prior;
    const { chosen, parents } = selection(job.messages, decision);
    const dialog = dialogFor(db, job.user_id, job.title);
    for (const [id, message] of chosen) {
      putMessage(db, {
        dialog, source: "forwards", chat: job.bot_chat_id, id, author: message.author_id ?? null,
        at: message.at, text: message.text, parent: parents.get(id),
      });
    }
    db.run(`INSERT INTO imports(id, dialog, source, saved, skipped, completed_at)
            VALUES (?, ?, 'forwards', ?, ?, ?)`,
      job.job_id, dialog, chosen.size, job.messages.length - chosen.size, now);
    return receipt(lookup(db, job.job_id));
  });
}

// Вход отсортирован по зоне и дате. Объединение соседних календарных
// интервалов разных зон могло бы скрыть пропуск в фактическом охвате.
function addPeriod(periods, row) {
  const prior = periods.at(-1);
  if (prior && prior.time_zone === row.time_zone
    && Date.parse(row.date_from) - Date.parse(prior.date_to) <= 86_400_000) {
    if (row.date_to > prior.date_to) prior.date_to = row.date_to;
  } else {
    periods.push(periodOf(row));
  }
}

export function dialogs(db) {
  const rows = db.all("SELECT ref AS dialog, peer_id AS user_id, title FROM dialogs ORDER BY title, ref LIMIT 51");
  if (rows.length > 50) throw new Error("result_too_large");
  const items = rows.map(row => {
    const item = { ...row, periods: [], has_forwards: false, interrupted: [] };
    const imports = db.all(`SELECT * FROM imports WHERE dialog = ?
      ORDER BY time_zone, date_from, date_to, id`, row.dialog);
    for (const entry of imports) {
      if (!entry.completed_at) {
        item.interrupted.push({ import_id: entry.id, period: periodOf(entry) });
      } else {
        if (!item.last_import_at || item.last_import_at < entry.completed_at) {
          item.last_import_at = entry.completed_at;
        }
        if (entry.source === "forwards") item.has_forwards = true;
        else addPeriod(item.periods, entry);
      }
      if (item.interrupted.length > 10 || item.periods.length > 50) {
        throw new Error("result_too_large");
      }
    }
    return item;
  });
  return { dialogs: items };
}

export function removeDialog(db, job) {
  return transaction(db, () => {
    db.run(`INSERT OR IGNORE INTO cancelled_imports(id)
            SELECT id FROM imports WHERE dialog = ?`, job.dialog);
    for (const id of job.cancelled_import_ids) {
      if (db.get("SELECT 1 FROM imports WHERE id = ? AND dialog <> ?", id, job.dialog)) {
        throw new Error("import_gone");
      }
      db.run("INSERT OR IGNORE INTO cancelled_imports(id) VALUES (?)", id);
    }
    // Отсутствие диалога при повторе после потерянного отчёта безопасно.
    db.run("DELETE FROM dialogs WHERE ref = ?", job.dialog);
    return { deleted: job.dialog };
  });
}
