"""Optional offline end-to-end timing. The Bot API is deliberately simulated."""
import asyncio
import json
import math
import platform
import time
import unittest

from aiohttp import web

from pomnik.bot.contract import ROOT
from pomnik.bot.delivery import Delivery
from pomnik.bot.handlers import Handlers
from support import Telegram, enqueue, update
from test_browser import Browser


def p95(values):
    return round(sorted(values)[math.ceil(len(values) * 0.95) - 1], 3) if values else None


class Timer(Delivery):
    def __init__(self, queue, origin):
        super().__init__(Telegram(), queue, origin)
        self.sent = []
        self.end = {}

    async def finish(self, row, result):
        await super().finish(row, result)
        self.end[row["id"]] = time.perf_counter()
        self.sent.append(result)


class Benchmark(Browser):
    def make_delivery(self):
        return Timer(self.queue, self.origin)

    @web.middleware
    async def source(self, request, handler):
        if request.path != "/demo.json":
            return await handler(request)
        fixture = json.loads((ROOT / "tests/fixtures/dialogs.json").read_bytes())
        dialog = fixture["dialogs"][0]
        dialog["messages"].extend({
            "id": 1000+i, "at": "2025-02-20T14:50:00Z", "type": "text",
            "from": 2001 if i % 2 else 1001, "text": f"План на выходные. Встреча у парка, вариант {i}."
        } for i in range(9992))
        return web.json_response(fixture)

    async def test_timing(self):
        imported = enqueue(self.queue)
        phrase = await self.create_ui()
        receipt = await self.wait_final(imported, timeout=200)
        self.assertEqual(receipt["saved"], 10000)
        handler = Handlers(self.queue, self.origin)
        times, opened, waiting = [], [], []
        queries = ["Откуда Лена?", "Был ли вопрос о дате переезда?", "Где Лена училась?",
                   "Лена жила в Японии?", "Встреча у парка"]
        unfinished = 0
        for i in range(25):
            closed = i == 24
            if closed:
                await self.page.locator("#lock").click()
                await self.page.locator("#key").wait_for()
            started = time.perf_counter()
            effects = handler.process(update(100+i, queries[i % len(queries)]))
            job_id, = effects.jobs
            await self.delivery.announce(effects)
            if closed:
                await asyncio.sleep(3)
                waiting.append(time.perf_counter() - started)
                await self.page.locator("#key").fill(phrase)
                await self.page.locator("#submit").click()
            try:
                reply = await self.wait_final(job_id, timeout=10)
            except TimeoutError:
                unfinished += 1
                continue
            self.assertTrue(reply["hits"])
            elapsed = self.delivery.end[job_id] - started
            times.append(elapsed)
            if not closed:
                opened.append(elapsed)
        print(json.dumps({
            "platform": platform.machine(), "browser": self.browser.browser.version,
            "network": "Docker loopback, fake Telegram", "mode": "lexical, warm",
            "messages": 10000, "requests": 25, "open_requests": 24, "unfinished": unfinished,
            "p95_s": p95(times), "open_p95_s": p95(opened), "opening_wait_s": [round(x, 3) for x in waiting],
        }, ensure_ascii=False))
        self.assertEqual(unfinished, 0)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([Benchmark("test_timing")])


if __name__ == "__main__":
    unittest.main()
