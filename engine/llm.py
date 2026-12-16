"""LLM clients with one interface: query(system_prompt, user_input, timeout) -> str ("" on failure).

- LocalLLM: LM Studio's REST API (the same server the co-op screening answers use).
- GeminiLLM: Google's Gemini API (needs GEMINI_API_KEY from aistudio.google.com).
"""

import json
import re
import time
from collections.abc import Callable
from typing import Protocol

import requests

from core.config import CvSettings
from core.errors import ConfigError

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GEMINI_RETRY_STATUSES = frozenset({429, 503})
GEMINI_RETRY_DELAYS = (5, 15)  # 3 attempts total: wait 5s before attempt 2, 15s before attempt 3
_REASONING_TYPES = ("reasoning", "thinking", "thought")
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


class LLMClient(Protocol):
    name: str

    def query(self, system_prompt: str, user_input: str, timeout: float = ...) -> str: ...


def strip_reasoning(text: str) -> str:
    """Drop <think>...</think> blocks that reasoning models (e.g. Qwen3) put before the answer."""
    return _THINK.sub("", text).strip()


def extract_json(text: str) -> dict | None:
    """First JSON object in a model reply, tolerating code fences and chatter around it."""
    text = strip_reasoning(text)
    text = _FENCE.sub("", text.strip()).strip()
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except ValueError:
        pass
    start = text.find("{")
    while start != -1:
        depth = 0
        in_string = escaped = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            elif ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        value = json.loads(text[start : i + 1])
                        return value if isinstance(value, dict) else None
                    except ValueError:
                        break
        start = text.find("{", start + 1)
    return None


class LocalLLM:
    """LM Studio server on your PC. Returns "" (and prints why) when it isn't reachable."""

    def __init__(
        self, endpoint: str, model: str, post: Callable[..., requests.Response] = requests.post
    ) -> None:
        self.name = f"local:{model}"
        self.endpoint = endpoint
        self.model = model
        self._post = post

    def query(self, system_prompt: str, user_input: str, timeout: float = 180) -> str:
        payload = {"model": self.model, "system_prompt": system_prompt, "input": user_input}
        try:
            response = self._post(
                self.endpoint, headers={"Content-Type": "application/json"}, json=payload, timeout=timeout
            )
            response.raise_for_status()
            text = _response_text(response.json())
        # Same breadth as the old evaluator's catch-all: any odd reply shape means "no answer".
        except (requests.RequestException, ValueError, LookupError, TypeError, AttributeError) as exc:
            print(f"[Local LLM] {type(exc).__name__}: {exc}")
            return ""
        return _FENCE.sub("", strip_reasoning(text)).strip()


def _response_text(data: dict) -> str:
    """Reply text from LM Studio's REST (output/content) or OpenAI-style (choices) responses."""
    raw = data.get("output") or data.get("content")
    if not raw and data.get("choices"):
        choice = data["choices"][0]
        raw = choice.get("message", {}).get("content") or choice.get("text")
    if isinstance(raw, list):
        # Reasoning models send their thinking as separate items; it must never reach a form.
        return "".join(
            item if isinstance(item, str) else item.get("text", "") or item.get("content", "")
            for item in raw
            if isinstance(item, str)
            or (
                isinstance(item, dict)
                and item.get("type") not in _REASONING_TYPES
                and not item.get("thought")
            )
        )
    if isinstance(raw, dict):
        return raw.get("text", "") or raw.get("content", "")
    return raw if isinstance(raw, str) else ""


class GeminiLLM:
    def __init__(
        self,
        api_key: str,
        model: str,
        post: Callable[..., requests.Response] = requests.post,
        json_output: bool = True,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.name = f"gemini:{model}"
        self.model = model
        self._api_key = api_key
        self._post = post
        self.json_output = json_output
        self._sleep = sleep

    def query(self, system_prompt: str, user_input: str, timeout: float = 180) -> str:
        body: dict = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_input}]}],
        }
        if self.json_output:
            body["generationConfig"] = {"responseMimeType": "application/json"}
        total_attempts = len(GEMINI_RETRY_DELAYS) + 1
        for attempt in range(1, total_attempts + 1):
            try:
                # The key goes in a header, never in the URL, so it can't leak into error messages.
                response = self._post(
                    GEMINI_URL.format(model=self.model),
                    headers={"x-goog-api-key": self._api_key, "Content-Type": "application/json"},
                    json=body,
                    timeout=timeout,
                )
            except requests.RequestException as exc:
                print(f"[Gemini] Could not reach the API ({type(exc).__name__}).")
                return ""
            if response.status_code == 200:
                break
            if response.status_code in GEMINI_RETRY_STATUSES and attempt < total_attempts:
                delay = GEMINI_RETRY_DELAYS[attempt - 1]
                print(
                    f"[Gemini] HTTP {response.status_code}, retrying in {delay}s "
                    f"(attempt {attempt + 1} of {total_attempts})"
                )
                self._sleep(delay)
                continue
            try:
                detail = response.json().get("error", {}).get("message", "")
            except ValueError:
                detail = ""
            hint = {
                400: " Check GEMINI_MODEL.",
                403: " Check GEMINI_API_KEY.",
                404: " Check GEMINI_MODEL.",
                429: " Rate limit or free-tier quota reached; try later.",
            }.get(response.status_code, "")
            print(f"[Gemini] HTTP {response.status_code}: {detail[:200]}{hint}")
            return ""
        try:
            data = response.json()
            parts = data["candidates"][0]["content"]["parts"]
        except (ValueError, KeyError, IndexError, TypeError):
            print("[Gemini] Empty or blocked response.")
            return ""
        return "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()


def make_llm(settings: CvSettings, provider: str | None = None) -> LLMClient | None:
    provider = provider or settings.provider
    if provider == "gemini":
        if not settings.gemini_api_key:
            raise ConfigError("Set GEMINI_API_KEY in .env to use Gemini (free key at aistudio.google.com).")
        return GeminiLLM(settings.gemini_api_key, settings.gemini_model)
    if provider == "local":
        return LocalLLM(settings.llm_endpoint, settings.writing_model)
    return None
