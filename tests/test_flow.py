import json
import unittest

from aiogram.types import Update

from pomnik.bot.contract import Refusal
from pomnik.bot.delivery import Delivery, retry
from pomnik.bot.forwards import select_forward
from pomnik.bot.handlers import Handlers
from pomnik.bot.jobs import Queue, TTL, tag
from pomnik.bot.presentation import results, split_text
from support import (DB, EXAMPLES, FORWARDS, ORIGIN, OTHER, PERIOD, Telegram, bind, enqueue,
                     memory, ready, result, update)


class BotFlow(unittest.TestCase):
    def setUp(self):
        self.q = memory(self)
        self.bot = Handlers(self.q, ORIGIN, android_verified=True)

    def send(self, *args, **kwargs):
        raw = update(self.q.offset or 1, *args, **kwargs)
        return self.bot.process(Update.model_validate(raw))

    def test_only_owner_and_private(self):
        for kwargs in ({"owner": 42}, {"kind": "group"}, {"chat": 2001}, {"owner": 77, "data": "demo:2001"}):
            self.assertFalse(self.send("/demo 2001 2025-02-01 2025-02-28 UTC", **kwargs).jobs)
        self.assertFalse(self.q.pending())
        self.send(message=FORWARDS["messages"][0])
        self.assertFalse(self.q.flow())
        bot = Handlers(self.q, ORIGIN)
        self.assertIn("выключены", bot.process(update(20, "/forward 2001 Лена")).replies[0].text)
        self.assertFalse(self.q.flow())

    def test_buttons_ignore_bot_message_and_idempotent_update(self):
        menu = self.send("/import").replies[0]
        self.assertIn("2001", self.send(menu.text, data="demo").replies[0].text)
        pending = update(3, menu.text, data="demo:2001,2002")
        out = self.bot.process(pending)
        self.assertEqual(len(out.jobs), 2)
        self.assertFalse(self.bot.process(pending).jobs)
        self.assertEqual([j["peer"] for j in self.q.pending()], [2001, 2002])
        self.assertEqual(self.q.offset, 4)
        self.assertIsNone(self.q.claim(DB))
        request = self.send(menu.text, data="forward").replies[0].markup.keyboard[0][0].request_users
        self.send(message={"users_shared": {"request_id": request.request_id,
                                           "users": [{"user_id": 2001, "first_name": "Лена"}]}})
        self.assertEqual(self.q.flow()["user_id"], 2001)

    def test_demo_can_only_issue_synthetic_forwards(self):
        self.q.owner = 987654
        self.bot = Handlers(self.q, ORIGIN, sample=FORWARDS)
        out = self.bot.process(update(1, "/sample", owner=987654))
        job_id, = out.jobs
        ready(self.q, job_id)
        job = self.q.claim(DB)
        self.assertEqual(job["bot_chat_id"], 987654)
        self.assertEqual(job["messages"][0]["author_id"], 987654)
        self.assertEqual(len(job["messages"]), 5)
        self.bot.process(update(2, "/forward 2001 Лена", owner=987654))
        self.assertFalse(self.q.flow())

    def test_fixture_to_actual_job(self):
        reply = self.send("/forward 2001 Лена").replies[0]
        self.assertIn("UTC", reply.text)
        for msg in FORWARDS["messages"]:
            count = self.send(message=msg).replies[0].text
        self.assertIn("Принято — 5. Пропущено — 2", count)
        task, = self.send(count, data="save").jobs
        self.assertFalse(self.q.flow())
        ready(self.q, task)
        job = self.q.claim(DB)
        self.assertEqual(job["messages"], EXAMPLES["save_forwards"]["job"]["messages"])
        self.assertNotIn("author_id", job["messages"][-1])
        self.q.accept(DB, result(job))
        self.assertIsNone(self.q.get(task)["body"])
        self.assertEqual(self.q.dialog("d_7f")["peer"], 2001)
        self.send(data="pick:" + tag("d_7f"))
        search, = self.send("Мы уже обсуждали, откуда Лена?").jobs
        self.assertEqual(self.q.get(search)["dialog"], "d_7f")

    def test_invalid_origins_and_forwarded_commands(self):
        msg = FORWARDS["messages"][0]
        origin = msg["forward_origin"]
        for change in ({"type": "channel"}, {"type": "chat"}, {"date": None}, {"sender_user": {"id": 789}}):
            self.assertIsNone(select_forward({**msg, "forward_origin": {**origin, **change}}, 1001, 2001))
        self.assertIsNone(select_forward({**msg, "voice": {}}, 1001, 2001))
        self.send("/forward 2001 Лена")
        self.send(message={**msg, "text": "/cancel"})
        self.assertEqual(self.q.flow()["messages"][0]["text"], "/cancel")
        self.send("/cancel")
        self.assertFalse(self.q.flow())

    def test_split_batches_and_expire_from_first_collection(self):
        self.send("/forward 2001 Лена")
        until = self.q.now() + TTL
        for i in range(11):
            self.send(message={**FORWARDS["messages"][0], "message_id": 810+i})
        self.q.clock.now += 60
        ids = self.send("/save").jobs
        self.assertEqual([len(json.loads(self.q.get(j)["body"])["messages"]) for j in ids], [10, 1])
        self.assertEqual(self.q.get(ids[1])["expires"], until)
        self.q.clock.now = until
        self.q.cleanup()
        self.assertFalse(self.q.pending())

    def test_atomic_batch_limit_and_rollback(self):
        with self.assertRaises(RuntimeError):
            with self.q.update(1):
                self.q.enqueue(1, 0, 1001, "import", user_id=2001, period=PERIOD)
                raise RuntimeError
        self.assertIsNone(self.q.offset)
        self.assertFalse(self.q.pending())
        with self.q.update(1):
            for i in range(99):
                self.q.enqueue(1, i, 1001, "import", user_id=2001, period=PERIOD)
        self.assertFalse(self.send(data="demo:2001,2002").jobs)
        self.assertEqual(self.q.import_count(), 99)
        self.assertEqual(len(self.send(data="demo:2002").jobs), 1)
        self.assertFalse(self.send(data="demo:2002").jobs)
        self.assertEqual(self.q.import_count(), 100)


