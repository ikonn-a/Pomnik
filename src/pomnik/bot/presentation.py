from dataclasses import dataclass
from datetime import UTC, datetime

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from .jobs import RESUMABLE, tag


@dataclass
class Reply:
    text: str
    markup: object = None


def button(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def keyboard(*rows):
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


def open_button(origin, text="Открыть Помник"):
    return InlineKeyboardButton(text=text, web_app=WebAppInfo(url=origin + "/"))


def home(origin):
    return keyboard(
        [button("Импорт", "import"), button("Мои диалоги", "dialogs")],
        [button("Искать по всем", "all"), button("Задания", "tasks")],
        [open_button(origin)])


def deadline(ts):
    return datetime.fromtimestamp(ts, UTC).strftime("%d.%m.%Y %H:%M UTC")


def waiting(row, origin):
    name = {
        "search": "Вопрос принят. Для поиска откройте Помник на прежнем устройстве.",
        "save_forwards": "Проверьте авторов, дубли и связи в Помнике. Сохранение после подтверждения.",
        "import": "Готова загрузка учебной истории. Откройте Помник для записи.",
        "resume": "Откройте Помник, чтобы продолжить загрузку.",
        "delete": "Загрузки остановлены. Откройте Помник для удаления на устройстве.",
        "dialogs": "Откройте Помник, чтобы получить состояние диалогов.",
    }[row["command"]]
    action = "Сохранить в Помник" if row["command"] == "save_forwards" else "Открыть Помник"
    return Reply(f"{name}\nЖду до {deadline(row['expires'])}.",
                 keyboard([open_button(origin, action)], [button("Отменить", "stop:" + row["id"])]))


def split_text(text, limit=4096):
    """Preserve every character, including line breaks and non-BMP quotes."""
    start = units = 0
    for pos, char in enumerate(text):
        width = 2 if ord(char) > 0xffff else 1
        if units + width > limit:
            yield text[start:pos]
            start, units = pos, 0
        units += width
    if start < len(text):
        yield text[start:]


MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля",
          "августа", "сентября", "октября", "ноября", "декабря")


def day(at):
    date = datetime.fromisoformat(at)
    return f"{date.day} {MONTHS[date.month-1]} {date.year}"


def quote(item, head):
    at = item["at"]
    when = at[11:19] if at[:10] == head[:10] else f"{day(at)} · {at[11:19]}"
    source = " · Выборочные сообщения" if item["source"] == "forwards" else ""
    return f"{item['author']} · {when}{source} · «{item['text']}»"


def search_text(result):
    chunks = []
    for hit in result["hits"]:
        first = hit.get("question") or hit.get("topic") or hit["answers"][0]
        at = first["at"]
        lines = [f"{hit['title']} · {day(at)} · UTC"]
        if "question" in hit:
            lines += ["Вы уже спрашивали", quote(hit["question"], at)]
        if hit["answers"]:
            lines += ["Есть ответ", *(quote(a, at) for a in hit["answers"])]
        elif "topic" in hit:
            lines += ["Похожая тема", quote(hit["topic"], at), "В загруженной истории ответа нет."]
        else:
            lines += ["Подтверждённого ответа нет."]
        lines.append("Последний импорт · " + day(hit["last_import_at"]))
        chunks.append("\n\n".join(lines))
    if not chunks:
        chunks.append("Совпадений в загруженной истории нет.")
    if "incomplete_dialogs" in result:
        chunks.append(f"Пропущено диалогов без завершённой загрузки — {result['incomplete_dialogs']}.")
    if result.get("fallback") == "lexical":
        chunks.append("Поиск только по тексту.")
    return "\n\n".join(chunks)


ERRORS = {
    "scope_gone": "Диалог удалён. Выберите другой в «Моих диалогах».",
    "import_gone": "Загрузка больше недоступна.",
    "cancelled": "Задание отменено.",
    "import_incomplete": "Поиск доступен после завершения первой загрузки.",
    "db_unavailable": "База недоступна. Откройте Помник на прежнем устройстве.",
    "db_corrupt": "Не удалось подтвердить целостность базы. Сохраните исходный файл.",
    "storage_full": "Для записи не хватает места на устройстве.",
    "source_unavailable": "Источник истории недоступен. Доступна ручная пересылка.",
    "result_too_large": "Результат не помещается. Сузьте область поиска или период.",
}


def period(value):
    return f"{value['date_from']} — {value['date_to']} · {value['time_zone']}"


def results(row, result):
    if result["status"] == "error":
        code = result["error"]
        markup = keyboard([button("Продолжить", "more:" + row["id"])]) if code in RESUMABLE else None
        return [Reply(ERRORS[code], markup)]
    if row["command"] == "search":
        return [Reply(part) for part in split_text(search_text(result))]
    if row["command"] == "delete":
        return [Reply("Диалог удалён из Помника. Отправленные сообщения остались в Telegram.")]
    if row["command"] == "dialogs":
        replies = []
        for number, item in enumerate(result["dialogs"], 1):
            ref = tag(item["dialog"])
            lines = [f"{number}. {item['title']}"]
            lines.extend(period(p) for p in item["periods"])
            if item["has_forwards"]:
                lines.append("Выборочные сообщения")
            last = item.get("last_import_at")
            lines.append("Последний импорт · " + (last or "пока нет"))
            actions = [[button(f"{number} · Искать здесь", f"pick:{ref}"),
                        button(f"{number} · Удалить", f"remove:{ref}")]]
            for i, interrupted in enumerate(item["interrupted"], 1):
                lines.append(f"{i}. Прервано · {period(interrupted['period'])}")
                actions.append([button(f"{number} · Продолжить загрузку {i}",
                                       "resume:" + tag(interrupted["import_id"]))])
            parts = [Reply(part) for part in split_text("\n".join(lines))]
            parts[-1].markup = keyboard(*actions)
            if replies and len(parts) == 1:
                previous = replies[-1]
                together = previous.text + "\n\n" + parts[0].text
                buttons = previous.markup.inline_keyboard + actions
                if len(buttons) <= 8 and len(together.encode("utf-16-le")) <= 8192:
                    previous.text, previous.markup = together, keyboard(*buttons)
                    continue
            replies.extend(parts)
        return replies or [Reply("Подключённых диалогов пока нет.")]
    label = "Выборочные сообщения" if result.get("selective") else period(result["period"])
    return [Reply(f"{label}\nСохранено — {result['saved']}. Пропущено — {result['skipped']}.\n"
                  f"Последний импорт · {result['last_import_at']}",
                  keyboard([button("Искать здесь", "pick:" + tag(result["dialog"])),
                            button("Мои диалоги", "dialogs")]))]
