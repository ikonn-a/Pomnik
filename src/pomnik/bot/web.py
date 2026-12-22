"""Same-origin Mini App, strict v1 requests and Telegram session verification."""
import asyncio
import hashlib
import hmac
import json
import re
import time
from urllib.parse import parse_qsl
from weakref import WeakValueDictionary

from aiohttp import web

from .contract import MAX_BODY, ROOT, Refusal, decode, encode, telegram_id, unique, validate

APP = ROOT / "miniapp"
ASSETS = (
    "index.html", "src/app.css", "src/app.js", "src/transport.js", "src/storage.worker.js",
    "src/history.js", "src/consents.js", "src/search/index.js", "src/search/lexical.js",
    "sql/001.sql", "wasm/cipher.js", "wasm/cipher.wasm",
)
TYPES = {".html": "text/html", ".css": "text/css", ".js": "text/javascript",
         ".sql": "text/plain", ".json": "application/json", ".wasm": "application/wasm"}
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; "
                               "worker-src 'self'; connect-src 'self'; style-src 'self'; "
                               "img-src 'self' data:; base-uri 'none'; form-action 'none'; "
                               "frame-ancestors https://web.telegram.org",
}
JSON_TYPE = re.compile(r'application/json(?:\s*;\s*charset\s*=\s*(?:"utf-8"|utf-8))?', re.I)


def verify_init_data(raw, token, owner, now):
    try:
        if not raw or len(raw.encode()) > 8192 or re.search(r"%(?![a-fA-F0-9]{2})", raw):
            raise ValueError
        fields = unique(parse_qsl(raw, keep_blank_values=True, strict_parsing=True,
                                  errors="strict", max_num_fields=100))
        supplied = fields.pop("hash")
        if not re.fullmatch(r"[a-f0-9]{64}", supplied):
            raise ValueError
        check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        secret = hmac.digest(b"WebAppData", token.encode(), hashlib.sha256)
        expected = hmac.digest(secret, check_string.encode(), hashlib.sha256).hex()
        if not hmac.compare_digest(supplied, expected):
            raise ValueError
        if not fields["auth_date"].isascii() or not fields["auth_date"].isdecimal():
            raise ValueError
        if not -30 <= int(now) - int(fields["auth_date"]) <= 300:
            raise ValueError
        user = json.loads(fields["user"], object_pairs_hook=unique)
        if not isinstance(user, dict) or not telegram_id(user.get("id")):
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise Refusal(401, "unauthorized") from None
    if user["id"] != owner:
        raise Refusal(403, "forbidden")


def response(status=204, data=None):
    if data is None:
        return web.Response(status=status, headers=HEADERS)
    body = encode(data)
    if len(body) > MAX_BODY:
        raise Refusal(413, "too_large")
    headers = dict(HEADERS)
    if status in (429, 503):
        headers["Retry-After"] = "2"
    return web.Response(status=status, body=body, content_type="application/json", headers=headers)


def create_app(queue, token, origin, delivery, *, clock=time.time):
    files = {"/" + name: APP / name for name in ASSETS}
    files["/"] = files["/index.html"]
    files["/demo.json"] = ROOT / "tests/fixtures/dialogs.json"
    reporting = WeakValueDictionary()

    async def static(request):
        path = files.get(request.path)
        if not path or not path.is_file() or path.is_symlink():
            return web.Response(status=404, headers=HEADERS)
        body = await asyncio.to_thread(path.read_bytes)
        return web.Response(body=body, content_type=TYPES[path.suffix], headers=HEADERS)

    def authenticate(request):
        headers = request.headers
        auth = headers.getall("X-Telegram-Init-Data", [])
        verify_init_data(auth[0] if len(auth) == 1 else "", token, queue.owner, clock())
        if headers.get("Origin", origin) != origin:
            raise Refusal(403, "forbidden")

    async def request_json(request, name):
        authenticate(request)
        headers = request.headers
        if (len(headers.getall("Content-Type", [])) != 1
                or not JSON_TYPE.fullmatch(headers.get("Content-Type", "").strip())
                or any(value.lower() != "identity" for value in headers.getall("Content-Encoding", []))):
            raise Refusal(415, "bad_media_type")
        if (request.content_length or 0) > MAX_BODY:
            raise Refusal(413, "too_large")
        async with asyncio.timeout(10):
            payload = decode(await request.read())
        validate(name, payload)
        return payload

    async def claim(request):
        data = await request_json(request, "Claim")
        authenticate(request)
        job = queue.claim(data["db_id"])
        return response(200, job) if job else response()

    async def report(request):
        data = await request_json(request, "Report")
        db_id, result = data["db_id"], data["result"]
        key = (result["job_id"], result["attempt"])
        async with reporting.setdefault(key, asyncio.Lock()):
            authenticate(request)
            row = queue.check(db_id, result)
            if row:
                if result["status"] != "progress":
                    await delivery.finish(row, result)
                queue.accept(db_id, result)
        return response()

    @web.middleware
    async def errors(request, handler):
        try:
            return await handler(request)
        except Refusal as error:
            status, code = error.status, error.code
        except web.HTTPRequestEntityTooLarge:
            status, code = 413, "too_large"
        except web.HTTPException as error:
            return web.Response(status=error.status, headers=HEADERS)
        except Exception:
            status, code = 503, "unavailable"
        return response(status, {"v": 1, "error": code})

    app = web.Application(client_max_size=MAX_BODY + 1, middlewares=[errors],
                          handler_args={"auto_decompress": False, "max_field_size": 16384})
    app.router.add_post("/v1/jobs/claim", claim)
    app.router.add_post("/v1/jobs/report", report)
    for route in files:
        app.router.add_get(route, static)
    return app
