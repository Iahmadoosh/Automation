import requests

from engine.llm import GeminiLLM, LocalLLM, extract_json, strip_reasoning

KEY = "AIza-secret"


class Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class Post:
    def __init__(self, resp=None, exc=None):
        self.resp, self.exc, self.calls = resp, exc, []

    def __call__(self, url, headers, json, timeout):
        self.calls.append((url, headers, json))
        if self.exc:
            raise self.exc
        return self.resp


def ok(*parts):
    return Resp(200, {"candidates": [{"content": {"parts": list(parts)}}]})


def test_gemini_request_shape_and_key_in_header_only():
    post = Post(ok({"text": "thinking...", "thought": True}, {"text": '{"a": 1}'}))
    reply = GeminiLLM(KEY, "gemini-2.5-flash", post=post).query("sys", "user")
    assert reply == '{"a": 1}'
    url, headers, body = post.calls[0]
    assert KEY not in url and headers["x-goog-api-key"] == KEY
    assert url.endswith("models/gemini-2.5-flash:generateContent")
    assert body["systemInstruction"]["parts"][0]["text"] == "sys"
    assert body["contents"][0]["parts"][0]["text"] == "user"
    assert body["generationConfig"]["responseMimeType"] == "application/json"


def test_gemini_errors_return_empty_and_explain(capsys):
    bad_key = Post(Resp(403, {"error": {"message": "API key not valid"}}))
    assert GeminiLLM(KEY, "m", post=bad_key).query("s", "u") == ""
    out = capsys.readouterr().out
    assert "API key not valid" in out and "GEMINI_API_KEY" in out and KEY not in out

    down = Post(exc=requests.ConnectionError(f"boom {KEY}"))
    assert GeminiLLM(KEY, "m", post=down).query("s", "u") == ""
    assert KEY not in capsys.readouterr().out

    blocked = Post(Resp(200, {"candidates": []}))
    assert GeminiLLM(KEY, "m", post=blocked).query("s", "u") == ""


def test_extract_json_variants():
    assert extract_json('{"a": 1}') == {"a": 1}
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('Here you go: {"a": {"b": "x}y"}} hope it helps') == {"a": {"b": "x}y"}}
    assert extract_json('<think>{not json}</think>{"ok": true}') == {"ok": True}
    assert extract_json("no json here") is None
    assert extract_json("[1, 2]") is None


def test_strip_reasoning():
    assert strip_reasoning("<think>\nplan\n</think>\nAnswer") == "Answer"


def test_local_llm_posts_lm_studio_payload_and_strips_reasoning():
    post = Post(Resp(200, {"output": [{"type": "message", "content": "<think>hmm</think>Hello"}]}))
    reply = LocalLLM("http://lm/api/v1/chat", "qwen", post=post).query("sys", "user", timeout=5)
    assert reply == "Hello"
    url, _, body = post.calls[0]
    assert url == "http://lm/api/v1/chat"
    assert body == {"model": "qwen", "system_prompt": "sys", "input": "user"}


def test_local_llm_returns_empty_when_unreachable(capsys):
    down = Post(exc=requests.ConnectionError("refused"))
    assert LocalLLM("http://lm", "qwen", post=down).query("s", "u") == ""
    assert "refused" in capsys.readouterr().out


def test_job_evaluator_uses_injected_llm_client():
    from engine.evaluator import JobEvaluator

    class Fake:
        name = "fake"

        def query(self, system_prompt, user_input, timeout=30):
            return '```json\n{"match": true, "confidence": 80, "reason": "fits"}\n```'

    result = JobEvaluator({}, None, Fake()).evaluate("Dev", "Acme", "Python", "dev", "Any")
    assert result == {"match": True, "confidence": 80, "reason": "fits"}


def lm_studio(output):
    return LocalLLM("http://localhost:1234/api/v1/chat", "m", post=Post(Resp(200, {"output": output})))


def test_local_reasoning_items_never_reach_the_answer():
    reply = [
        {"type": "reasoning", "content": "The user wants me to sound eager..."},
        {"type": "message", "content": "I build Python tools."},
    ]
    assert lm_studio(reply).query("s", "u") == "I build Python tools."
    assert (
        lm_studio([{"type": "thinking", "text": "hmm"}, {"text": "ok", "thought": False}]).query("s", "u")
        == "ok"
    )


def test_local_think_tags_inside_a_message_are_stripped():
    reply = [{"type": "message", "content": "<think>plan the answer</think>I build Python tools."}]
    assert lm_studio(reply).query("s", "u") == "I build Python tools."


def test_local_reply_that_is_only_reasoning_is_empty():
    assert lm_studio([{"type": "reasoning", "content": "Let me think."}]).query("s", "u") == ""
    assert lm_studio([{"text": "Let me think.", "thought": True}]).query("s", "u") == ""


def test_gemini_reply_that_is_only_thought_is_empty():
    post = Post(ok({"text": "thinking...", "thought": True}))
    assert GeminiLLM(KEY, "m", post=post).query("s", "u") == ""


class SequencePost:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    def __call__(self, url, headers, json, timeout):
        self.calls += 1
        return self._responses.pop(0)


def test_gemini_retries_503_and_429_and_not_404(capsys):
    waits: list[float] = []
    flaky = SequencePost([Resp(503, {}), Resp(503, {}), ok({"text": '{"ok": true}'})])
    reply = GeminiLLM(KEY, "m", post=flaky, sleep=waits.append).query("s", "u")
    out = capsys.readouterr().out
    assert reply == '{"ok": true}'
    assert flaky.calls == 3 and waits == [5, 15]
    assert "[Gemini] HTTP 503, retrying in 5s (attempt 2 of 3)" in out
    assert "[Gemini] HTTP 503, retrying in 15s (attempt 3 of 3)" in out

    waits.clear()
    always_503 = SequencePost([Resp(503, {"error": {"message": "overloaded"}})] * 3)
    assert GeminiLLM(KEY, "m", post=always_503, sleep=waits.append).query("s", "u") == ""
    assert always_503.calls == 3 and waits == [5, 15]

    waits.clear()
    rate_limited = SequencePost([Resp(429, {}), ok({"text": "ok"})])
    assert GeminiLLM(KEY, "m", post=rate_limited, sleep=waits.append).query("s", "u") == "ok"
    assert rate_limited.calls == 2 and waits == [5]

    waits.clear()
    missing = SequencePost([Resp(404, {"error": {"message": "not found"}})])
    assert GeminiLLM(KEY, "m", post=missing, sleep=waits.append).query("s", "u") == ""
    assert missing.calls == 1 and waits == []