class Recovery(unittest.TestCase):
    def setUp(self):
        self.q = memory(self)

    def test_first_reservation_and_progress(self):
        task = enqueue(self.q)
        self.q.claim(DB)
        with self.assertRaisesRegex(Refusal, "db_mismatch"):
            self.q.claim(OTHER)
        self.q.cancel(task)
        self.assertIsNone(self.q.config()["reservation"])
        job_id = enqueue(self.q)
        job = self.q.claim(OTHER)
        self.q.clock.now += 59
        progress = {k: v for k, v in result(job, status="progress").items() if k not in ("period", "last_import_at")}
        self.q.accept(OTHER, progress)
        self.assertEqual(self.q.get(job_id)["lease"], self.q.now()+60)
        self.q.cancel(job_id)
        enqueue(self.q, "dialogs")
        self.assertEqual(self.q.claim(OTHER)["command"], "dialogs")

    def test_restart_expiry_and_manual_continue(self):
        job_id = enqueue(self.q)
        q = self.q
        old = q.claim(DB)
        q = Queue(q.db, q.clock)
        for attempt in range(2, 6):
            with self.assertRaisesRegex(Refusal, "stale_attempt"):
                q.check(DB, result(old))
            job = q.claim(DB)
            self.assertEqual((job["job_id"], job["attempt"]), (job_id, attempt))
            q.clock.now += 60
        self.assertIsNone(q.claim(DB))
        self.assertEqual(q.get(job_id)["state"], "paused")
        q.resume(job_id)
        self.assertEqual(q.claim(DB)["attempt"], 6)
        q.clock.now += TTL
        q.cleanup()
        self.assertIsNone(q.get(job_id))
        with self.assertRaisesRegex(Refusal, "job_gone"):
            q.check(DB, result(old))

    def test_retryable_failure_and_duplicate_ack(self):
        job_id = enqueue(self.q)
        job = self.q.claim(DB)
        failure = {"v": 1, "status": "error", "error": "db_corrupt",
                   "job_id": job_id, "attempt": job["attempt"]}
        self.q.accept(DB, failure)
        self.q.accept(DB, failure)
        self.assertIsNone(self.q.claim(DB))
        self.assertTrue(self.q.get(job_id)["body"])
        self.q.resume(job_id)
        fresh = self.q.claim(DB)
        self.assertEqual(fresh["attempt"], 2)
        with self.assertRaisesRegex(Refusal, "stale_attempt"):
            self.q.accept(DB, failure)

    def test_deletion_survives_timeout_and_preserves_ira(self):
        q = self.q
        bind(q)
        bind(q, 2002, "d_2b")
        q.choose("d_7f")
        all_id = enqueue(q, "search", scope="all", query="Тест")
        late = q.claim(DB)
        first = enqueue(q)
        other = enqueue(q, user_id=2002)
        q.set_flow({"mode": "collect", "user_id": 2001, "messages": ["private"]})
        enqueue(q, "delete", dialog="d_7f")
        delete = q.claim(DB)
        self.assertEqual(delete["cancelled_import_ids"], [first])
        self.assertFalse(q.flow())
        for job_id in (all_id, first):
            self.assertIsNone(q.get(job_id)["body"])
        self.assertIsNotNone(q.get(other)["body"])
        with self.assertRaisesRegex(Refusal, "job_gone"):
            q.accept(DB, result(late))
        q.clock.now += TTL
        q = Queue(q.db, q.clock)
        with self.assertRaisesRegex(ValueError, "deleting"):
            enqueue(q)
        with self.assertRaisesRegex(ValueError, "deleting"):
            enqueue(q, "search", scope="all", query="Тест")
        enqueue(q, "delete", dialog="d_7f")
        again = q.claim(DB)
        self.assertEqual(again["cancelled_import_ids"], [first])
        q.accept(DB, result(again, deleted="d_7f"))
        with self.assertRaisesRegex(ValueError, "scope_gone"):
            enqueue(q, "search", scope=q.config()["scope"], query="Тест")
        self.assertTrue(q.dialog("d_2b"))
        self.assertFalse(q.dialog("d_7f"))


