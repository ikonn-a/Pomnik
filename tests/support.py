import copy
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import sqlcipher3

from pomnik.bot.contract import ROOT
from pomnik.bot.jobs import Queue
from pomnik.bot.storage import SCHEMA

EXAMPLES = json.loads((ROOT / "contracts/examples.json").read_bytes())
FORWARDS = json.loads((ROOT / "tests/fixtures/forwards.json").read_bytes())
PERIOD = EXAMPLES["import"]["job"]["period"]
DB = "b_" + "a" * 32
OTHER = "b_" + "b" * 32
ORIGIN = "https://pomnik.invalid"
TOKEN = "synthetic"


def sign(owner=1001, now=None, token=TOKEN):
    fields = {
        "query_id": "test+123",
        "user": json.dumps({"id": owner, "first_name": "А + Б"}, ensure_ascii=False),
        "auth_date": str(int(time.time()) if now is None else now),
    }
    raw = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(key, raw.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def update(index, text="", *, owner=1001, chat=None, kind="private", data=None, message=None):
    sender = {"id": owner, "first_name": "Владелец", "is_bot": False}
    content = {"message_id": index, "date": 1757505501, "from": sender,
               "chat": {"id": chat or owner, "type": kind}}
    if text:
        content["text"] = text
    content.update(message or {})
    if data:
        return {"update_id": index, "callback_query": {
            "id": str(index), "from": sender, "message": content, "chat_instance": "test", "data": data}}
    return {"update_id": index, "message": content}


class Clock:
    def __init__(self):
        self.now = 1757505600

    def __call__(self):
        return self.now


def memory(test):
    db = sqlcipher3.connect(":memory:", isolation_level=None)
    test.addCleanup(db.close)
    db.row_factory = sqlcipher3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript(SCHEMA.read_text())
    db.execute("INSERT INTO configuration(singleton,owner,key_version) VALUES(1,1001,1)")
    db.commit()
    return Queue(db, Clock())


def ready(q, job_id, mid=111):
    q.start_message(job_id)
    q.message_sent(job_id, mid)
    return job_id


def enqueue(q, command="import", **args):
    if command == "import":
        args = {"user_id": 2001, "period": PERIOD, **args}
    with q.update(q.offset or 1) as fresh:
        assert fresh
        job_id = q.enqueue(q.offset or 1, 0, q.owner, command, **args)
    return ready(q, job_id)


def result(job, **fields):
    reply = {**copy.deepcopy(EXAMPLES[job["command"]]["result"]), "job_id": job["job_id"], "attempt": job["attempt"]}
    if "import_id" in reply:
        reply["import_id"] = job.get("import_id", job["job_id"])
    return {**reply, **fields}


def bind(q, peer=2001, ref="d_7f"):
    enqueue(q, user_id=peer)
    job = q.claim(DB)
    q.accept(DB, result(job, dialog=ref))


class Telegram:
    def __init__(self):
        self.sent = []
        self.edits = []
        self.callbacks = []

    async def send_message(self, chat, text, **kwargs):
        self.sent.append((chat, text, kwargs))
        return SimpleNamespace(message_id=100+len(self.sent))

    async def edit_message_text(self, **kwargs):
        self.edits.append(kwargs)
        return True

    async def answer_callback_query(self, callback_id):
        self.callbacks.append(callback_id)
