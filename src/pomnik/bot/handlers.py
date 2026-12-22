"""Synchronous Telegram decisions. The polling loop performs network I/O afterwards."""
import secrets
from dataclasses import dataclass, field

from aiogram.types import KeyboardButton, KeyboardButtonRequestUsers, ReplyKeyboardMarkup, ReplyKeyboardRemove

from .contract import Refusal, parse_id, telegram_id, validate
from .forwards import select_forward
from .jobs import MAX_IMPORTS, TTL, tag
from .presentation import ERRORS, Reply, button, deadline, home, keyboard, open_button

START = (
    "Помник ищет ваши вопросы и ответы в загруженных диалогах.\n\n"
    "Выберите «Импорт» или задайте вопрос. По умолчанию поиск идёт по всем диалогам. "
    "Для одного собеседника нажмите «Мои диалоги» и выберите «Искать здесь».\n\n"
    "Вопросы и пересылки хранятся в зашифрованной очереди до подтверждения, отмены "
    "или 24 часов. История остаётся в базе на устройстве. После очистки данных сайта "
    "она может исчезнуть. Никому не отправляйте фразу восстановления или коды Telegram."
)
DEMO_HELP = ("Для учебной истории нажмите кнопку или отправьте команду\n"
             "/demo 2001,2002 2025-02-01 2025-02-28 UTC\n"
             "Укажите номера, даты включительно и часовой пояс. Для Лены — 2001, Иры — 2002.")
INVALID = {
    **ERRORS,
    "no_db": "Сначала завершите импорт в Помнике.",
    "restoring": "Сначала откройте «Мои диалоги», чтобы восстановить подключения.",
    "deleting": "Удаление ещё не завершено. Откройте Помник или подтвердите удаление повторно.",
    "limit": "Достигнут лимит загрузок. Завершите или отмените задания.",
    "expired": "Срок истёк или задание уже завершено.",
    "self": "Выберите собеседника, отличного от вас.",
    "draft": "Подборка уже открыта. Завершите её через /save или отмените через /cancel.",
    "format": "Проверьте команду и значения. Справка доступна по /help.",
}


@dataclass
class Effects:
    replies: list[Reply] = field(default_factory=list)
    jobs: list[str] = field(default_factory=list)
    callback_id: str | None = None


