"""Convert only Telegram forwards whose original date and author can be used."""
from datetime import UTC, datetime

from .contract import telegram_id

ATTACHMENTS = {
    "animation", "audio", "document", "paid_media", "photo", "sticker", "story",
    "video", "video_note", "voice", "caption", "contact", "dice", "game",
    "poll", "venue", "location", "invoice", "successful_payment",
}


def select_forward(message, owner, peer):
    text = message.get("text")
    origin = message.get("forward_origin") or {}
    message_id = message.get("message_id")
    if (not telegram_id(message_id) or not isinstance(text, str) or not text.strip()
            or len(text) > 4096 or "\0" in text or any(message.get(k) is not None for k in ATTACHMENTS)):
        return None
    date = origin.get("date")
    if isinstance(date, datetime):
        if date.tzinfo is None:
            return None
        date = date.astimezone(UTC)
    elif type(date) is int:
        try:
            date = datetime.fromtimestamp(date, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        return None
    result = {"bot_message_id": message_id, "text": text,
              "at": date.strftime("%Y-%m-%dT%H:%M:%SZ"), "origin": origin.get("type")}
    if result["origin"] == "user":
        author = (origin.get("sender_user") or {}).get("id")
        if not telegram_id(author) or author not in (owner, peer):
            return None
        result["author_id"] = author
    elif result["origin"] != "hidden_user":
        return None
    return result
