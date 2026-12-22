import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { saveForwards } from "../../miniapp/src/history.js";
import { search } from "../../miniapp/src/search/index.js";
import { makeDb } from "./helpers.mjs";

const fixture = JSON.parse(readFileSync(new URL("../fixtures/dialogs.json", import.meta.url), "utf8"));
const [lena, ira] = fixture.dialogs;
const { owner_id: owner, import: period } = fixture;
const origin = "Мы уже обсуждали, откуда Лена?";

function dialog(db, peer, completed = period.completed_at, source = "history") {
  db.run("INSERT INTO dialogs(ref, peer_id, title) VALUES (?, ?, ?)", peer.ref, peer.user_id, peer.title);
  const dates = source === "history" ? [period.date_from, period.date_to, period.time_zone] : [null, null, null];
  db.run(`INSERT INTO imports(id, dialog, source, date_from, date_to, time_zone, completed_at)
          VALUES (?, ?, ?, ?, ?, ?, ?)`, "j_" + peer.user_id, peer.ref, source, ...dates, completed);
}

function add(db, peer, message, source = "history", chat = peer.user_id) {
  db.run(`INSERT INTO messages(dialog, source, chat_id, source_id, author_id, sent_at, body, parent_id)
          VALUES (?, ?, ?, ?, ?, ?, ?, ?)`,
    peer.ref, source, chat, message.id, message.from, message.at, message.text, message.reply_to ?? null);
}

function history(t) {
  const db = makeDb(owner);
  t.after(() => db.close?.());
  for (const peer of [lena, ira]) {
    dialog(db, peer);
    for (const row of peer.messages) {
      if (row.type === "text" && row.at.slice(0, 10) >= period.date_from && row.at.slice(0, 10) <= period.date_to) {
        add(db, peer, row);
      }
    }
  }
  return db;
}

function quote(id) {
  const row = lena.messages.find(m => m.id === id);
  return { source: "history", author: row.from === owner ? "Я" : lena.title, at: row.at, text: row.text };
}

function expected(hit) {
  return {
    hits: [{ title: lena.title, dialog: lena.ref, last_import_at: period.completed_at, ...hit }],
    fallback: "lexical",
  };
}

test("Перефраз, ответ без вопроса, неподтверждённая дата и похожая тема", t => {
  const db = history(t);
  const found = expected({ question: quote(101), answers: [quote(102), quote(103)] });
  assert.deepEqual(search(db, { scope: lena.ref, query: origin }), found);
  assert.deepEqual(search(db, { scope: "all", query: origin }), found);
  assert.deepEqual(search(db, { scope: lena.ref, query: "Был ли вопрос о дате переезда?" }),
    expected({ question: quote(105), answers: [] }));
  assert.deepEqual(search(db, { scope: lena.ref, query: "Где Лена училась?" }),
    expected({ answers: [quote(114)] }));
  assert.deepEqual(search(db, { scope: lena.ref, query: "Лена жила в Японии?" }),
    expected({ topic: quote(107), answers: [] }));
});

test("Единственный кандидат — вопрос. Без связей соседние сообщения не доказывают ответ", t => {
  const db = history(t);
  const query = "«" + quote(101).text + "»";
  const scope = lena.ref;
  assert.deepEqual(search(db, { query, scope }),
    expected({ question: quote(101), answers: [quote(102), quote(103)] }));
  db.run("UPDATE messages SET parent_id = NULL WHERE dialog = ?", scope);
  assert.deepEqual(search(db, { query, scope }), expected({ question: quote(101), answers: [] }));
});

test("Пересылки в выдаче сохраняют источник и используют только подтверждённые связи", t => {
  const { save_forwards: { job } } = JSON.parse(readFileSync(
    new URL("../../contracts/examples.json", import.meta.url), "utf8"));
  const edges = [{ child: 802, parent: 801 }, { child: 803, parent: 801 }];
  for (const links of [[], edges]) {
    const db = makeDb(owner);
    t.after(() => db.close?.());
    const choice = { selected: [801, 802, 803, 805], links };
    const { dialog: scope } = saveForwards(db, job, choice, period.completed_at);
    const [hit] = search(db, { scope, query: origin }).hits;
    assert.deepEqual(hit.question, { ...quote(101), source: "forwards" });
    assert.deepEqual(hit.answers, links.map(({ child }) => {
      const { at, text } = job.messages.find(message => message.bot_message_id === child);
      return { at, text, author: job.title, source: "forwards" };
    }));
    const [topic] = search(db, { scope, query: "Где Лена училась?" }).hits;
    assert.equal(topic.topic.author, "Скрытый автор");
    assert.deepEqual(topic.answers, []);
  }
});

test("Общая выдача не склеивает цепочки с одинаковыми номерами у двух собеседников", t => {
  const db = history(t);
  const { hits } = search(db, { scope: "all", query: "Откуда ты?" });
  assert.deepEqual(hits.map(hit => [hit.dialog, hit.answers.map(row => row.text)]), [
    [ira.ref, ["В Туле."]],
    [lena.ref, [quote(102).text, quote(103).text]],
  ]);
});