class TelegramDelivery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.q = memory(self)
        bind(self.q)
        self.tg = Telegram()
        self.delivery = Delivery(self.tg, self.q, ORIGIN)

    async def test_no_answer_before_wait_id(self):
        out = Handlers(self.q, ORIGIN).process(update(10, "Вопрос"))
        self.assertIsNone(self.q.claim(DB))
        await self.delivery.announce(out)
        job = self.q.claim(DB)
        self.assertEqual(job["query"], "Вопрос")
        value = result(job)
        value["hits"][0]["answers"][0] = {**value["hits"][0]["answers"][0], "text": "Я" * 4096}
        await self.delivery.finish(self.q.get(job["job_id"]), value)
        self.assertEqual([m["message_id"] for m in self.tg.edits], [101, 102])
        await self.delivery.finish(self.q.get(job["job_id"]), value)
        self.assertEqual(len(self.tg.sent), 2)
        self.assertEqual(len(self.tg.edits), 4)
        self.q.accept(DB, value)
        self.assertFalse(self.q.get(job["job_id"])["body"])

    async def test_deletion_between_parts(self):
        job_id = enqueue(self.q, "search", query="Тест", scope="all")
        job = self.q.claim(DB)
        value = result(job)
        hit = {**value["hits"][0], "answers": [{**value["hits"][0]["answers"][0], "text": "🧭" * 4096}]}
        value["hits"] = [hit]
        edits = []

        async def edit(**kwargs):
            edits.append(kwargs)
            enqueue(self.q, "delete", dialog="d_7f")

        self.tg.edit_message_text = edit
        with self.assertRaisesRegex(Refusal, "job_gone"):
            await self.delivery.finish(self.q.get(job_id), value)
        self.assertEqual(len(edits), 1)
        self.assertFalse(self.tg.sent)

    async def test_unknown_first_send_never_automatically_repeated(self):
        calls = []

        async def failed(*args, **kwargs):
            calls.append(True)
            raise TimeoutError

        self.tg.send_message = failed
        out = Handlers(self.q, ORIGIN).process(update(10, "Вопрос"))
        with self.assertRaises(TimeoutError):
            await self.delivery.announce(out)
        await Delivery(self.tg, Queue(self.q.db, self.q.clock), ORIGIN).restore()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.q.get(out.jobs[0])["state"], "paused")

    async def test_bounded_retries_and_packing(self):
        pauses = []

        async def fail():
            raise TimeoutError

        async def delay(value):
            pauses.append(value)

        with self.assertRaises(Refusal):
            await retry(fail, sleep=delay)
        self.assertEqual(pauses, [1, 2, 4, 8, 16])
        full = "🧭Привет\n" * 2200
        parts = list(split_text(full))
        self.assertEqual(full, "".join(parts))
        self.assertTrue(all(len(p.encode("utf-16-le")) <= 8192 for p in parts))
        item = EXAMPLES["dialogs"]["result"]["dialogs"][0]
        replies = results({"command": "dialogs"}, {"status": "ok", "dialogs": [item] * 50})
        self.assertLessEqual(len(replies), 7)
        self.assertEqual(sum(r.text.count("Лена") for r in replies), 50)
