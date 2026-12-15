"""Push notifications to your phone through a Telegram bot.

Set TELEGRAM_BOT_TOKEN (from @BotFather) and TELEGRAM_CHAT_ID in .env.
"""

import json
import os
from collections.abc import Callable, Sequence
from pathlib import Path

import requests

from core.errors import NotifyError

# Telegram rejects messages over 4096 characters; leave room for safety.
MAX_MESSAGE_CHARS = 4000
API_URL = "https://api.telegram.org/bot{token}/{method}"


def split_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Split long text into chunks under the limit, preferring line breaks."""
    chunks: list[str] = []
    text = text.strip()
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


class TelegramNotifier:
    def __init__(
        self,
        token: str,
        chat_id: str,
        post: Callable[..., requests.Response] = requests.post,
        timeout: float = 20,
        get: Callable[..., requests.Response] = requests.get,
    ) -> None:
        self._token = token
        self.chat_id = chat_id
        self._post = post
        self._get = get
        self.timeout = timeout
        self._offset = 0

    def _call(self, method: str, timeout: float | None = None, **kwargs: object) -> object:
        """POST (or GET for getUpdates) one Bot API method; returns its "result"."""
        send = self._get if method == "getUpdates" else self._post
        try:
            response = send(
                API_URL.format(token=self._token, method=method), timeout=timeout or self.timeout, **kwargs
            )
        except requests.RequestException as exc:
            # The request URL contains the token, so never echo the raw exception.
            raise NotifyError(f"Could not reach Telegram ({type(exc).__name__}).") from None
        if response.status_code != 200:
            try:
                detail = response.json().get("description", "")
            except ValueError:
                detail = ""
            hint = {
                401: " Check TELEGRAM_BOT_TOKEN.",
                404: " Check TELEGRAM_BOT_TOKEN.",
                400: " Check TELEGRAM_CHAT_ID, and that you pressed Start in the bot's chat.",
                403: " You blocked the bot or never pressed Start in its chat.",
            }.get(response.status_code, "")
            raise NotifyError(f"Telegram returned HTTP {response.status_code} {detail}.{hint}".strip())
        try:
            return response.json().get("result")
        except ValueError:
            raise NotifyError("Telegram sent a reply that isn't JSON.") from None

    def _send_one(self, text: str, **extra: object) -> object:
        body = {"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True, **extra}
        return self._call("sendMessage", json=body)

    def send(self, messages: Sequence[str]) -> int:
        """Send each message (splitting long ones). Returns the number of Telegram messages sent."""
        sent = 0
        for message in messages:
            for chunk in split_message(message):
                self._send_one(chunk)
                sent += 1
        return sent

    def send_buttons(self, text: str, buttons: Sequence[tuple[str, str]]) -> int:
        """One message (cut to the limit) with a row of (label, callback data) buttons. Returns its id."""
        if len(text) > MAX_MESSAGE_CHARS:
            text = text[: MAX_MESSAGE_CHARS - 3] + "..."
        keyboard = [[{"text": label, "callback_data": data} for label, data in buttons]]
        result = self._send_one(text, reply_markup={"inline_keyboard": keyboard})
        if not isinstance(result, dict) or "message_id" not in result:
            raise NotifyError("Telegram did not return the sent message.")
        return int(result["message_id"])

    def send_document(self, path: Path, caption: str = "") -> None:
        with open(path, "rb") as fh:
            self._call(
                "sendDocument",
                data={"chat_id": self.chat_id, "caption": caption[:1000]},
                files={"document": (path.name, fh)},
                timeout=max(self.timeout, 60),
            )

    def edit_message(self, message_id: int, text: str) -> None:
        """Replace a message's text; this also removes its buttons."""
        if len(text) > MAX_MESSAGE_CHARS:
            text = text[: MAX_MESSAGE_CHARS - 3] + "..."
        self._call("editMessageText", json={"chat_id": self.chat_id, "message_id": message_id, "text": text})

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self._call("answerCallbackQuery", json={"callback_query_id": callback_id, "text": text})

    def poll_callbacks(self, wait_s: int) -> list[dict]:
        """Long-poll for button presses. Only presses in TELEGRAM_CHAT_ID are returned; the rest are
        consumed and ignored so a stranger who finds the bot can never approve anything."""
        updates = self._call(
            "getUpdates",
            params={
                "offset": self._offset,
                "timeout": wait_s,
                "allowed_updates": json.dumps(["callback_query"]),
            },
            timeout=wait_s + 15,
        )
        presses = []
        for update in updates if isinstance(updates, list) else []:
            self._offset = max(self._offset, int(update.get("update_id", 0)) + 1)
            query = update.get("callback_query") or {}
            chat = (query.get("message") or {}).get("chat") or {}
            if (
                query
                and str(chat.get("id")) == self.chat_id
                and str(query.get("from", {}).get("id")) == self.chat_id
            ):
                presses.append(query)
        return presses


def load_notifier() -> TelegramNotifier | None:
    """Notifier from the environment, or None when Telegram isn't configured."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token and not chat_id:
        return None
    if not token or not chat_id:
        raise NotifyError("Set both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env (or neither).")
    return TelegramNotifier(token, chat_id)