class Handlers:
    def __init__(self, queue, origin, *, android_verified=False, sample=None):
        self.queue = queue
        self.origin = origin
        self.android_verified = android_verified
        self.sample = sample

    def process(self, update):
        if not isinstance(update, dict):
            update = update.model_dump(mode="python", by_alias=True, exclude_none=True)
        uid = update["update_id"]
        with self.queue.update(uid) as fresh:
            if not fresh:
                return Effects()
            callback = update.get("callback_query") or {}
            message = callback.get("message") or update.get("message") or {}
            sender = (callback or message).get("from") or {}
            chat = message.get("chat") or {}
            if (chat.get("type") != "private" or sender.get("id") != self.queue.owner
                    or chat.get("id") != self.queue.owner or sender.get("is_bot")
                    or (callback and not callback.get("data"))):
                return Effects()
            out = Effects(callback_id=callback.get("id"))
            self.queue.db.execute("SAVEPOINT action")
            try:
                self._act(uid, chat["id"], message, callback.get("data"), out)
            except (ValueError, Refusal) as error:
                self.queue.db.execute("ROLLBACK TO action")
                out.jobs.clear()
                out.replies = [Reply(INVALID.get(str(error), INVALID["format"]), home(self.origin))]
            finally:
                self.queue.db.execute("RELEASE action")
            return out

    def _act(self, uid, chat, message, data, out):
        q = self.queue
        text = "" if data is not None else (message.get("text") or "").strip()
        flow = q.flow()
        if data is None and (message.get("forward_origin") or "forward_date" in message):
            if flow.get("mode") == "collect":
                out.replies.append(self._collect(flow, message))
            else:
                out.replies.append(Reply("Для пересылок сначала выберите «Импорт».", home(self.origin)))
            return
        command, _, params = text.partition(" ")
        cmd = command.split("@")[0].lower() if command.startswith("/") else ""
        if data is None:
            data = {
                "/start": "home", "/help": "home", "/import": "import", "/dialogs": "dialogs",
                "/save": "save", "/cancel": "cancel", "/jobs": "tasks", "/all": "all",
                "/forward": "forward", "/demo": "demo", "/reset": "reset",
                "/sample": "sample",
            }.get(cmd)
        if data:
            self._action(data, params.strip(), uid, chat, out)
        elif flow.get("mode") == "peer":
            users = message.get("users_shared") or {}
            if users.get("request_id") != flow["request"] or len(users.get("users", [])) != 1:
                out.replies.append(Reply("Выберите человека кнопкой или отправьте /forward 2001 Лена."))
                return
            user = users["users"][0]
            title = " ".join(filter(None, (user.get("first_name"), user.get("last_name"))))
            out.replies.append(self._start_collection(user.get("user_id"), title))
        elif flow.get("mode") == "collect":
            out.replies.append(self._collect(flow, message))
        elif cmd and cmd != "/search":
            out.replies.append(Reply("Неизвестная команда. Справка доступна по /help.", home(self.origin)))
        else:
            query = params.strip() if cmd == "/search" else text
            if not query or len(query) > 1024:
                out.replies.append(Reply("Отправьте текстовый вопрос длиной до 1024 символов."))
                return
            out.jobs.append(q.enqueue(uid, 0, chat, "search", scope=q.config()["scope"], query=query))

    def _action(self, data, params, uid, chat, out):
        q = self.queue
        action, _, key = data.partition(":")
        say = out.replies.append
        if data == "home":
            prefix = ("Учебный режим. Введите /demo для истории или /sample для примера пересылок. "
                      "Не отправляйте личные данные.\n\n" if self.sample else "")
            say(Reply(prefix + START, home(self.origin)))
        elif data == "import":
            manual = (button("Учебные пересылки", "sample") if self.sample
                      else button("Переслать сообщения", "forward"))
            say(Reply("Выберите источник. История за даты доступна для учебных данных.",
                      keyboard([manual], [button("Учебная история", "demo")])))
        elif data == "sample":
            if not self.sample or self.sample.get("synthetic") is not True:
                say(Reply("Пример пересылок доступен во временном демо. Для истории отправьте /demo."))
                return
            peer = self.sample["selected_dialog"]
            original = self.sample["owner_id"]
            messages = []
            for entry in self.sample["messages"]:
                item = select_forward(entry, original, peer["user_id"])
                if item:
                    if item.get("author_id") == original:
                        item["author_id"] = q.owner
                    messages.append(item)
            skipped = len(self.sample["messages"]) - len(messages)
            say(Reply(f"Учебная подборка. Принято — {len(messages)}. Пропущено — {skipped}."))
            out.jobs.append(q.enqueue(uid, 0, chat, "save_forwards", bot_chat_id=chat,
                                      messages=messages, **peer))
        elif action == "demo":
            if key:
                params = f"{key} 2025-02-01 2025-02-28 UTC"
            if not params:
                say(Reply(DEMO_HELP, keyboard([button("Лена", "demo:2001"), button("Ира", "demo:2002")],
                                              [button("Обе за февраль", "demo:2001,2002")])))
                return
            peers, start, end, zone = params.split()
            period = {"date_from": start, "date_to": end, "time_zone": zone}
            validate("Period", period)
            selected = list(dict.fromkeys(parse_id(s) for s in peers.split(",")))
            if any(peer not in (2001, 2002, 2003) for peer in selected):
                raise ValueError("format")
            for pos, peer in enumerate(selected):
                out.jobs.append(q.enqueue(uid, pos, chat, "import", user_id=peer, period=period))
        elif data == "forward":
            say(self._forward(params))
        elif data == "save":
            self._save(uid, chat, out)
        elif data == "cancel":
            if q.flow():
                q.set_flow()
                say(Reply("Подборка отменена и очищена.", ReplyKeyboardRemove(remove_keyboard=True)))
            else:
                self._tasks(say)
        elif data == "tasks":
            self._tasks(say)
        elif data == "dialogs":
            out.jobs.append(q.enqueue(uid, 0, chat, "dialogs"))
        elif data == "all":
            q.choose("all")
            say(Reply("Задайте вопрос по всем диалогам."))
        elif action in ("pick", "remove", "delete"):
            item = q.by_tag(key)
            if not item:
                raise ValueError("scope_gone")
            ref = item["ref"]
            if action == "pick":
                q.choose(ref)
                say(Reply("Выбран один диалог. Отправьте вопрос."))
            elif action == "remove":
                say(Reply(f"Удалить диалог с пользователем {item['peer']}, его тексты, индекс, "
                          "связи и ожидающие загрузки? "
                          "Сообщения в Telegram останутся.",
                          keyboard([button("Удалить из Помника", f"delete:{key}"), button("Назад", "home")])))
            else:
                out.jobs.append(q.enqueue(uid, 0, chat, "delete", dialog=ref))
        elif action == "resume":
            item = q.interrupted(key)
            if not item:
                raise ValueError("import_gone")
            out.jobs.append(q.enqueue(uid, 0, chat, "resume", dialog=item["dialog"], import_id=item["import_id"]))
        elif action == "stop":
            q.cancel(key)
            say(Reply("Задание остановлено. Уже записанные на устройстве данные сохраняются."))
        elif action == "more":
            if q.resume(key) == "new":
                out.jobs.append(key)
            else:
                say(Reply("Повторы возобновлены.", keyboard([open_button(self.origin)])))
        elif data == "reset":
            token = secrets.token_hex(12)
            if q.flow():
                raise ValueError("draft")
            q.set_flow({"mode": "reset", "token": token}, q.now()+300)
            say(Reply("Сбросить привязку после потери устройства? Все задания отменятся. Сервер не "
                      "восстановит историю. Существующий файл на телефоне не будет перезаписан.",
                      keyboard([button("Сбросить привязку", "reset-ok:" + token), button("Отмена", "cancel")])))
        elif action == "reset-ok" and q.flow().get("token") == key:
            for job in q.pending():
                q.cancel(job["id"])
            q.db.execute("DELETE FROM dialogs")
            q.db.execute("UPDATE configuration SET reservation=NULL,db_id=NULL,restoring=0,scope='all'")
            q.set_flow()
            say(Reply("Привязка сброшена. Для нового устройства начните явный импорт.", home(self.origin)))

    def _tasks(self, say):
        pending = self.queue.pending()
        if not pending:
            say(Reply("Ожидающих заданий нет.", home(self.origin)))
        names = {"import": "История", "save_forwards": "Пересылки", "search": "Поиск",
                 "dialogs": "Мои диалоги", "delete": "Удаление", "resume": "Продолжение импорта"}
        for row in pending:
            job_id = row["id"]
            action = (button("Продолжить", "more:" + job_id) if row["state"] == "paused"
                      else open_button(self.origin))
            say(Reply(f"{names[row['command']]} · до {deadline(row['expires'])}",
                      keyboard([action, button("Отменить", "stop:" + job_id)])))
        for item in self.queue.db.execute("SELECT ref FROM dialogs WHERE blocked"):
            if not any(j["command"] == "delete" and j["dialog"] == item["ref"] for j in pending):
                say(Reply("Удаление не завершилось. Загрузки по этому диалогу заблокированы.",
                          keyboard([button("Подтвердить заново", "remove:" + tag(item["ref"]))])))

    def _forward(self, params):
        if not self.android_verified:
            return Reply("Реальные пересылки выключены до проверки защищённого хранилища "
                         "в Telegram на Android. Можно проверить учебную историю.",
                         keyboard([button("Учебная история", "demo")]))
        if self.queue.flow().get("mode") == "collect":
            raise ValueError("draft")
        if params:
            peer, _, title = params.partition(" ")
            return self._start_collection(parse_id(peer), title)
        request_id = secrets.randbelow(2**30)
        self.queue.set_flow({"mode": "peer", "request": request_id})
        button_users = KeyboardButtonRequestUsers(request_id=request_id, user_is_bot=False,
                                                  request_name=True, max_quantity=1)
        markup = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="Выбрать собеседника", request_users=button_users)]],
            resize_keyboard=True, one_time_keyboard=True)
        return Reply("Выберите человека через Telegram или укажите ID и имя командой /forward 2001 Лена. "
                     "Название само по себе не подтверждает личность.", markup)

    def _start_collection(self, peer, title):
        if not telegram_id(peer) or not title.strip() or len(title.strip()) > 128:
            raise ValueError("format")
        self.queue.check_peer(peer)
        if self.queue.import_count() >= MAX_IMPORTS:
            raise ValueError("limit")
        until = self.queue.now() + TTL
        self.queue.set_flow({"mode": "collect", "user_id": peer, "title": title.strip(), "messages": [],
                             "skipped": 0, "until": until}, until)
        return Reply(f"{title.strip()} · Выборочные сообщения\nХраню подборку до {deadline(until)}, "
                     "подтверждения или отмены. Перешлите тексты обоих участников. "
                     "Вложения и подписи пропускаются. Для предпросмотра нажмите /save, для отмены /cancel.",
                     ReplyKeyboardRemove(remove_keyboard=True))

    def _collect(self, flow, message):
        if not self.android_verified:
            self.queue.set_flow()
            return self._forward("")
        batch = flow["messages"]
        accepted = select_forward(message, self.queue.owner, flow["user_id"])
        if not accepted:
            flow["skipped"] += 1
        elif len(batch) >= 10 * (MAX_IMPORTS - self.queue.import_count()):
            raise ValueError("limit")
        elif not any(item["bot_message_id"] == accepted["bot_message_id"] for item in batch):
            batch.append(accepted)
        self.queue.set_flow(flow, flow["until"])
        return Reply(f"Принято — {len(batch)}. Пропущено — {flow['skipped']}.",
                     keyboard([button("Проверить и сохранить", "save"), button("Отменить", "cancel")]))

    def _save(self, uid, chat, out):
        flow = self.queue.flow()
        if not flow.get("messages") or not self.android_verified:
            out.replies.append(Reply("В подборке нет доступных текстов.", home(self.origin)))
            return
        for start in range(0, len(flow["messages"]), 10):
            out.jobs.append(self.queue.enqueue(
                uid, start // 10, chat, "save_forwards", user_id=flow["user_id"], title=flow["title"],
                bot_chat_id=chat, messages=flow["messages"][start:start + 10], until=flow["until"]))
        self.queue.set_flow()
