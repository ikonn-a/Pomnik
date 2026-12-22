"""Send placeholders first. Never persist search hits in the queue."""
import asyncio
import json

from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (TelegramAPIError, TelegramBadRequest, TelegramNetworkError,
                                 TelegramRetryAfter, TelegramServerError)
from aiogram.types import LinkPreviewOptions
from aiohttp import ClientError, ClientTimeout

from .contract import Refusal
from .presentation import results, waiting

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
BACKOFF = (1, 2, 4, 8, 16)


class TelegramSession(AiohttpSession):
    """Keep the five-second connection limit even during long polling."""

    async def make_request(self, bot, method, timeout=None):
        client = await self.create_session()
        endpoint = self.api.api_url(token=bot.token, method=method.__api_method__)
        limits = ClientTimeout(total=timeout or self.timeout, connect=5)
        try:
            async with client.post(endpoint, data=self.build_form_data(bot, method),
                                   timeout=limits, allow_redirects=False) as response:
                body = await response.text()
        except (ClientError, TimeoutError):
            raise TelegramNetworkError(method=method, message="network_error") from None
        return self.check_response(bot=bot, method=method, status_code=response.status, content=body).result


async def retry(operation, *, guard=None, repeatable=True, sleep=asyncio.sleep):
    for index in range(len(BACKOFF) + 1):
        if guard:
            guard(0)
        try:
            return await operation()
        except TelegramRetryAfter as error:
            minimum = error.retry_after
        except (TelegramNetworkError, TelegramServerError, TimeoutError, OSError):
            if not repeatable:
                raise
            minimum = 0
        if index == len(BACKOFF):
            raise Refusal(503, "unavailable")
        delay = max(BACKOFF[index], minimum)
        if guard:
            guard(delay)
        await sleep(delay)


class Delivery:
    def __init__(self, bot, queue, origin):
        self.bot = bot
        self.queue = queue
        self.origin = origin

    async def _placeholder(self, job_id, attempt=None):
        row = self.queue.start_message(job_id, attempt)

        def guard(delay=0):
            if attempt is not None:
                until = self.queue.live(job_id, attempt)["lease"]
            else:
                current = self.queue.get(job_id)
                if not current or current["state"] != "new" or current["expires"] <= self.queue.now():
                    raise Refusal(410, "job_gone")
                until = current["expires"]
            if self.queue.now() + delay >= until:
                raise Refusal(503, "unavailable")

        reply = waiting(row, self.origin)
        try:
            sent = await retry(lambda: self.bot.send_message(
                row["chat"], reply.text if not attempt else "Готовлю продолжение…",
                reply_markup=reply.markup if not attempt else None, link_preview_options=NO_PREVIEW),
                repeatable=False, guard=guard)
            self.queue.message_sent(job_id, sent.message_id, attempt)
        except BaseException:
            self.queue.send_unknown(job_id)
            raise
        return sent.message_id

    async def announce(self, effects):
        if effects.callback_id:
            try:
                await self.bot.answer_callback_query(effects.callback_id)
            except TelegramAPIError:
                pass
        for reply in effects.replies:
            await retry(lambda: self.bot.send_message(
                self.queue.owner, reply.text, reply_markup=reply.markup,
                link_preview_options=NO_PREVIEW), repeatable=False)
        for job_id in effects.jobs:
            await self._placeholder(job_id)

    async def restore(self):
        for row in self.queue.pending():
            if row["state"] == "new":
                try:
                    await self._placeholder(row["id"])
                except (TelegramAPIError, OSError, TimeoutError, Refusal):
                    continue

    async def finish(self, row, result):
        job_id, attempt = row["id"], result["attempt"]
        ids = json.loads(row["message_ids"])

        def guard(delay=0):
            live = self.queue.live(job_id, attempt)
            if self.queue.now() + delay >= live["lease"]:
                raise Refusal(503, "unavailable")

        for index, part in enumerate(results(row, result)):
            guard()
            if index == len(ids):
                ids.append(await self._placeholder(job_id, attempt))
            try:
                await retry(lambda: self.bot.edit_message_text(
                    text=part.text, chat_id=row["chat"], message_id=ids[index],
                    reply_markup=part.markup, link_preview_options=NO_PREVIEW), guard=guard)
            except TelegramBadRequest as error:
                # A previous edit may have succeeded immediately before a crash.
                if "message is not modified" not in error.message.lower():
                    raise
        guard()
