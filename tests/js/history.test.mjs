import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import {
  dialogs, historyPage, preview, removeDialog, saveForwards,
} from "../../miniapp/src/history.js";
import { recordConsent, revokeConsent } from "../../miniapp/src/consents.js";
import { makeDb } from "./helpers.mjs";

const load = path => JSON.parse(readFileSync(new URL(path, import.meta.url), "utf8"));
const source = load("../fixtures/dialogs.json");
const examples = load("../../contracts/examples.json");
const lena = examples.import.job;
const ira = { ...lena, user_id: 2002, job_id: "j_ira" };
const forwards = examples.save_forwards.job;
const decision = {
  selected: [801, 802, 803, 805],
  links: [{ child: 802, parent: 801 }, { child: 803, parent: 801 }],
};
const now = source.import.completed_at;
const later = "2025-09-10T12:15:00Z";
const count = db => db.get("SELECT count(*) AS n FROM messages").n;
const ids = db => db.all("SELECT source_id FROM messages ORDER BY source_id").map(m => m.source_id);
const match = (db, word) => db.get("SELECT count(*) AS n FROM message_fts WHERE message_fts MATCH ?", word).n;

function database(t, owner) {
  const db = makeDb(owner);
  t.after(() => db.close?.());
  return db;
}

function finish(db, job, fixture = source, time = now) {
  for (let page = 0; page < 20; page++) {
    const { done, result } = historyPage(db, job, fixture, time);
    if (done) return result;
  }
  assert.fail("Импорт не завершился");
}

function expectedReceipt(example, dialog) {
  const { v, job_id, attempt, status, ...payload } = example.result;
  return { ...payload, dialog };
}

test("страницы от новых к старым, в том числе медиа, и квитанция после обрыва связи", t => {
  const db = database(t);
  const first = historyPage(db, lena, source, now);
  const { dialog, import_id } = first.result;
  assert.equal(first.done, false);
  assert.equal(first.total, 14);
  assert.deepEqual(first.result, { dialog, import_id: lena.job_id, saved: 1, skipped: 1 });
  assert.deepEqual(ids(db), [114]);
  const media = historyPage(db, lena, source, now);
  assert.equal(media.currentDay, "2025-02-13");
  assert.deepEqual(media.result, { ...first.result, skipped: 3 });
  assert.equal(db.get("SELECT cursor FROM imports").cursor, 4);
  assert.deepEqual(dialogs(db).dialogs, [{
    dialog, user_id: 2001, title: "Лена", periods: [], has_forwards: false,
    interrupted: [{ import_id, period: lena.period }],
  }]);

  const resume = { ...examples.resume.job, dialog, import_id };
  const reopened = structuredClone(source);
  for (let page = 0; page < 4; page++) historyPage(db, resume, reopened, now);
  assert.ok(ids(db).includes(103));
  assert.ok(!ids(db).includes(101));
  const result = finish(db, resume);
  assert.deepEqual(result, expectedReceipt(examples.import, dialog));
  assert.deepEqual(ids(db), [101, 102, 103, 104, 105, 106, 107, 114]);
  assert.equal(db.get("SELECT count(*) AS n FROM reply_edges").n, 3);
  assert.equal(match(db, "Подпись"), 0);
  assert.deepEqual(dialogs(db).dialogs, [{ ...examples.dialogs.result.dialogs[0], dialog }]);
  assert.deepEqual(finish(db, { ...lena, attempt: 2 }, null, later), result);
  assert.deepEqual(finish(db, resume, null, later), result);
  assert.equal(count(db), 8);
});

