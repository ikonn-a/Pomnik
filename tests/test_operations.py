import asyncio
import contextlib
import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiogram import Bot
from aiogram.client.telegram import TelegramAPIServer
from aiogram.types import BotFullInfo
from aiohttp import web
from aiohttp.test_utils import TestServer

from pomnik.bot.__main__ import poll, server_tls
from pomnik.bot.delivery import Delivery, TelegramSession
from pomnik.bot.handlers import Handlers
from pomnik.bot.jobs import Queue
from pomnik.bot.storage import open_queue, rotate
from scripts.demo import pair, prepare
from support import DB, ORIGIN, bind, enqueue, memory, result, update


class PersistentQueue(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.key = root / "queue-key"
        self.key.write_text("q1:1:" + "7"*64 + "\n")
        self.key.chmod(0o600)
        (root / "queue").mkdir(mode=0o700)
        self.file = root / "queue" / "state.sqlite"
        self.other = root / "new-key"
        self.other.write_text("q1:2:" + "9"*64)
        self.other.chmod(0o600)

    def test_setup_permissions_and_no_overwrite(self):
        dest = self.file.parent / "keys"
        prepare(dest, 1001, "not-a-token")
        for path in dest.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        key = (dest / "queue.key").read_text()
        self.assertRegex(key, r"^q1:1:[0-9a-f]{64}\n$")
        with self.assertRaises(FileExistsError):
            prepare(dest, 2002, "other")
        self.assertEqual((dest / "queue.key").read_text(), key)
        self.assertEqual((dest / "owner.id").read_text(), "1001\n")

    def test_persistent_restart_and_verified_rotation(self):
        self.assertRaises(FileNotFoundError, open_queue, self.file, self.key, 1001)
        self.assertFalse(self.file.exists())
        db = open_queue(self.file, self.key, 1001, create=True)
        q = Queue(db)
        bind(q)
        marker = "question-MUST-REMAIN-PRIVATE"
        identifier = enqueue(q, "search", scope="all", query=marker)
        job = q.claim(DB)
        offset = q.offset
        db.close()
        original = self.file.read_bytes()
        self.assertNotIn(marker.encode(), original)
        self.assertNotIn(b"SQLite format", original)
        with contextlib.closing(sqlite3.connect(self.file)) as plain:
            with self.assertRaises(sqlite3.DatabaseError):
                plain.execute("SELECT * FROM sqlite_schema").fetchall()
        for key, owner in ((self.other, 1001), (self.key, 1002)):
            with self.assertRaises(Exception):
                open_queue(self.file, key, owner)
            self.assertEqual(self.file.read_bytes(), original)
        self.assertRaises(FileExistsError, open_queue, self.file, self.key, 1001, create=True)
        db = open_queue(self.file, self.key, 1001)
        q = Queue(db)
        again = q.claim(DB)
        self.assertEqual((q.offset, again["job_id"], again["query"], again["attempt"]),
                         (offset, identifier, marker, job["attempt"]+1))
        q.accept(DB, result(again))
        self.assertIsNone(q.get(identifier)["body"])
        db.close()
        copy = self.file.with_name("new.sqlite")
        before = self.file.read_bytes()
        rotate(self.file, self.key, 1001, copy, self.other)
        self.assertEqual(self.file.read_bytes(), before)
        with contextlib.closing(open_queue(copy, self.other, 1001)) as db:
            rotated = Queue(db)
            self.assertEqual(rotated.offset, offset)
            self.assertEqual(rotated.config()["db_id"], DB)
            self.assertFalse(rotated.pending())

    def test_restore_requires_dialogs_first(self):
        db = open_queue(self.file, self.key, 1001, create=True, restore_id=DB)
        self.addCleanup(db.close)
        q = Queue(db)
        with self.assertRaisesRegex(ValueError, "restoring"):
            enqueue(q)
        enqueue(q, "dialogs")
        job = q.claim(DB)
        q.accept(DB, result(job))
        self.assertEqual(q.dialog("d_7f")["peer"], 2001)
        enqueue(q, "search", scope="d_7f", query="Тест")

    def test_cli_no_create_on_failure_and_no_secrets_in_logs(self):
        env = {**os.environ, "POMNIK_OWNER_ID": "1001", "POMNIK_QUEUE_FILE": str(self.file),
               "POMNIK_QUEUE_KEY_FILE": str(self.key)}

        def cli(flag, ok):
            process = subprocess.run([sys.executable, "-m", "pomnik.bot", flag], env=env,
                                     capture_output=True, timeout=15, text=True)
            self.assertEqual(process.returncode, 0 if ok else 1)
            logs = process.stderr + process.stdout
            for private in (str(self.file), "1001", "7"*64, "9"*64, "Traceback"):
                self.assertNotIn(private, logs)
            self.assertIn("event=", logs)

        cli("--check-queue", False)
        self.assertFalse(self.file.exists())
        cli("--init-queue", True)
        cli("--check-queue", True)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        env["POMNIK_QUEUE_KEY_FILE"] = str(self.other)
        cli("--check-queue", False)
        self.key.chmod(0o644)
        with self.assertRaises(PermissionError):
            open_queue(self.file, self.key, 1001)

    def test_certificate_and_host_check(self):
        cert, key = self.file.parent / "cert.pem", self.file.parent / "tls.pem"
        subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048",
                        "-subj", "/CN=pomnik.invalid", "-addext", "subjectAltName=DNS:pomnik.invalid",
                        "-days", "1", "-keyout", str(key), "-out", str(cert)],
                       capture_output=True, check=True, timeout=10)
        with patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}):
            self.assertGreater(server_tls(ORIGIN, cert, key)[1], 0)
            for bad in ("http://pomnik.invalid", "https://pomnik.invalid/path", "https://another.invalid"):
                with self.assertRaises((ValueError, OSError)):
                    server_tls(bad, cert, key)


