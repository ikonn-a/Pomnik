"""Run aiogram long polling, HTTPS and the encrypted queue in one process."""
import argparse
import asyncio
import fcntl
import json
import logging
import os
import signal
import ssl
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiohttp import web

from .contract import ROOT, Refusal, parse_id, validate
from .delivery import BACKOFF, Delivery, TelegramSession
from .handlers import Handlers
from .jobs import Queue
from .storage import open_queue, rotate, secret
from .web import create_app


def log(event, code=None, **counts):
    timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    level = "WARN" if code else "INFO"
    fields = [timestamp, level, f"event={event}"]
    if code:
        fields.append(f"code={code}")
    fields.extend(f"{key}={int(value)}" for key, value in counts.items())
    print(*fields, file=sys.stderr if code else sys.stdout, flush=True)


def server_tls(origin, cert, key):
    """Check the same certificate chain and name that a client will see."""
    address = urlsplit(origin)
    if (address.scheme != "https" or not address.hostname or address.username is not None
            or origin != "https://" + address.netloc or address.port == 0):
        raise ValueError("origin")
    secret(key)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key, password=lambda: b"")
    cin, cout, sin, sout = (ssl.MemoryBIO() for _ in range(4))
    client = ssl.create_default_context().wrap_bio(cin, cout, server_hostname=address.hostname)
    server = context.wrap_bio(sin, sout, server_side=True)
    for _ in range(12):
        try:
            client.do_handshake()
            expiry = ssl.cert_time_to_seconds(client.getpeercert()["notAfter"])
            return context, expiry
        except ssl.SSLWantReadError:
            sin.write(cout.read())
        try:
            server.do_handshake()
        except ssl.SSLWantReadError:
            pass
        cin.write(sout.read())
    raise ValueError("invalid_certificate")


async def poll(bot, handlers, delivery, stop):
    queue = handlers.queue
    await delivery.restore()
    failures = 0
    while not stop.is_set():
        try:
            updates = await bot.get_updates(
                offset=queue.offset, timeout=25, allowed_updates=["message", "callback_query"],
                request_timeout=35)
            failures = 0
        except (TelegramRetryAfter, TelegramNetworkError, TelegramServerError, TimeoutError, OSError) as exc:
            if failures >= len(BACKOFF):
                raise
            delay = max(BACKOFF[failures], getattr(exc, "retry_after", 0))
            failures += 1
            log("poll", "retry", retries=failures)
            await asyncio.sleep(delay)
            continue
        for update in updates:
            if stop.is_set():
                break
            effects = handlers.process(update)
            try:
                await delivery.announce(effects)
            except (Refusal, TelegramAPIError, OSError, TimeoutError):
                log("poll", "send_failed")
                await delivery.restore()


async def maintain(queue, expiry, stop):
    next_cert = 0
    while not stop.is_set():
        now = queue.now()
        if now >= next_cert:
            if expiry - now < 14 * 86400:
                log("tls", "cert_expiring")
            next_cert = now + 86400
        before = queue.pending()
        queue.cleanup()
        pending = queue.pending()
        if before or pending:
            active = sum(row["state"] == "active" for row in pending)
            expired = sum(row["expires"] <= now for row in before)
            retries = sum(max(0, row["attempt"] - 1) for row in pending)
            if any(row["state"] == "active" and row["lease"] <= now for row in before):
                log("queue", "lease_timeout", retries=retries)
            log("queue", waiting=len(pending)-active, active=active,
                oldest_s=max((now-row["created"] for row in pending), default=0),
                retries=retries, expired=expired)
        await asyncio.sleep(60)


async def serve(db, *, demo=None):
    verified = demo is None and os.getenv("POMNIK_ANDROID_VERIFIED") == "1"
    sample = json.loads((ROOT / "tests/fixtures/forwards.json").read_bytes()) if demo else None
    queue = Queue(db, allow_forwards=verified or bool(sample))
    origin = os.environ["POMNIK_ORIGIN"]
    if demo is None:
        token = secret(Path(os.environ["POMNIK_BOT_TOKEN_FILE"])).decode().strip()
        tls, expiry = server_tls(origin, Path(os.environ["POMNIK_TLS_CERT_FILE"]),
                                 Path(os.environ["POMNIK_TLS_KEY_FILE"]))
        host, port = "0.0.0.0", int(os.getenv("POMNIK_PORT", "8443"))
    else:
        # Only the disposable demo entry point shares loopback with an HTTPS tunnel.
        host, port = "127.0.0.1", 8080
        token, tls, expiry = demo, None, float("inf")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda *_: log("process", "async_failure"))
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    bot = Bot(token=token, session=TelegramSession(timeout=10))
    delivery = Delivery(bot, queue, origin)
    handlers = Handlers(queue, origin, android_verified=verified, sample=sample)
    app = create_app(queue, token, origin, delivery)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
    tasks = []
    try:
        await runner.setup()
        site = web.TCPSite(runner, host=host, port=port, ssl_context=tls)
        await site.start()
        log("started", schema=1)
        tasks = [asyncio.create_task(task) for task in (
            poll(bot, handlers, delivery, stop), maintain(queue, expiry, stop), stop.wait())]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        stop.set()
        queue.stopping = True
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        end = loop.time() + 20
        while loop.time() < end and any(j["state"] == "active" and j["lease"] > queue.now()
                                        for j in queue.pending()):
            await asyncio.sleep(0.1)
        await runner.cleanup()
        await bot.session.close()


def main():
    parser = argparse.ArgumentParser(prog="python -m pomnik.bot")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init-queue", action="store_true", help="создать новую пустую очередь")
    mode.add_argument("--check-queue", action="store_true", help="проверить ключ и целостность без Telegram")
    mode.add_argument("--rotate", nargs=2, type=Path, metavar=("NEW_KEY_FILE", "NEW_QUEUE_FILE"))
    parser.add_argument("--recover-db", help="явно привязать уцелевшую базу при --init-queue")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    stage = "queue_open_failed"
    lock = None
    try:
        path = Path(os.environ["POMNIK_QUEUE_FILE"])
        key = Path(os.environ["POMNIK_QUEUE_KEY_FILE"])
        owner = parse_id(os.environ["POMNIK_OWNER_ID"])
        if path.resolve().is_relative_to(ROOT):
            raise ValueError("queue_location")
        if args.recover_db is not None:
            validate("DatabaseId", args.recover_db)
            if not args.init_queue:
                raise ValueError("explicit_recovery_required")
        lock = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.rotate:
            new_key, destination = args.rotate
            rotate(path, key, owner, destination, new_key)
            log("queue_rotated")
            return 0
        db = open_queue(path, key, owner, create=args.init_queue, restore_id=args.recover_db)
        try:
            if args.init_queue or args.check_queue:
                log("queue_created" if args.init_queue else "queue_checked", schema=1)
            else:
                stage = "process_failed"
                asyncio.run(serve(db))
        finally:
            db.close()
        return 0
    except Exception:
        log("process", stage)
        return 1
    finally:
        if lock is not None:
            os.close(lock)


if __name__ == "__main__":
    sys.exit(main())