test("возобновление одного из двух импортов, пробелы в охвате и время последнего успеха", t => {
  const db = database(t);
  const period = (from, to) => ({
    date_from: "2025-02-" + from, date_to: "2025-02-" + to, time_zone: "UTC",
  });
  const early = { ...lena, job_id: "j_a", period: period("01", "04") };
  const late = { ...lena, job_id: "j_b", period: period("10", "20") };
  const { dialog } = historyPage(db, early, source, now).result;
  historyPage(db, late, source, now);
  assert.equal(dialogs(db).dialogs[0].interrupted.length, 2);
  const resume = { ...examples.resume.job, dialog, import_id: late.job_id };
  assert.throws(() => finish(db, { ...resume, dialog: "d_other" }), /scope_gone/);
  assert.throws(() => finish(db, { ...resume, import_id: "j_other" }), /import_gone/);
  assert.deepEqual(finish(db, resume).period, late.period);
  const item = dialogs(db).dialogs[0];
  assert.deepEqual(item.interrupted, [{ import_id: early.job_id, period: early.period }]);
  assert.deepEqual(item.periods, [late.period]);
  assert.equal(item.last_import_at, now);
  finish(db, early, source, later);
  finish(db, { ...lena, job_id: "j_c", period: period("03", "06") });
  finish(db, { ...lena, job_id: "j_d", period: period("07", "07") });
  assert.deepEqual(dialogs(db).dialogs[0].periods, [period("01", "07"), late.period]);
  assert.equal(dialogs(db).dialogs[0].last_import_at, later);
});

test("календарные границы учитывают часовой пояс, смену суток и переход на летнее время", t => {
  const db = database(t);
  finish(db, { ...lena, period: { ...lena.period, time_zone: "Asia/Yekaterinburg" } });
  assert.deepEqual(ids(db), [100, 101, 102, 103, 104, 105, 106, 107]);
  const spring = structuredClone(source);
  spring.dialogs[0].messages = [
    "2025-03-09T04:59:59Z", "2025-03-09T05:00:00Z", "2025-03-10T03:59:59Z", "2025-03-10T04:00:00Z",
  ].map((at, i) => ({ id: i + 1, type: "text", from: 2001, text: "Весна", at }));
  const shifted = database(t);
  const period = { date_from: "2025-03-09", date_to: "2025-03-09", time_zone: "America/New_York" };
  finish(shifted, { ...lena, period }, spring);
  assert.deepEqual(ids(shifted), [2, 3]);
});

test("доступна только синтетика, ID её владельца заменяется реальным ID", t => {
  const db = database(t, 777);
  assert.throws(() => finish(db, lena, { ...source, synthetic: false }), /source_unavailable/);
  assert.throws(() => finish(db, { ...lena, user_id: 2222 }), /source_unavailable/);
  for (const change of [{ date_to: "2025-02-29" }, { date_to: "2025-01-31" }, { time_zone: "No/Such" }]) {
    const period = { ...lena.period, ...change };
    assert.throws(() => finish(db, { ...lena, period }), /source_unavailable/);
  }
  assert.deepEqual(dialogs(db), { dialogs: [] });
  const fixture = structuredClone(source);
  fixture.dialogs[0].messages.push({ ...fixture.dialogs[0].messages[1], id: 116, from: 2002 });
  fixture.dialogs[0].messages.push({ ...fixture.dialogs[0].messages[1], id: 117, photo: [] });
  assert.equal(finish(db, lena, fixture).skipped, 8);
  assert.equal(db.get("SELECT author_id FROM messages WHERE source_id = 101").author_id, 777);
  assert.equal(count(db), 8);
});

test("ошибка в конце страницы откатывает тексты, FTS и курсор", t => {
  const db = database(t);
  historyPage(db, lena, source, now);
  db.exec(`CREATE TEMP TRIGGER interrupt BEFORE UPDATE ON imports
    WHEN NEW.cursor = 8 BEGIN SELECT RAISE(ABORT, 'simulated failure'); END`);
  historyPage(db, lena, source, now);
  historyPage(db, lena, source, now);
  assert.throws(() => historyPage(db, lena, source, now));
  assert.equal(db.get("SELECT cursor FROM imports").cursor, 6);
  assert.equal(match(db, "Японию"), 0);
  assert.deepEqual(ids(db), [114]);
  db.exec("DROP TRIGGER interrupt");
  assert.equal(finish(db, lena).saved, 8);
});

