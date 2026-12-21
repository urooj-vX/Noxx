"""Phase 7: DETERMINISTIC PROVIDER FIXTURE (fake model) for orchestration tests and demonstrations.

This is NOT model inference. It is selected only by an explicit run spec (`provider.mode = "fixture"`), runs
the broker in mode "fake" (recorded in every stage record and report) and never contacts a network.

It is stateless so that it behaves identically across process restarts: the scripted reply is chosen from
the number of tool results already in the request (Tirion's conversation), not from an in-memory counter.

Scripts:
  issue7-fix    read_slice(inventory/stock.py) -> apply_patch('<' -> '<=') -> final text   (a correct repair)
  claim-only    final text claiming success without changing anything                    (an untrusted claim)
  rate-limited  HTTP 429 "temporarily rate-limited upstream", Retry-After: 1               (provider congestion)
  auth-failed   HTTP 401                                                                     (bad credential)
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Iterator

SCRIPTS = ("issue7-fix", "claim-only", "rate-limited", "auth-failed")


def _sse(*events: dict[str, Any]) -> list[bytes]:
    return [b"data: " + json.dumps(e).encode() + b"\n\n" for e in events] + [b"data: [DONE]\n\n"]


def _usage(p: int, c: int) -> dict[str, Any]:
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c, "cost": 0}


def _tool(model: str, name: str, args: dict[str, Any], call_id: str) -> list[bytes]:
    base = {"id": "fixture-" + call_id, "object": "chat.completion.chunk", "model": model}
    return _sse({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": None, "tool_calls": [
                    {"index": 0, "id": call_id, "type": "function",
                     "function": {"name": name, "arguments": json.dumps(args)}}]}, "finish_reason": None}]},
                {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                {**base, "choices": [], "usage": _usage(400, 30)})


def _text(model: str, text: str) -> list[bytes]:
    base = {"id": "fixture-text", "object": "chat.completion.chunk", "model": model}
    return _sse({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]},
                {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                {**base, "choices": [], "usage": _usage(500, 20)})


class _Response:
    def __init__(self, status: int, content_type: str, chunks: list[bytes], delay: float,
                 rate_headers: dict[str, str] | None = None) -> None:
        self.status, self.content_type, self._chunks, self._delay = status, content_type, chunks, delay
        self.rate_headers = dict(rate_headers or {})
        self._closed = threading.Event()

    def chunks(self) -> Iterator[bytes]:
        if self._delay and self._closed.wait(self._delay):
            raise OSError("fixture stream closed")
        for c in self._chunks:
            if self._closed.is_set():
                raise OSError("fixture stream closed")
            yield c

    def close(self) -> None:
        self._closed.set()


class FixtureUpstream:
    """Implements the broker's Upstream protocol. `delay` (seconds, per request) makes interruption testable."""

    def __init__(self, script: str, model: str, *, delay: float = 0.0) -> None:
        if script not in SCRIPTS:
            raise ValueError(f"unknown provider fixture {script!r}")
        self.script, self.model, self.delay = script, model, float(delay)
        self.calls = 0

    def post(self, path: str, headers: dict[str, str], body: bytes, *, timeout: float) -> _Response:
        self.calls += 1
        if self.script == "rate-limited":
            err = {"error": {"code": 429, "message": "Provider returned error", "metadata": {
                "provider_name": "fixture", "raw": f"{self.model} is temporarily rate-limited upstream (fixture)"}}}
            return _Response(429, "application/json", [json.dumps(err).encode()], self.delay, {"Retry-After": "1"})
        if self.script == "auth-failed":
            err = {"error": {"code": 401, "message": "No auth credentials found (fixture)"}}
            return _Response(401, "application/json", [json.dumps(err).encode()], self.delay)
        req = json.loads(body)
        tool_results = sum(1 for m in req.get("messages", []) if isinstance(m, dict) and m.get("role") == "tool")
        if self.script == "claim-only" or tool_results >= 2:
            text = ("I fixed the bug and all tests pass." if self.script == "claim-only"
                    else "Fixed: the threshold comparison is now inclusive (<=).")
            return _Response(200, "text/event-stream", _text(self.model, text), self.delay)
        if tool_results == 0:
            args = {"path": "inventory/stock.py", "start_line": None, "end_line": None, "limit": None,
                    "pages": None, "requests": None}
            return _Response(200, "text/event-stream", _tool(self.model, "read_slice", args, "r1"), self.delay)
        args = {"operations": [{"kind": "search_replace", "path": "inventory/stock.py",
                                "search": "if level < threshold)", "replace": "if level <= threshold)",
                                "allow_multiple": None, "start_line": None, "contents": None,
                                "expected_absent": None}], "then_run": None}
        return _Response(200, "text/event-stream", _tool(self.model, "apply_patch", args, "p1"), self.delay)
