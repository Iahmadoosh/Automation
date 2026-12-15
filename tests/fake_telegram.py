"""In-memory Telegram Bot API for tests: pass .post / .get to TelegramNotifier."""

import requests

CHAT = "42"
TOKEN = "123:secret-token"


class FakeResponse:
    def __init__(self, status_code: int = 200, body: dict | None = None) -> None:
        self.status_code = status_code
        self._body = body if body is not None else {"ok": status_code == 200}

    def json(self) -> dict:
        return self._body


class FakeTelegram:
    """answer: "approve" / "skip" / None (never answers). A stranger's press can be queued first."""

    def __init__(self, answer: str | None = None, stranger_first: bool = False, down: bool = False) -> None:
        self.answer = answer
        self.stranger_first = stranger_first
        self.down = down
        self.calls: list[tuple[str, dict]] = []
        self.documents: list[str] = []
        self.updates: list[dict] = []
        self._next_id = 100

    def _queue(self, message_id: int, data: str, user_id: str) -> None:
        self._next_id += 1
        self.updates.append(
            {
                "update_id": self._next_id,
                "callback_query": {
                    "id": f"cb{self._next_id}",
                    "data": data,
                    "from": {"id": int(user_id), "username": f"user{user_id}"},
                    "message": {"message_id": message_id, "chat": {"id": int(user_id)}},
                },
            }
        )

    def post(self, url: str, timeout: float, json: dict | None = None, data=None, files=None) -> FakeResponse:
        if self.down:
            raise requests.ConnectionError(f"failed {url}")
        method = url.rsplit("/", 1)[1]
        payload = dict(json or data or {})
        self.calls.append((method, payload))
        if method == "sendDocument":
            self.documents.append(files["document"][0])
        if method != "sendMessage":
            return FakeResponse(200, {"ok": True, "result": True})
        self._next_id += 1
        message_id = self._next_id
        buttons = payload.get("reply_markup", {}).get("inline_keyboard", [[]])[0]
        by_label = {b["text"].lower(): b["callback_data"] for b in buttons}
        if buttons and self.stranger_first:
            self._queue(message_id, by_label["approve"], "666")
        if buttons and self.answer:
            self._queue(message_id, by_label[self.answer], CHAT)
        return FakeResponse(200, {"ok": True, "result": {"message_id": message_id}})

    def get(self, url: str, params: dict, timeout: float) -> FakeResponse:
        if self.down:
            raise requests.ConnectionError(f"failed {url}")
        ready = [u for u in self.updates if u["update_id"] >= params["offset"]]
        self.updates = []
        return FakeResponse(200, {"ok": True, "result": ready})

    def methods(self) -> list[str]:
        return [m for m, _ in self.calls]

    def texts(self) -> list[str]:
        return [p.get("text", "") for m, p in self.calls if m in ("sendMessage", "editMessageText")]