test("предпросмотр без записи, явные связи, неизвестный автор, повторная выдача", t => {
  const db = database(t);
  const shown = preview(db, forwards);
  assert.deepEqual(shown.messages.filter(m => m.duplicate).map(m => m.bot_message_id), [804]);
  assert.equal(shown.messages[4].author_id, undefined);
  assert.equal(count(db), 0);
  assert.deepEqual(dialogs(db), { dialogs: [] });
  const result = saveForwards(db, forwards, decision, now);
  assert.deepEqual(result, expectedReceipt(examples.save_forwards, result.dialog));
  assert.deepEqual(ids(db), decision.selected);
  assert.equal(db.get("SELECT author_id FROM messages WHERE source_id = 805").author_id, null);
  assert.equal(db.get("SELECT count(*) AS n FROM reply_edges").n, 2);
  assert.equal(db.get("SELECT sent_at FROM messages WHERE source_id = 801").sent_at, "2025-02-01T00:00:00Z");
  assert.deepEqual(dialogs(db).dialogs[0], {
    dialog: result.dialog, user_id: 2001, title: "Лена", periods: [],
    last_import_at: now, has_forwards: true, interrupted: [],
  });
  assert.deepEqual(preview(db, forwards), { receipt: result });
  assert.deepEqual(saveForwards(db, { ...forwards, attempt: 2 }, null, later), result);
  const again = {
    ...forwards, job_id: "j_again", messages: [{ ...forwards.messages[2], bot_message_id: 850 }],
  };
  assert.equal(preview(db, again).messages[0].duplicate, true);
  saveForwards(db, again, { selected: [850], links: [] }, later);
  assert.equal(count(db), 5);
  assert.equal(db.get("SELECT parent_id FROM messages WHERE source_id = 850").parent_id, null);
});

test("нельзя подставить чужого автора, неизвестную реплику или неподтверждённую связь", t => {
  const db = database(t);
  for (const change of [{ author_id: 2002 }, { origin: "hidden_user" }, { at: "" }, { caption: "Подпись" }]) {
    const modified = { ...forwards, messages: [{ ...forwards.messages[0], ...change }] };
    assert.throws(() => preview(db, modified), /source_unavailable/);
  }
  for (const choice of [
    { selected: [801, 900], links: [] },
    { selected: [801, 801], links: [] },
    { ...decision, links: [{ child: 801, parent: 802 }] },
    { ...decision, links: [{ child: 804, parent: 801 }] },
    { ...decision, links: [{ child: 803, parent: 801 }, { child: 803, parent: 802 }] },
  ]) {
    assert.throws(() => saveForwards(db, forwards, choice, now), /cancelled/);
  }
  assert.deepEqual(dialogs(db), { dialogs: [] });
});

const proof = messageIds => ({
  owner: { user_id: 1001, accepted_at: now, proof: "fixture:owner" },
  peer: { user_id: 2001, accepted_at: now, proof: "fixture:peer" },
  messageIds,
});

function putVector(db, consent, row) {
  const bytes = new Uint8Array(1536);
  bytes.set([0, 0, 128, 63]);
  db.run("INSERT INTO vectors VALUES (?, ?, 'e5s-fd1525a9-p1', ?)", consent, row, bytes);
}

test("повторный импорт и правка сохраняют идентичность сообщения, снимают согласие и обновляют FTS", t => {
  const db = database(t);
  const { dialog } = finish(db, lena);
  finish(db, ira);
  const row = db.get("SELECT row_id FROM messages WHERE source_id = 103").row_id;
  const consent = recordConsent(db, dialog, proof([row]), now);
  putVector(db, consent, row);
  finish(db, { ...lena, job_id: "j_repeat" });
  assert.equal(db.get("SELECT message_id FROM vectors").message_id, row);
  const fixture = structuredClone(source);
  fixture.dialogs[0].messages.find(m => m.id === 103).text = "Из Осы.";
  finish(db, { ...lena, job_id: "j_edit" }, fixture, later);
  assert.equal(count(db), 10);
  assert.equal(db.get("SELECT row_id FROM messages WHERE source_id = 103").row_id, row);
  assert.equal(match(db, "Кунгура"), 0);
  assert.equal(match(db, "Осы"), 1);
  assert.equal(db.get("SELECT count(*) AS n FROM vectors").n, 0);
  assert.equal(db.get("SELECT count(*) AS n FROM consent_scope").n, 0);
  assert.throws(() => putVector(db, consent, row));
});

