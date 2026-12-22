"""A single SQLCipher connection. Ordinary startup never creates a file."""
import os
import re
import shutil
import stat
from contextlib import contextmanager
from pathlib import Path

import sqlcipher3

SCHEMA = Path(__file__).with_name("schema.sql")
KEY = re.compile(rb"q1:([1-9][0-9]{0,8}):([a-f0-9]{64})\n?")


def secret(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise PermissionError("secret_permissions")
    return path.read_bytes()


def read_key(path):
    match = KEY.fullmatch(secret(path))
    if not match:
        raise ValueError("invalid_key")
    return int(match[1]), match[2]


def _reserve(path):
    if not path.is_absolute() or path.parent.stat().st_mode & 0o077:
        raise PermissionError("queue_permissions")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)


def _connect(path, key):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise PermissionError("queue_permissions")
    db = sqlcipher3.connect(str(path), flags=sqlcipher3.SQLITE_OPEN_READWRITE,
                            isolation_level=None, timeout=1)
    try:
        db.set_key(key)
        db.execute("PRAGMA cipher_log_level=NONE")
        if not db.execute("PRAGMA cipher_version").fetchone()[0].startswith("4."):
            raise ValueError("cipher_required")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("PRAGMA synchronous=FULL")
        db.row_factory = sqlcipher3.Row
        return db
    except BaseException:
        db.close()
        raise


def _check(db, owner, version):
    if db.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise ValueError("queue_schema")
    row = db.execute("SELECT * FROM configuration WHERE singleton=1").fetchone()
    if not row or row["owner"] != owner or row["key_version"] != version:
        raise ValueError("queue_identity")
    if (db.execute("PRAGMA cipher_integrity_check").fetchone()
            or db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or db.execute("PRAGMA foreign_key_check").fetchone()
            or db.execute("PRAGMA journal_mode").fetchone()[0] != "delete"):
        raise ValueError("queue_integrity")
    db.execute("SELECT peer,ref,blocked,cancelled FROM dialogs LIMIT 0")
    db.execute("SELECT id,body,attempt,expires,lease,state FROM jobs LIMIT 0")
    db.execute("SELECT import_id,period FROM interrupted LIMIT 0")


def open_queue(path, key_path, owner, *, create=False, restore_id=None):
    if not path.is_absolute() or path.parent.stat().st_mode & 0o077:
        raise PermissionError("queue_permissions")
    if path.parent.resolve() == key_path.parent.resolve():
        raise ValueError("separate_key")
    version, key = read_key(key_path)
    if create:
        _reserve(path)
    elif not path.stat().st_size:
        raise ValueError("empty_queue")
    db = _connect(path, key)
    try:
        if create:
            db.executescript(SCHEMA.read_text(encoding="utf-8"))
            db.execute("INSERT INTO configuration(singleton,owner,key_version,db_id,restoring) "
                       "VALUES(1,?,?,?,?)", (owner, version, restore_id, int(bool(restore_id))))
            db.commit()
        _check(db, owner, version)
    except BaseException:
        db.close()
        raise
    return db


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def rotate(path, key_path, owner, destination, new_key_path):
    """Offline only. The original closed file and its key remain untouched."""
    version, new_key = read_key(new_key_path)
    if version <= read_key(key_path)[0] or new_key == read_key(key_path)[1]:
        raise ValueError("new_key_required")

    def snapshot(conn):
        return (tuple(conn.execute("SELECT owner,db_id,reservation,next_update "
                                   "FROM configuration").fetchone()),
                conn.execute("SELECT count(*) FROM jobs").fetchone()[0])

    original = open_queue(path, key_path, owner)
    try:
        before = snapshot(original)
    finally:
        original.close()
    _reserve(destination)
    shutil.copyfile(path, destination)
    copy = open_queue(destination, key_path, owner)
    try:
        copy.reset_key(new_key)
        with transaction(copy):
            copy.execute("UPDATE configuration SET key_version=?", (version,))
    finally:
        copy.close()
    reopened = open_queue(destination, new_key_path, owner)
    try:
        if snapshot(reopened) != before:
            raise ValueError("rotation_failed")
    finally:
        reopened.close()