class LocalTelegram(unittest.IsolatedAsyncioTestCase):
    async def test_real_aiogram_wire_format_and_demo_pairing(self):
        # Entirely inside the network-disabled test container, including the Bot API.
        received = []
        stop = asyncio.Event()
        q = memory(self)
        bind(q)
        pair_index = 8

        async def handler(request):
            method = request.match_info["method"]
            body = await request.post()
            received.append((method, dict(body)))
            if method == "getMe":
                payload = {"id": 700, "is_bot": True, "first_name": "Test", "username": "test_bot"}
                payload.update({key: False for key, field in BotFullInfo.model_fields.items()
                                if field.annotation is bool and key != "is_bot"})
            elif method == "getUpdates" and len(received) == 2:
                payload = [update(5, "/start other"), update(6, "/start abc", kind="group"),
                           update(pair_index, "/start abc")]
            elif method == "getUpdates":
                if int(body.get("offset", "0")) == 11:
                    stop.set()
                    payload = []
                else:
                    payload = [update(10, "Вопрос о городе")]
            elif method in ("sendMessage", "editMessageText"):
                payload = update(50, body["text"])["message"]
            else:
                raise AssertionError("Unexpected method")
            return web.json_response({"ok": True, "result": payload})

        app = web.Application()
        app.router.add_post("/bot700:offline/{method}", handler)
        async with TestServer(app) as server:
            api = TelegramAPIServer.from_base(str(server.make_url("/")).rstrip("/"))
            async with Bot("700:offline", session=TelegramSession(api=api, timeout=10)) as bot:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(await pair(bot, "abc"), (1001, pair_index))
                delivery = Delivery(bot, q, ORIGIN)
                await asyncio.wait_for(poll(bot, Handlers(q, ORIGIN), delivery, stop), 4)
                self.assertEqual(q.offset, 11)
                job = q.claim(DB)
                self.assertEqual(job["query"], "Вопрос о городе")
                await delivery.finish(q.get(job["job_id"]), result(job))
                self.assertEqual(received[-1][0], "editMessageText")
                self.assertEqual(received[-1][1]["message_id"], "50")
                self.assertEqual(received[-1][1]["chat_id"], "1001")
                self.assertNotIn("Вопрос о городе", received[3][1]["text"])
                self.assertIn("Кунгура", received[-1][1]["text"])