test("согласие требует обеих сторон, снимок закрыт от расширения, отзыв необратим", t => {
  const db = database(t);
  const { dialog } = saveForwards(db, forwards, decision, now);
  const row = id => db.get("SELECT row_id FROM messages WHERE source_id = ?", id).row_id;
  const inputs = proof([row(801)]);
  assert.throws(() => recordConsent(db, dialog, { ...inputs, peer: inputs.owner }, now), /cancelled/);
  assert.throws(() => recordConsent(db, dialog, proof([row(801), row(805)]), now), /cancelled/);
  assert.equal(db.get("SELECT count(*) AS n FROM consents").n, 0);
  const consent = recordConsent(db, dialog, inputs, now);
  assert.throws(() => db.run("INSERT INTO consent_scope VALUES (?, ?, ?)", dialog, consent, row(802)));
  putVector(db, consent, row(801));
  assert.throws(() => revokeConsent(db, dialog, 2002, now), /cancelled/);
  revokeConsent(db, dialog, 2001, now);
  revokeConsent(db, dialog, 1001, later);
  const existing = db.get("SELECT revoked_at, revoked_by FROM consents WHERE id = ?", consent);
  assert.equal(existing.revoked_by, 2001);
  assert.equal(existing.revoked_at, now);
  assert.equal(db.get("SELECT count(*) AS n FROM vectors").n, 0);
  assert.throws(() => putVector(db, consent, row(801)));
  const renewed = recordConsent(db, dialog, inputs, later);
  assert.notEqual(renewed, consent);
  revokeConsent(db, dialog, 1001, later);
  assert.equal(db.get("SELECT revoked_by FROM consents WHERE id = ?", renewed).revoked_by, 1001);
});

test("удаление, поздний повтор и переподключение не затрагивают другие диалоги", t => {
  const db = database(t);
  const { dialog } = finish(db, lena);
  const other = finish(db, ira);
  const row = db.get("SELECT row_id FROM messages WHERE source_id = 103").row_id;
  putVector(db, recordConsent(db, dialog, proof([row]), now), row);
  const job = { command: "delete", dialog, cancelled_import_ids: [forwards.job_id, lena.job_id] };
  assert.throws(() => removeDialog(db, { ...job, cancelled_import_ids: [ira.job_id] }), /import_gone/);
  assert.equal(count(db), 10);
  assert.equal(db.get("SELECT count(*) AS n FROM cancelled_imports").n, 0);
  assert.deepEqual(removeDialog(db, job), { deleted: dialog });
  assert.equal(count(db), 2);
  assert.equal(match(db, "Кунгура"), 0);
  assert.equal(db.get("SELECT count(*) AS n FROM reply_edges").n, 1);
  assert.equal(db.get("SELECT count(*) AS n FROM consents").n, 0);
  assert.equal(db.get("SELECT count(*) AS n FROM vectors").n, 0);
  assert.equal(db.get("SELECT count(*) AS n FROM cancelled_imports").n, 2);
  assert.throws(() => finish(db, lena), /import_gone/);
  assert.throws(() => preview(db, forwards), /import_gone/);
  assert.throws(() => saveForwards(db, forwards, decision, now), /import_gone/);
  assert.deepEqual(finish(db, ira), other);
  const restored = finish(db, { ...lena, job_id: "j_restored" });
  assert.notEqual(restored.dialog, dialog);
  assert.deepEqual(removeDialog(db, job), { deleted: dialog });
  assert.equal(count(db), 10);
  db.exec("INSERT INTO message_fts(message_fts, rank) VALUES ('integrity-check', 1)");
  assert.deepEqual(db.all("PRAGMA foreign_key_check"), []);
});

test("лимиты списка диалогов не приводят к молчаливому усечению", t => {
  const db = database(t);
  for (let i = 0; i < 11; i++) historyPage(db, { ...lena, job_id: "j_" + i }, source, now);
  assert.throws(() => dialogs(db), /result_too_large/);
  const periods = database(t);
  for (let i = 0; i < 51; i++) {
    const day = new Date(Date.UTC(2024, 0, 1 + 2 * i)).toISOString().slice(0, 10);
    const period = { date_from: day, date_to: day, time_zone: "UTC" };
    const empty = finish(periods, { ...lena, job_id: "j_" + i, period });
    assert.equal(empty.saved, 0);
    assert.equal(empty.skipped, 0);
  }
  assert.throws(() => dialogs(periods), /result_too_large/);
  const many = database(t);
  for (let i = 1; i <= 51; i++) many.run("INSERT INTO dialogs VALUES (?, ?, ?)", "d_" + i, i, "Диалог");
  assert.throws(() => dialogs(many), /result_too_large/);
});
