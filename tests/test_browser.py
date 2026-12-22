"""Offline browser tests. The only network is the container's own loopback."""
import asyncio
import shutil
import socket
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

from aiohttp import web
from playwright.async_api import async_playwright

from pomnik.bot.jobs import Queue
from pomnik.bot.storage import open_queue
from pomnik.bot.web import create_app
from support import EXAMPLES, enqueue, sign

DB_ID = "b_" + "a" * 32
PHRASE = "p1-" + "-".join(["01234567"] * 8)
PERIOD = {"date_from": "2025-02-01", "date_to": "2025-02-28", "time_zone": "UTC"}
JOB = {"v": 1, "attempt": 1, "job_id": "j_test", "command": "import", "user_id": 2001, "period": PERIOD}


class LocalDelivery:
    def __init__(self):
        self.sent = []

    async def finish(self, row, result):
        self.sent.append(result)


class Browser(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.profile = root / "profile"
        key = root / "key"
        key.write_text("q1:1:" + "7"*64)
        key.chmod(0o600)
        (root / "q").mkdir(mode=0o700)
        db = open_queue(root / "q/queue", key, 1001, create=True)
        self.addCleanup(db.close)
        self.queue = Queue(db)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.origin = "http://127.0.0.1:" + str(sock.getsockname()[1])
        self.delivery = self.make_delivery()
        app = create_app(self.queue, "synthetic", self.origin, self.delivery)
        if hasattr(self, "source"):
            app.middlewares.append(self.source)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.SockSite(runner, sock).start()
        self.pw = await async_playwright().start()
        self.addAsyncCleanup(self.pw.stop)
        await self.launch()

    def make_delivery(self):
        return LocalDelivery()

    async def launch(self):
        self.browser = await self.pw.chromium.launch_persistent_context(
            self.profile, executable_path=shutil.which("chromium"), headless=True,
            args=["--disable-dev-shm-usage", "--disable-background-networking"],
            viewport={"width": 390, "height": 844}, locale="ru-RU")
        self.addAsyncCleanup(self.browser.close)
        self.page = self.browser.pages[0]
        self.page.set_default_timeout(12000)
        await self.page.goto(self.origin + "/")

    async def worker(self):
        await self.page.evaluate("""() => {
          window.storageWorker = new Worker('/src/storage.worker.js', {type: 'module'});
          window.callStore = request => new Promise((resolve, reject) => {
            storageWorker.onmessage = event => resolve(event.data);
            storageWorker.onerror = () => reject(new Error('worker initialization'));
            if (request.data?.key) request.data.key = new TextEncoder().encode(request.data.key);
            storageWorker.postMessage({id: 1, ...request});
          });
        }""")

    async def call(self, action, **kwargs):
        return await asyncio.wait_for(self.page.evaluate(
            "req => callStore(req)", {"action": action, **kwargs}), 20)

    async def test_real_opfs_cipher_restart(self):
        await self.worker()
        self.assertFalse((await self.call("probe"))["result"]["exists"])
        data = {"key": PHRASE, "create": True, "dbId": DB_ID, "user": 1001}
        self.assertEqual(await self.call("open", data=data), {"id": 1, "result": {"dbId": DB_ID}})
        for _ in range(7):
            result = (await self.call("page", job=JOB))["result"]
        self.assertTrue(result["done"])
        self.assertEqual(result["result"]["saved"], 8)
        await self.call("close")
        files = await self.page.evaluate("""async () => {
          const root = await navigator.storage.getDirectory();
          const files = [];
          for await (const [name, handle] of root.entries()) {
            const file = await handle.getFile();
            const text = await file.text();
            files.push([name, file.size, ['SQLite format', 'Кунгура', 'Пермского', 'Лена'].some(x=>text.includes(x))]);
          }
          return files;
        }""")
        self.assertEqual(len(files), 1)
        self.assertGreater(files[0][1], 4096)
        self.assertFalse(files[0][2])
        await self.browser.close()
        await self.launch()
        await self.worker()
        self.assertEqual((await self.call("open", data=data))["error"], "db_unavailable")
        data["create"] = False
        for change in ({"key": PHRASE.replace("0", "1")}, {"user": 999}):
            self.assertIn("error", await self.call("open", data={**data, **change}))
        self.assertEqual((await self.call("open", data=data))["result"]["dbId"], DB_ID)
        search = (await self.call("search", job={"scope": "all", "query": "Откуда Лена?"}))["result"]
        self.assertEqual(search["hits"][0]["answers"][1]["text"], "Из Кунгура.")
        replay = await self.call("page", job={**JOB, "attempt": 2})
        self.assertEqual(replay["result"]["result"], result["result"])
        await self.call("close")

    async def open_ui(self):
        await self.page.goto(self.origin + "/#tgWebAppData=" + quote(sign(), safe=""))

    async def create_ui(self):
        await self.page.goto("about:blank")
        await self.open_ui()
        await self.page.locator("#new").click()
        phrase = await self.page.locator("#phrase").text_content()
        self.assertRegex(phrase, r"^p1-(?:[0-9a-f]{8}-){7}[0-9a-f]{8}$")
        await self.page.locator("#key").fill(phrase)
        await self.page.locator("#submit").click()
        return phrase

    async def wait_final(self, job_id, timeout=15):
        async with asyncio.timeout(timeout):
            while self.queue.get(job_id)["state"] != "done":
                await asyncio.sleep(.05)
        self.assertIsNone(self.queue.get(job_id)["body"])
        return self.delivery.sent[-1]

    async def test_ui_forward_preview_and_search(self):
        requests = []
        self.page.on("request", lambda request: requests.append(request))
        job = EXAMPLES["save_forwards"]["job"]
        identifier = enqueue(self.queue, "save_forwards", **{
            k: job[k] for k in ("user_id", "title", "bot_chat_id", "messages")})
        phrase = await self.create_ui()
        await self.page.locator("#review").wait_for()
        self.assertEqual(await self.page.locator("#messages article").count(), 5)
        self.assertEqual(await self.page.locator(".duplicate").count(), 1)
        self.assertIn("Скрытый автор", await self.page.locator("#messages").inner_text())
        await self.page.locator("#messages input").nth(3).uncheck()
        await self.page.locator("#messages select").nth(0).select_option("801")
        await self.page.locator("#messages select").nth(1).select_option("801")
        await self.page.locator("#save").click()
        receipt = await self.wait_final(identifier)
        self.assertEqual((receipt["saved"], receipt["skipped"]), (4, 1))
        await self.page.locator("#dashboard").wait_for()
        self.assertIn("Выборочные сообщения", await self.page.locator("#dialogs").inner_text())
        await self.page.locator("#lock").click()
        await self.page.locator("#key").wait_for()
        self.assertNotIn("Кунгура", await self.page.locator("body").inner_text())
        self.assertEqual(await self.page.locator("#phrase").text_content(), "")
        search = enqueue(self.queue, "search", scope="all", query="Мы уже обсуждали, откуда Лена?")
        await self.page.locator("#key").fill(phrase)
        await self.page.locator("#submit").click()
        hits = (await self.wait_final(search))["hits"]
        self.assertEqual([x["text"] for x in hits[0]["answers"]], ["Я из Пермского края.", "Из Кунгура."])
        self.assertEqual(hits[0]["question"]["source"], "forwards")
        self.assertTrue(all(phrase not in str((r.url, r.headers, r.post_data)) for r in requests))
        self.assertTrue(all(r.url.startswith(self.origin) for r in requests))
        self.assertEqual(await self.page.evaluate("() => [localStorage.length, sessionStorage.length]"), [0, 0])
        self.assertTrue(await self.page.evaluate("() => document.documentElement.scrollWidth <= innerWidth"))

    async def test_ui_history_dialogs_delete(self):
        job_id = enqueue(self.queue)
        await self.create_ui()
        receipt = await self.wait_final(job_id)
        self.assertEqual((receipt["saved"], receipt["skipped"]), (8, 6))
        status = await self.wait_final(enqueue(self.queue, "dialogs"))
        self.assertEqual(status["dialogs"][0]["periods"], [PERIOD])
        remove = enqueue(self.queue, "delete", dialog=receipt["dialog"])
        self.assertEqual((await self.wait_final(remove))["deleted"], receipt["dialog"])
        self.assertEqual((await self.wait_final(enqueue(self.queue, "dialogs")))["dialogs"], [])
