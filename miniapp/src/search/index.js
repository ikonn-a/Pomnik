import { answers, planQuery, sameQuestion, words } from "./lexical.js";

function compare(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

function byRelevance(a, b) {
  return b.priority - a.priority || b.exact - a.exact || b.score - a.score
    || compare(b.row.sent_at, a.row.sent_at) || compare(a.row.dialog, b.row.dialog)
    || compare(a.row.source, b.row.source) || a.row.source_id - b.row.source_id;
}

function quote(dialog, row) {
  const author = row.author_id === dialog.owner_id ? "Я"
    : row.author_id === dialog.peer_id ? dialog.title : "Скрытый автор";
  return { source: row.source, author, at: row.sent_at, text: row.body };
}

function linkedAnswers(db, dialog, question, plan) {
  let parents = [question.row_id];
  const found = [];
  for (let depth = 1; depth <= 2 && parents.length; depth++) {
    const children = db.all(`
      SELECT m.* FROM reply_edges e JOIN messages m ON m.row_id = e.child
       WHERE e.dialog = ? AND m.author_id = ? AND e.parent IN (${parents.map(() => "?").join(",")})
       ORDER BY m.sent_at, m.source_id`, dialog.ref, dialog.peer_id, ...parents);
    // Уточнения от нерелевантной ветки тоже исключаются. По reply_edges
    // потомок всегда позже родителя, поэтому достаточно первых двух веток.
    const accepted = children.filter(row => answers(plan, row.body, true)).slice(0, 2);
    found.push(...accepted);
    parents = accepted.map(row => row.row_id);
  }
  return found.sort((a, b) => compare(a.sent_at, b.sent_at) || a.source_id - b.source_id).slice(0, 2);
}

function matches(db, dialog, query) {
  const plan = planQuery(query, words(dialog.title));
  if (!plan) return [];
  const rows = db.all(`
    SELECT m.* FROM message_fts JOIN messages m ON m.row_id = message_fts.rowid
     WHERE message_fts MATCH ? AND m.dialog = ?
     ORDER BY bm25(message_fts), m.sent_at DESC, m.source, m.source_id
     LIMIT 20`, plan.match, dialog.ref);

  const used = new Set();
  const candidates = rows.map((row, i) => {
    const hit = {
      dialog: dialog.ref, title: dialog.title, last_import_at: dialog.last_import_at, answers: [],
    };
    if (row.author_id === dialog.owner_id && sameQuestion(plan, row.body)) {
      hit.question = quote(dialog, row);
      for (const reply of linkedAnswers(db, dialog, row, plan)) {
        hit.answers.push(quote(dialog, reply));
        used.add(reply.row_id);
      }
    } else if (row.author_id === dialog.peer_id && answers(plan, row.body, false)) {
      hit.answers.push(quote(dialog, row));
    } else {
      hit.topic = quote(dialog, row);
    }
    const exact = (" " + words(row.body).join(" ") + " ").includes(" " + plan.exact + " ");
    const priority = hit.answers.length ? 2 : hit.question ? 1 : 0;
    return { row, hit, priority, exact, score: 1 / (60 + i + 1) };
  });
  return candidates.filter(({ row }) => !used.has(row.row_id));
}

// Вызывается внутри Worker после проверки локальной базы. В режиме без
// модели векторы не читаются, запрос и история остаются на устройстве.
export function search(db, { query, scope }) {
  const dialogs = db.all(`
    SELECT d.ref, d.title, d.peer_id, owner_id, max(i.completed_at) AS last_import_at
      FROM dialogs d CROSS JOIN identity LEFT JOIN imports i ON i.dialog = d.ref
     WHERE ? = 'all' OR d.ref = ?
     GROUP BY d.ref`, scope, scope);
  if (scope !== "all" && !dialogs.length) return { error: "scope_gone" };
  const tokens = words(query);
  const named = dialogs.filter(d => {
    const name = words(d.title);
    return name.length && name.every(word => tokens.includes(word));
  });
  const selected = named.length ? named : dialogs;
  const ready = selected.filter(d => d.last_import_at);
  if (!ready.length) return { error: "import_incomplete" };
  const incomplete = selected.length - ready.length;
  if (incomplete > 50) return { error: "result_too_large" };

  const ranked = ready.flatMap(d => matches(db, d, query)).sort(byRelevance);
  const result = { hits: ranked.slice(0, 3).map(item => item.hit), fallback: "lexical" };
  if (incomplete) result.incomplete_dialogs = incomplete;
  return result;
}