test("Граф исключает другой предмет, неизвестного автора и другую личку", t => {
  const db = makeDb(owner);
  t.after(() => db.close?.());
  dialog(db, lena, period.completed_at, "forwards");
  function forward(id, text, from, reply_to, chat = owner) {
    add(db, lena, { id, text, from, reply_to, at: "2025-02-01T09:00:00Z" }, "forwards", chat);
  }
  forward(1, "Откуда ты?", owner);
  forward(2, "Я купила билеты из Рима.", lena.user_id, 1);
  forward(3, "Из Берлина.", lena.user_id, 2);
  forward(4, "Я из Парижа.", null, 1);
  forward(5, "Я из Москвы.", lena.user_id, 1, 9090);
  forward(6, "Я из Сибири.", lena.user_id, 1);
  forward(7, "Из Омска.", lena.user_id, 6);
  const [hit] = search(db, { scope: lena.ref, query: "Откуда Лена?" }).hits;
  assert.equal(hit.question.author, "Я");
  assert.deepEqual(hit.answers.map(r => [r.text, r.source, r.author]), [
    ["Я из Сибири.", "forwards", lena.title], ["Из Омска.", "forwards", lena.title],
  ]);
  const [hidden] = search(db, { scope: lena.ref, query: "Парижа" }).hits;
  assert.equal(hidden.topic.author, "Скрытый автор");
  assert.deepEqual(hidden.answers, []);
});

test("Временная реплика принимается по связи, соседний предмет и неопределённость исключены", t => {
  const db = history(t);
  db.run("UPDATE messages SET body = ? WHERE dialog = ? AND source_id = 106", "Двадцатого? Не знаю.", lena.ref);
  const request = { scope: lena.ref, query: "Когда переезд?" };
  assert.deepEqual(search(db, request).hits[0].answers, []);
  db.run("UPDATE messages SET body = ? WHERE dialog = ? AND source_id = 106", "Завтра куплю билеты.", lena.ref);
  assert.deepEqual(search(db, request).hits[0].answers, []);
  db.run("UPDATE messages SET body = ? WHERE dialog = ? AND source_id = 106", "13 мая в 19:30.", lena.ref);
  assert.equal(search(db, request).hits[0].answers[0].text, "13 мая в 19:30.");
});

test("Отсутствующая область, смешанный состав и незавершённая загрузка", t => {
  const db = history(t);
  const query = "Кунгура";
  db.run("UPDATE imports SET completed_at = NULL WHERE dialog = ?", ira.ref);
  assert.deepEqual(search(db, { query, scope: ira.ref }), { error: "import_incomplete" });
  assert.equal(search(db, { query, scope: "all" }).incomplete_dialogs, 1);
  db.run("DELETE FROM dialogs WHERE ref = ?", lena.ref);
  assert.deepEqual(search(db, { query, scope: lena.ref }), { error: "scope_gone" });
  assert.deepEqual(search(db, { query, scope: "all" }), { error: "import_incomplete" });
});

test("Обязательный счётчик пропущенных диалогов нельзя сокращать до лимита", t => {
  const db = history(t);
  for (let i = 1; i <= 51; i++) {
    dialog(db, { ref: "d_" + i, user_id: 3000 + i, title: "Тест " + i }, null);
  }
  assert.deepEqual(search(db, { query: "Кунгура", scope: "all" }), { error: "result_too_large" });
});

test("После редактирования поиск не возвращает старый текст", t => {
  const db = history(t);
  const request = { query: "Кунгура", scope: "all" };
  assert.equal(search(db, request).hits.length, 1);
  db.run("UPDATE messages SET body = 'Из Осы.' WHERE dialog = ? AND source_id = 103", lena.ref);
  assert.deepEqual(search(db, request), { hits: [], fallback: "lexical" });
  assert.equal(search(db, { scope: "all", query: origin }).hits[0].answers[1].text, "Из Осы.");
});

test("Точная фраза, кавычки и операторы FTS не расширяют область поиска", t => {
  const db = history(t);
  const scope = lena.ref;
  assert.equal(search(db, { scope, query: '"Пермского края"' }).hits.length, 1);
  assert.equal(search(db, { scope, query: '"Пермского города"' }).hits.length, 0);
  for (const query of ['"Пермского" OR "Кунгура"', '"*"', "NEAR(*):((( NOT -", "Туле", "Лена"]) {
    assert.deepEqual(search(db, { scope, query }), { hits: [], fallback: "lexical" });
  }
});

test("Три лучших совпадения. Одинаковый ранг разрешается датой, затем ID", t => {
  const db = history(t);
  for (const id of [302, 301, 304, 303]) {
    const at = id === 304 ? "2025-02-21T11:00:00Z" : "2025-02-20T11:00:00Z";
    add(db, lena, { id, at, from: lena.user_id, text: "Облако " + id });
  }
  const { hits } = search(db, { query: "Облако", scope: "all" });
  assert.deepEqual(hits.map(hit => hit.topic.text), ["Облако 304", "Облако 301", "Облако 302"]);
});
