"""The versioned contract is the validator's source of truth."""
import json
import re
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[3]
SPEC = json.loads((ROOT / "contracts/openapi.json").read_bytes())
MAX_BODY = SPEC["x-max-body-bytes"]
MAX_ID = SPEC["components"]["schemas"]["TelegramId"]["maximum"]
FORMATS = FormatChecker()


class Refusal(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate")
        result[key] = value
    return result


def _not_json(_):
    raise ValueError("number")


def decode(raw):
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=_not_json)
        # Reject unpaired UTF-16 surrogates, including escaped ones.
        json.dumps(value, ensure_ascii=False).encode("utf-8")
        return value
    except (ValueError, RecursionError):
        raise Refusal(400, "bad_json") from None


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


@FORMATS.checks("iana-zone", raises=(ZoneInfoNotFoundError, ValueError, OSError))
def _zone(value):
    return not isinstance(value, str) or bool(ZoneInfo(value))


@FORMATS.checks("date-time", raises=ValueError)
def _time(value):
    return not isinstance(value, str) or bool(datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))


@FORMATS.checks("date", raises=ValueError)
def _day(value):
    return not isinstance(value, str) or bool(date.fromisoformat(value))


@lru_cache(maxsize=None)
def validator(name):
    schema = {"components": SPEC["components"], "$ref": f"#/components/schemas/{name}"}
    return Draft202012Validator(schema, format_checker=FORMATS)


def _consistent(value):
    if isinstance(value, dict):
        if "date_from" in value and value["date_from"] > value["date_to"]:
            return False
        if "messages" in value:
            if len({m["bot_message_id"] for m in value["messages"]}) != len(value["messages"]):
                return False
        if "dialogs" in value:
            items = value["dialogs"]
            if any(len({d[k] for d in items}) != len(items) for k in ("user_id", "dialog")):
                return False
        for key in ("dialog", "job_id", "import_id", "scope", "deleted", "db_id"):
            if key in value and value[key].endswith("\n"):
                return False
        return all(_consistent(item) for item in value.values())
    if isinstance(value, list):
        return all(_consistent(item) for item in value)
    if isinstance(value, str):
        return "\x00" not in value
    return not isinstance(value, float)


def validate(name, value):
    try:
        if validator(name).is_valid(value) and _consistent(value):
            return
    except (RecursionError, OverflowError):
        pass
    raise Refusal(422, "invalid_payload")


def telegram_id(value):
    return type(value) is int and 1 <= value <= MAX_ID


def parse_id(value):
    if not re.fullmatch(r"[1-9][0-9]{0,15}", value) or not telegram_id(int(value)):
        raise ValueError("id")
    return int(value)
