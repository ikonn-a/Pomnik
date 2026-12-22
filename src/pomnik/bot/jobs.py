"""Durable single-owner state machine. No transaction spans a network await."""
import hashlib
import json
import secrets
import time
from contextlib import contextmanager

from .contract import MAX_BODY, Refusal, encode, validate
from .storage import transaction

TTL = 86400
LEASE = 60
MAX_IMPORTS = 100
IMPORTS = ("import", "save_forwards")
RESUMABLE = {"db_unavailable", "db_corrupt", "storage_full", "source_unavailable"}
FINISHED = ("cancelled", "done")
SUCCESS = {
    "import": "period", "resume": "period", "save_forwards": "selective",
    "dialogs": "dialogs", "delete": "deleted", "search": "hits",
}


def tag(ref):
    return hashlib.sha256(ref.encode()).hexdigest()[:24]


def wrong():
    raise Refusal(409, "wrong_result")


class Queue:
    def __init__(self, db, clock=time.time, *, allow_forwards=True):
        self.db = db
        self.clock = clock
        self.owner = self.config()["owner"]
        self.stopping = False
        self.allow_forwards = allow_forwards
        with transaction(db):
            self._expire(restart=True)
            # Sending without an acknowledged message ID has an unknown outcome.
            db.execute("UPDATE jobs SET state='paused', lease=NULL WHERE sending=1")

    def now(self):
        return int(self.clock())

    def config(self):
        return self.db.execute("SELECT * FROM configuration").fetchone()

    @property
    def offset(self):
        return self.config()["next_update"]

    def get(self, job_id):
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    def pending(self):
        return self.db.execute("SELECT * FROM jobs WHERE state NOT IN ('done','cancelled') "
                               "ORDER BY rowid").fetchall()

    def _expire(self, restart=False):
        now = self.now()
        self.db.execute("DELETE FROM jobs WHERE expires<=?", (now,))
        self.db.execute("DELETE FROM interrupted WHERE expires<=?", (now,))
        self.db.execute("UPDATE configuration SET flow=NULL,flow_until=NULL WHERE flow_until<=?", (now,))
        self.db.execute(
            "UPDATE jobs SET state=CASE WHEN tries>=5 OR sending THEN 'paused' ELSE 'ready' END,"
            " lease=NULL WHERE state='active' AND (lease<=? OR ?)", (now, int(restart)))
        self._release_unused()

    def cleanup(self):
        with transaction(self.db):
            self._expire()

    def _release_unused(self):
        self.db.execute(
            "UPDATE configuration SET reservation=NULL WHERE db_id IS NULL "
            "AND NOT EXISTS(SELECT 1 FROM dialogs) AND NOT EXISTS("
            "SELECT 1 FROM jobs WHERE command IN ('import','save_forwards') "
            "AND state NOT IN ('done','cancelled') AND attempt>0)")

    @contextmanager
    def update(self, update_id):
        with transaction(self.db):
            self._expire()
            if self.offset is not None and update_id < self.offset:
                yield False
                return
            yield True
            self.db.execute("UPDATE configuration SET next_update=?", (update_id + 1,))

    def flow(self):
        row = self.config()
        if row["flow"] and row["flow_until"] > self.now():
            return json.loads(row["flow"])
        return {}

    def set_flow(self, flow=None, until=None):
        self.db.execute("UPDATE configuration SET flow=?,flow_until=?",
                        (encode(flow) if flow else None, (until or self.now()+TTL) if flow else None))

    def dialog(self, ref=None, *, peer=None):
        if peer is not None:
            return self.db.execute("SELECT * FROM dialogs WHERE peer=?", (peer,)).fetchone()
        return self.db.execute("SELECT * FROM dialogs WHERE ref=?", (ref,)).fetchone()

    def by_tag(self, code):
        return next((d for d in self.db.execute("SELECT * FROM dialogs") if tag(d["ref"]) == code), None)

    def interrupted(self, code):
        return next((r for r in self.db.execute("SELECT * FROM interrupted") if tag(r["import_id"]) == code), None)

    def choose(self, ref):
        self._scope(ref)
        self.db.execute("UPDATE configuration SET scope=?", (ref,))

    def _scope(self, ref):
        if ref == "all":
            if self.db.execute("SELECT 1 FROM dialogs WHERE blocked").fetchone():
                raise ValueError("deleting")
            return
        row = self.dialog(ref)
        if not row or row["blocked"]:
            raise ValueError("scope_gone")

    def check_peer(self, peer):
        row = self.dialog(peer=peer)
        if peer == self.owner:
            raise ValueError("self")
        if row and row["blocked"]:
            raise ValueError("deleting")
        if self.config()["restoring"]:
            raise ValueError("restoring")
        return row

    def import_count(self):
        return self.db.execute("SELECT count(*) FROM jobs WHERE command IN "
                               "('import','save_forwards','resume') "
                               "AND state NOT IN ('done','cancelled')").fetchone()[0]

    def enqueue(self, update_id, position, chat, command, *, until=None, **args):
        """Called inside update(). Chat comes only from the incoming private update."""
        if chat != self.owner:
            raise ValueError("forbidden")
        config = self.config()
        if command not in IMPORTS and not config["db_id"]:
            raise ValueError("no_db")
        if config["restoring"] and command != "dialogs":
            raise ValueError("restoring")
        peer = args.get("user_id")
        dialog = args.get("dialog") or args.get("scope")
        original = period = None
        job_id = "j_" + secrets.token_hex(16)
        if command in (*IMPORTS, "resume") and self.import_count() >= MAX_IMPORTS:
            raise ValueError("limit")
        if command in IMPORTS:
            known = self.check_peer(peer)
            dialog = known["ref"] if known else None
            original = job_id
            if command == "save_forwards":
                if args["bot_chat_id"] != chat or any(
                    m.get("author_id", peer) not in (peer, self.owner) for m in args["messages"]
                ):
                    raise ValueError("forbidden")
        elif command == "search":
            self._scope(dialog)
        elif command == "resume":
            self._scope(dialog)
            original = args["import_id"]
            found = self.db.execute("SELECT period FROM interrupted WHERE dialog=? AND import_id=?",
                                    (dialog, original)).fetchone()
            if not found:
                raise ValueError("import_gone")
            period = found["period"]
            peer = self.dialog(dialog)["peer"]
        elif command == "delete":
            peer, cancelled = self._block(dialog)
            args["cancelled_import_ids"] = cancelled
        payload = {"v": 1, "command": command, "job_id": job_id, **args}
        validate("Job", {**payload, "attempt": 1})
        body = encode(payload)
        if len(body) + 32 > MAX_BODY:
            raise ValueError("limit")
        now = self.now()
        if until is not None and until <= now:
            raise ValueError("expired")
        self.db.execute(
            "INSERT INTO jobs(id,update_id,position,chat,command,peer,dialog,original,body,"
            "expected_period,state,created,expires) VALUES (?,?,?,?,?,?,?,?,?,?,'new',?,?)",
            (job_id, update_id, position, chat, command, peer, dialog, original, body, period,
             now, min(until or now+TTL, now+TTL)))
        return job_id

    def _block(self, ref):
        row = self.dialog(ref)
        if not row:
            raise ValueError("scope_gone")
        if row["blocked"] and any(j["command"] == "delete" and j["dialog"] == ref for j in self.pending()):
            raise ValueError("deleting")
        peer = row["peer"]
        ids = set(json.loads(row["cancelled"] or "[]"))
        for j in self.pending():
            if j["peer"] == peer or j["dialog"] in (ref, "all") or j["command"] == "dialogs":
                if j["original"]:
                    ids.add(j["original"])
                self.cancel(j["id"])
        if self.flow().get("user_id") == peer:
            self.set_flow()
        self.db.execute("UPDATE dialogs SET blocked=1,cancelled=? WHERE ref=?", (encode(sorted(ids)), ref))
        return peer, sorted(ids)

    def _finish(self, job_id, state, outcome=None):
        self.db.execute(
            "UPDATE jobs SET state=?,lease=NULL,body=NULL,expected_period=NULL,message_ids='[]',"
            "sending=0,outcome=? WHERE id=?", (state, outcome, job_id))

    def cancel(self, job_id):
        row = self.get(job_id)
        if row and row["state"] not in FINISHED:
            self._finish(job_id, "cancelled")
            self._release_unused()

    def resume(self, job_id):
        row = self.get(job_id)
        if not row or row["state"] != "paused" or row["expires"] <= self.now():
            raise ValueError("expired")
        state = "ready" if json.loads(row["message_ids"]) else "new"
        self.db.execute("UPDATE jobs SET state=?,tries=0,sending=0,lease=NULL,outcome=NULL WHERE id=?",
                        (state, job_id))
        return state

    def start_message(self, job_id, attempt=None):
        with transaction(self.db):
            row = self.get(job_id)
            if attempt is not None:
                self.live(job_id, attempt)
            elif not row or row["state"] != "new" or row["expires"] <= self.now():
                raise Refusal(410, "job_gone")
            if row["sending"]:
                raise Refusal(503, "unavailable")
            self.db.execute("UPDATE jobs SET sending=1 WHERE id=?", (job_id,))
            return row

    def message_sent(self, job_id, message_id, attempt=None):
        with transaction(self.db):
            row = self.get(job_id)
            if attempt is not None:
                self.live(job_id, attempt)
            elif not row or row["state"] != "new":
                raise Refusal(410, "job_gone")
            ids = json.loads(row["message_ids"]) + [message_id]
            self.db.execute("UPDATE jobs SET message_ids=?,sending=0,state=? WHERE id=?",
                            (encode(ids), "active" if attempt else "ready", job_id))

    def send_unknown(self, job_id):
        self.db.execute("UPDATE jobs SET state='paused',lease=NULL WHERE id=? AND sending=1", (job_id,))

    def _database(self, db_id):
        conf = self.config()
        if (conf["db_id"] or conf["reservation"]) not in (None, db_id):
            raise Refusal(409, "db_mismatch")
        return conf

    def claim(self, db_id):
        if self.stopping:
            raise Refusal(503, "unavailable")
        with transaction(self.db):
            self._expire()
            conf = self._database(db_id)
            if self.db.execute("SELECT 1 FROM jobs WHERE state='active'").fetchone():
                return None
            row = self.db.execute(
                "SELECT * FROM jobs WHERE state='ready' AND (? OR command IN ('import','save_forwards')) "
                "AND (NOT ? OR command='dialogs') AND (? OR command!='save_forwards') "
                "ORDER BY (command='delete') DESC,rowid LIMIT 1",
                (int(bool(conf["db_id"])), conf["restoring"], int(self.allow_forwards))).fetchone()
            if not row:
                return None
            if not conf["db_id"]:
                self.db.execute("UPDATE configuration SET reservation=?", (db_id,))
            self.db.execute("UPDATE jobs SET state='active',attempt=attempt+1,tries=tries+1,"
                            "lease=min(expires,?) WHERE id=?", (self.now()+LEASE, row["id"]))
            return {**json.loads(row["body"]), "attempt": row["attempt"]+1}

    def live(self, job_id, attempt):
        row = self.get(job_id)
        now = self.now()
        if not row or row["expires"] <= now or row["state"] == "cancelled":
            raise Refusal(410, "job_gone")
        if row["attempt"] != attempt or row["state"] != "active" or row["lease"] <= now:
            raise Refusal(409, "stale_attempt")
        return row

    def check(self, db_id, result):
        conf = self._database(db_id)
        row = self.get(result["job_id"])
        if row and row["expires"] > self.now() and row["attempt"] == result["attempt"] and row["outcome"]:
            if (row["outcome"] == "ok" and result["status"] == "ok"
                    and SUCCESS[row["command"]] in result) or row["outcome"] == result.get("error"):
                return None
            wrong()
        row = self.live(result["job_id"], result["attempt"])
        if not (conf["db_id"] or conf["reservation"]):
            raise Refusal(409, "db_mismatch")
        if result["status"] == "error":
            return row
        command = row["command"]
        job = json.loads(row["body"])
        if result["status"] == "progress":
            if command not in ("import", "resume"):
                wrong()
        elif SUCCESS[command] not in result:
            wrong()
        if command in (*IMPORTS, "resume"):
            if result["import_id"] != row["original"] or row["dialog"] not in (None, result["dialog"]):
                wrong()
            self._compatible(row["peer"], result["dialog"])
            if result["status"] == "ok":
                if command == "save_forwards":
                    if result["saved"] + result["skipped"] != len(job["messages"]):
                        wrong()
                elif result["period"] != (job.get("period") or json.loads(row["expected_period"])):
                    wrong()
        elif command == "delete":
            if result["deleted"] != row["dialog"]:
                wrong()
        elif command == "search":
            for hit in result["hits"]:
                known = self.dialog(hit["dialog"])
                if not known or known["blocked"] or row["dialog"] not in ("all", hit["dialog"]):
                    wrong()
        elif command == "dialogs":
            ids = set()
            for item in result["dialogs"]:
                self._compatible(item["user_id"], item["dialog"], allow_blocked=True)
                for interrupted in item["interrupted"]:
                    if interrupted["import_id"] in ids:
                        wrong()
                    ids.add(interrupted["import_id"])
        return row

    def _compatible(self, peer, ref, allow_blocked=False):
        known = self.dialog(peer=peer)
        if peer == self.owner or (known and (known["ref"] != ref or (known["blocked"] and not allow_blocked))):
            wrong()
        if not known and self.dialog(ref):
            wrong()

    def _map(self, peer, ref):
        self.db.execute("INSERT OR IGNORE INTO dialogs(peer,ref) VALUES(?,?)", (peer, ref))
        self.db.execute("UPDATE jobs SET dialog=? WHERE peer=? AND dialog IS NULL AND body IS NOT NULL",
                        (ref, peer))

    def accept(self, db_id, result):
        """Called after the final Telegram edit, or directly for progress."""
        with transaction(self.db):
            row = self.check(db_id, result)
            if not row:
                return
            job_id, command = row["id"], row["command"]
            if result["status"] == "error":
                error = result["error"]
                if error in RESUMABLE:
                    self.db.execute("UPDATE jobs SET state='paused',lease=NULL,outcome=? WHERE id=?",
                                    (error, job_id))
                else:
                    self._finish(job_id, "done", error)
                    self._release_unused()
                return
            if command in (*IMPORTS, "resume"):
                self._map(row["peer"], result["dialog"])
                # The worker reports progress only after committing a whole page.
                self.db.execute("UPDATE configuration SET db_id=?,reservation=NULL", (db_id,))
                if result["status"] == "progress":
                    self.db.execute("UPDATE jobs SET lease=min(expires,?) WHERE id=?",
                                    (self.now()+LEASE, job_id))
                    return
                self.db.execute("DELETE FROM interrupted WHERE import_id=?", (row["original"],))
            elif command == "dialogs":
                self.db.execute("DELETE FROM interrupted")
                for dialog in result["dialogs"]:
                    self._map(dialog["user_id"], dialog["dialog"])
                    for item in dialog["interrupted"]:
                        self.db.execute("INSERT INTO interrupted VALUES(?,?,?,?)",
                                        (item["import_id"], dialog["dialog"], encode(item["period"]), row["expires"]))
                self.db.execute("UPDATE configuration SET restoring=0")
            elif command == "delete":
                self.db.execute("DELETE FROM dialogs WHERE ref=?", (row["dialog"],))
            self._finish(job_id, "done", "ok")
