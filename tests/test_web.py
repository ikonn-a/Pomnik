import asyncio
import copy
import json
import unittest

from aiohttp.test_utils import TestClient, TestServer
from jsonschema import Draft202012Validator

from pomnik.bot.contract import MAX_BODY, SPEC, Refusal, encode, validate
from pomnik.bot.delivery import Delivery
from pomnik.bot.web import create_app
from support import DB, EXAMPLES, ORIGIN, OTHER, TOKEN, Telegram, bind, enqueue, memory, result, sign


class Contract(unittest.TestCase):
    def test_examples_and_references(self):
        def walk(node):
            if isinstance(node, dict):
                if "$ref" in node:
                    self.assertTrue(node["$ref"].startswith("#/"))
                    at = SPEC
                    for part in node["$ref"][2:].split("/"):
                        at = at[part]
                for child in node.values():
                    walk(child)
            elif isinstance(node, list):
                for child in node:
                    walk(child)
        walk(SPEC)
        for schema in SPEC["components"]["schemas"].values():
            Draft202012Validator.check_schema(schema)
        for command, pair in EXAMPLES.items():
            with self.subTest(command=command):
                validate("Job", pair["job"])
                validate("Report", {"v": 1, "db_id": DB, "result": pair["result"]})

    def test_calendar_zones_and_duplicate_messages(self):
        period = EXAMPLES["import"]["job"]["period"]
        for change in ({"date_to": "2025-02-29"}, {"date_to": "2024-12-31"}, {"time_zone": "Mars/Moon"}):
            with self.assertRaises(Refusal):
                validate("Period", {**period, **change})
        job = copy.deepcopy(EXAMPLES["save_forwards"]["job"])
        job["messages"][-1]["author_id"] = 2001
        with self.assertRaises(Refusal):
            validate("Job", job)
        job["messages"][-1] = job["messages"][0]
        with self.assertRaises(Refusal):
            validate("Job", job)


