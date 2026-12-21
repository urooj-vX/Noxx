"""In-process fake model provider for provider-broker tests (never touches the network).

`FakeUpstream(script)` implements the broker's Upstream interface. `script` is a list of callables, one per
expected upstream request: fn(request_json) -> FakeReply. Requests (with headers) are recorded so tests
can assert what the broker actually sent (pinned model, clamped max_tokens, injected credential).
"""
from __future__ import annotations

import dataclasses
import json
import threading
import time
from typing import Any, Callable, Iterator


@dataclasses.dataclass
class FakeReply:
    status: int = 200
    content_type: str = "text/event-stream"
    chunks: list[bytes] = dataclasses.field(default_factory=list)
    delay: float = 0.0              # before each chunk
    raise_after: int | None = None  # raise OSError after this many chunks (stream failure)
    rate_headers: dict = dataclasses.field(default_factory=dict)


class _Resp:
    def __init__(self, reply: FakeReply, closed: threading.Event) -> None:
        self.status, self.content_type, self._r, self._closed = reply.status, reply.content_type, reply, closed
        self.rate_headers = dict(reply.rate_headers)

    def chunks(self) -> Iterator[bytes]:
        for i, c in enumerate(self._r.chunks):
            if self._r.raise_after is not None and i >= self._r.raise_after:
                raise OSError("fake stream reset")
            if self._r.delay:
                end = time.monotonic() + self._r.delay
                while time.monotonic() < end:
                    if self._closed.is_set():
                        raise OSError("closed")
                    time.sleep(0.01)
            yield c

    def close(self) -> None:
        self._closed.set()


class FakeUpstream:
    def __init__(self, script: list[Callable[[dict[str, Any]], FakeReply]] | None = None,
                 default: Callable[[dict[str, Any]], FakeReply] | None = None) -> None:
        self.script = list(script or [])
        self.default = default
        self.requests: list[dict[str, Any]] = []
        self.times: list[float] = []
        self.closed: list[threading.Event] = []

    def post(self, path: str, headers: dict[str, str], body: bytes, *, timeout: float) -> _Resp:
        req = json.loads(body)
        self.requests.append({"path": path, "headers": dict(headers), "body": req})
        self.times.append(time.monotonic())
        i = len(self.requests) - 1
        fn = self.script[i] if i < len(self.script) else self.default
        if fn is None:
            raise AssertionError(f"unexpected upstream request #{i + 1}")
        ev = threading.Event()
        self.closed.append(ev)
        return _Resp(fn(req), ev)


def sse(*events: dict[str, Any], done: bool = True) -> list[bytes]:
    out = [b"data: " + json.dumps(e).encode() + b"\n\n" for e in events]
    if done:
        out.append(b"data: [DONE]\n\n")
    return out


def chat_text(model: str, text: str, *, prompt_tokens: int = 100, completion_tokens: int = 5,
              stream: bool = True) -> FakeReply:
    """A Chat Completions answer with plain assistant text (SSE when stream, else one JSON body)."""
    if not stream:
        body = {"id": "fake-1", "object": "chat.completion", "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                          "total_tokens": prompt_tokens + completion_tokens}}
        return FakeReply(content_type="application/json", chunks=[json.dumps(body).encode()])
    base = {"id": "fake-1", "object": "chat.completion.chunk", "model": model}
    return FakeReply(chunks=sse(
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {**base, "choices": [], "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                                          "total_tokens": prompt_tokens + completion_tokens}}))


def chat_tool_call(model: str, name: str, arguments: dict[str, Any], *, call_id: str = "call_1",
                   prompt_tokens: int = 200, completion_tokens: int = 20) -> FakeReply:
    base = {"id": "fake-tc", "object": "chat.completion.chunk", "model": model}
    return FakeReply(chunks=sse(
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": None, "tool_calls": [
            {"index": 0, "id": call_id, "type": "function",
             "function": {"name": name, "arguments": json.dumps(arguments)}}]}, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        {**base, "choices": [], "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                                          "total_tokens": prompt_tokens + completion_tokens}}))
