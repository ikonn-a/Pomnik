"""Interactive pairing for a disposable demo or initial server setup."""
import asyncio
import getpass
import logging
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramConflictError, TelegramUnauthorizedError
from aiogram.utils.token import TokenValidationError

from pomnik.bot.__main__ import serve
from pomnik.bot.delivery import TelegramSession
from pomnik.bot.storage import open_queue


async def pair(bot, nonce):
    me = await bot.get_me()
    print("Откройте на телефоне личный чат по ссылке и нажмите «Запустить».")
    print(f"https://t.me/{me.username}?start={nonce}")
    print("Ссылка действует 5 минут. Не пересылайте её.")
    offset = None
    async with asyncio.timeout(300):
        while True:
            batch = await bot.get_updates(offset=offset, allowed_updates=["message"], timeout=25,
                                          request_timeout=35)
            for update in batch:
                offset = update.update_id + 1
                msg = update.message
                if (msg and msg.chat.type == "private" and msg.from_user
                        and msg.chat.id == msg.from_user.id and not msg.from_user.is_bot
                        and msg.text == f"/start {nonce}"):
                    return msg.from_user.id, update.update_id


def prepare(folder, owner, token):
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.stat().st_mode & 0o077:
        raise PermissionError
    files = {"owner.id": str(owner), "bot.token": token, "queue.key": "q1:1:" + secrets.token_hex(32)}
    if any((folder / name).exists() for name in files):
        raise FileExistsError
    for name, value in files.items():
        with (folder / name).open("x", encoding="utf-8") as file:
            file.write(value + "\n")
        (folder / name).chmod(0o600)


async def run(configure):
    if not sys.stdin.isatty() or (not configure and not re.fullmatch(
        r"https://[a-z0-9-]+\.trycloudflare\.com", os.environ.get("POMNIK_ORIGIN", "")
    )):
        raise ValueError("interactive_demo_only")
    token = getpass.getpass("Токен бота от @BotFather (ввод скрыт) · ").strip()
    async with Bot(token=token, session=TelegramSession(timeout=10)) as bot:
        owner, start = await pair(bot, secrets.token_urlsafe(16))
    if configure:
        prepare(Path("/setup"), owner, token)
        print("Привязка готова. Сохраните резервную копию queue.key отдельно до создания очереди.")
        return
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        key = root / "queue-key"
        key.write_text("q1:1:" + secrets.token_hex(32))
        key.chmod(0o600)
        (root / "queue").mkdir(mode=0o700)
        db = open_queue(root / "queue/jobs.db", key, owner, create=True)
        try:
            db.execute("UPDATE configuration SET next_update=?", (start,))
            print("Привязка готова. Отправьте /demo в чат и выберите учебный диалог.")
            print("Оставьте терминал открытым. Для остановки нажмите Ctrl+C.")
            await serve(db, demo=token)
        finally:
            db.close()


def main():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(run(sys.argv[1:] == ["--configure"]))
        return 0
    except (TokenValidationError, TelegramUnauthorizedError):
        print("Telegram отклонил токен. Проверьте его в @BotFather.", file=sys.stderr)
    except TelegramConflictError:
        print("Этот бот уже используется. Создайте отдельного бота для пробы.", file=sys.stderr)
    except TimeoutError:
        print("Ожидание истекло. Повторите запуск и откройте новую ссылку.", file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    except FileExistsError:
        print("Секреты уже существуют. Старые файлы оставлены без изменений.", file=sys.stderr)
    except Exception:
        print("Не удалось запустить демо. Проверьте Docker, сеть и доступ к Telegram.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