class Web(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.q = memory(self)
        self.tg = Telegram()
        delivery = Delivery(self.tg, self.q, ORIGIN)
        self.client = TestClient(TestServer(create_app(self.q, TOKEN, ORIGIN, delivery, clock=self.q.clock)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.header = {"X-Telegram-Init-Data": sign(now=self.q.now()), "Content-Type": "application/json"}
        self.claim = {"v": 1, "db_id": DB}

    async def post(self, name="claim", payload=None, *, status=200, code=None, headers=None, raw=None):
        data = encode(self.claim if payload is None else payload) if raw is None else raw
        response = await self.client.post("/v1/jobs/" + name, data=data,
                                          headers=self.header if headers is None else headers)
        self.assertEqual(response.status, status)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertNotIn("Content-Encoding", response.headers)
        self.assertIn(str(status), SPEC["paths"]["/v1/jobs/" + name]["post"]["responses"])
        if status == 204:
            self.assertEqual(await response.read(), b"")
            return
        body = await response.json()
        validate("HttpError" if code else "Job", body)
        if code:
            self.assertEqual(body, {"v": 1, "error": code})
            if status in (429, 503):
                self.assertIn(int(response.headers["Retry-After"]), range(1, 61))
        return body

    async def report(self, value, status=204, code=None, db=DB):
        return await self.post("report", {"v": 1, "db_id": db, "result": value}, status=status, code=code)

    async def test_signed_age_owner_and_origin(self):
        now = self.q.now()
        for delta in (-300, 30):
            await self.post(headers={**self.header, "X-Telegram-Init-Data": sign(now=now + delta)}, status=204)
        good = sign(now=now)
        for raw in ("", good + "&auth_date=1", sign(now=now-301), sign(now=now+31), good+"1",
                    sign(now=now, token="wrong"), "x"*8193, sign(owner=True, now=now)):
            await self.post(headers={**self.header, "X-Telegram-Init-Data": raw}, status=401, code="unauthorized")
        for extra in ({"X-Telegram-Init-Data": sign(1002, now)}, {"Origin": "https://other.invalid"}):
            await self.post(headers={**self.header, **extra}, status=403, code="forbidden")
        await self.post("report", headers={}, status=401, code="unauthorized")
        self.assertIsNone(self.q.config()["reservation"])

    async def test_strict_json_and_limits(self):
        for raw in (b'{"v":1,"v":1}', b'{"a":{"k":1,"k":2}}', b'"\xff"', b'{"n":NaN}', b""):
            await self.post(raw=raw, status=400, code="bad_json")
        for extra in ({"Content-Type": "text/plain"}, {"Content-Type": "application/json;charset=iso-8859-1"},
                      {"Content-Encoding": "gzip"}):
            await self.post(headers={**self.header, **extra}, status=415, code="bad_media_type")
        await self.post(raw=encode(self.claim).ljust(MAX_BODY, b" "), status=204)
        await self.post(raw=b" "*(MAX_BODY+1), status=413, code="too_large")
        for value in (None, {}, {"v": 1, "db_id": None}, {**self.claim, "other": 1},
                      {"v": True, "db_id": DB}, {**self.claim, "v": 1.0}):
            await self.post(raw=encode(value), status=422, code="invalid_payload")

    async def test_claim_report_six_commands(self):
        enqueue(self.q)
        job = await self.post()
        await self.post(status=204)
        await self.post(payload={"v": 1, "db_id": OTHER}, status=409, code="db_mismatch")
        wrong = result(job, import_id="j_99")
        await self.report(wrong, 409, "wrong_result")
        await self.report(result(job), 409, "db_mismatch", db=OTHER)
        await self.report(result(job, last_import_at="2025-02-30T00:00:00Z"), 422, "invalid_payload")
        await self.report(result(job, job_id="j_missing"), 410, "job_gone")
        await self.report(result(job, attempt=2), 409, "stale_attempt")
        await self.report(result(job, period={**job["period"], "date_from": "2025-02-02"}), 409, "wrong_result")
        progress = {k: v for k, v in result(job, status="progress").items() if k not in ("period", "last_import_at")}
        await self.report(progress)
        self.assertFalse(self.tg.edits)
        await self.report(result(job))
        save = EXAMPLES["save_forwards"]["job"]
        enqueue(self.q, "save_forwards", **{k: save[k] for k in ("user_id", "title", "bot_chat_id", "messages")})
        job = await self.post()
        await self.report({**progress, "job_id": job["job_id"], "import_id": job["job_id"]}, 409, "wrong_result")
        await self.report(result(job, skipped=3), 409, "wrong_result")
        await self.report(result(job))
        enqueue(self.q, "dialogs")
        job = await self.post()
        dialog = {**result(job)["dialogs"][0], "user_id": 2001, "dialog": "d_7f",
                  "interrupted": [{"import_id": "j_old", "period": progress_period()}]}
        await self.report(result(job, dialogs=[dialog]))
        enqueue(self.q, "resume", dialog="d_7f", import_id="j_old")
        job = await self.post()
        await self.report(result(job, dialog="d_8"), 409, "wrong_result")
        await self.report(result(job))
        enqueue(self.q, "search", scope="d_7f", query="Тест")
        job = await self.post()
        wrong = result(job, hits=[{**result(job)["hits"][0], "dialog": "d_8"}])
        await self.report(wrong, 409, "wrong_result")
        await self.report({**EXAMPLES["dialogs"]["result"], "job_id": job["job_id"]}, 409, "wrong_result")
        await asyncio.gather(self.report(result(job)), self.report(result(job)))
        self.assertEqual(len(self.tg.edits), 5)
        self.assertIn("Кунгура", self.tg.edits[-1]["text"])
        self.assertIsNone(self.q.get(job["job_id"])["body"])
        enqueue(self.q, "delete", dialog="d_7f")
        job = await self.post()
        await self.report(result(job, deleted="d_other"), 409, "wrong_result")
        await self.report(result(job, deleted="d_7f"))
        self.assertIsNone(self.q.dialog("d_7f"))
        self.assertTrue(all(call["chat_id"] == 1001 for call in self.tg.edits))

    async def test_delivery_before_ack_and_safe_errors(self):
        bind(self.q)
        job_id = enqueue(self.q, "search", scope="all", query="DO-NOT-LOG")
        job = await self.post()
        called, release = asyncio.Event(), asyncio.Event()

        async def edit(**kwargs):
            called.set()
            await release.wait()
            raise RuntimeError("untrusted exception text")

        self.tg.edit_message_text = edit
        task = asyncio.create_task(self.report(result(job), 503, "unavailable"))
        await asyncio.wait_for(called.wait(), 2)
        self.assertFalse(task.done())
        self.assertEqual(self.q.get(job_id)["state"], "active")
        release.set()
        await task
        self.assertIn(b"DO-NOT-LOG", self.q.get(job_id)["body"])
        self.tg.edit_message_text = Telegram.edit_message_text.__get__(self.tg)
        await self.report(result(job))
        self.assertEqual(self.tg.edits[-1]["message_id"], 111)

    async def test_paused_claim_and_static_allowlist(self):
        for url in ("/", "/src/app.js", "/wasm/cipher.wasm", "/demo.json"):
            response = await self.client.get(url)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            await response.read()
        for url in ("/.env", "/README.md", "/sql/../../contracts/openapi.json", "/src/pomnik/bot/web.py"):
            self.assertEqual((await self.client.get(url)).status, 404)
        self.q.stopping = True
        await self.post(status=503, code="unavailable")


def progress_period():
    return EXAMPLES["import"]["job"]["period"]
