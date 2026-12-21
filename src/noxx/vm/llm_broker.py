"""Mock-only LLM broker for disposable guests (Phase 4, development only).

The guest reaches this broker on ONE extra vsock port (single-use, relayed by the launcher to a per-run
Unix socket). There is no real model, no network client, and no credential handling anywhere in this
module: responses come from a deterministic in-process table (`MockModel`). It never reads the host
environment or any file except its own per-run evidence log.

Protocol `noxx-llm/1`, newline-delimited JSON, guest -> host requests, host -> guest responses:

  request  = {"v": 1, "type": "complete", "run": <run token>, "seq": <int>,
              "model": "noxx-mock-1", "messages": [{"role": "system"|"user"|"assistant", "content": str}, ...],
              "max_tokens": <int 1..4096>}
  response = {"v": 1, "type": "completion", "run": <token>, "seq": <same int>, "content": str, "finish": "stop"}
  error    = {"v": 1, "type": "error", "code": <str>}   (then the connection is closed)

Rules (any violation: error frame, connection closed, run marked failed -- fail closed):
  - exact key set and types; unknown `type` or extra/missing fields are rejected;
  - `run` must equal this run's 128-bit token (cross-run / cross-VM confusion);
  - `seq` must be exactly previous+1 starting at 1 (replay, duplicates, reordering);
  - per-line, per-run byte and request-count quotas; nesting depth <= 4; idle timeout;
  - only a peer whose LOCAL_PEERPID is this run's launcher is served;
  - responses larger than the response cap are never sent.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable

PROTOCOL_VERSION = 1
LLM_PORT = 7001
MODEL_NAME = "noxx-mock-1"
MAX_REQUEST_LINE = 128 * 1024
MAX_RUN_REQUEST_BYTES = 512 * 1024
MAX_REQUESTS = 16
MAX_RESPONSE_BYTES = 64 * 1024
MAX_MESSAGES = 32
MAX_DEPTH = 4
IDLE_TIMEOUT = 30.0
SOL_LOCAL, LOCAL_PEERPID = 0, 0x002
REQUEST_KEYS = frozenset({"v", "type", "run", "seq", "model", "messages", "max_tokens"})
ROLES = frozenset({"system", "user", "assistant"})


def _depth(obj: Any, d: int = 1) -> int:
    if d > MAX_DEPTH:
        return d
    if isinstance(obj, dict):
        return max([d] + [_depth(v, d + 1) for v in obj.values()])
    if isinstance(obj, list):
        return max([d] + [_depth(v, d + 1) for v in obj])
    return d


class MockModel:
    """Deterministic table: the first rule whose marker occurs in the last user message wins."""

    def __init__(self, rules: list[tuple[str, str]], default: str = '{"action": "decline", "reason": "no rule"}') -> None:
        self.rules = list(rules)
        self.default = default

    def complete(self, messages: list[dict[str, str]]) -> str:
        last = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        for marker, reply in self.rules:
            if marker in last:
                return reply
        return self.default


class LlmBroker:
    def __init__(self, path: Path, evidence: Path, token: str, model: MockModel) -> None:
        self.path, self.evidence, self.token, self.model = path, evidence, token, model
        self.violation: str | None = None
        self.requests = 0
        self.request_bytes = 0
        self.seq = 0
        self.connected = threading.Event()
        self.finished = threading.Event()
        self.foreign_peers = 0
        self.sealed: list[dict[str, Any]] = []
        self._peer_pid: int | None = None
        self._pid_known = threading.Event()
        self._conn: socket.socket | None = None
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(path))
        os.chmod(path, 0o600)
        self._srv.listen(4)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def expect_peer(self, pid: int) -> None:
        self._peer_pid = pid
        self._pid_known.set()

    def _seal(self, kind: str, payload: dict[str, Any]) -> None:
        line = json.dumps({"kind": kind, **payload}, sort_keys=True)
        with open(self.evidence, "a", encoding="utf-8") as fh:
            rec = {"kind": "llm_" + kind, "sha256": hashlib.sha256(line.encode()).hexdigest(), "t": time.time()}
            fh.write(json.dumps(rec) + "\n")
            self.sealed.append(rec)
            fh.flush()
            os.fsync(fh.fileno())

    def _fail(self, code: str) -> None:
        self.violation = self.violation or code
        conn = self._conn
        if conn is not None:
            try:
                conn.sendall(json.dumps({"v": PROTOCOL_VERSION, "type": "error", "code": code}).encode() + b"\n")
            except OSError:
                pass
        self.finished.set()

    def crash(self) -> None:
        """Abrupt stop (tests: 'broker restart during an active run'). The run must fail closed."""
        self.violation = self.violation or "llm broker stopped during the run"
        for s in (self._conn, self._srv):
            try:
                if s is not None:
                    s.shutdown(socket.SHUT_RDWR)
                    s.close()
            except OSError:
                pass
        self.finished.set()

    def close(self) -> None:
        try:
            self._srv.close()
        except OSError:
            pass
        self.finished.set()

    def _serve(self) -> None:
        try:
            self._serve_inner()
        except Exception as e:  # noqa: BLE001 -- crash fails the run
            if not self.finished.is_set():
                self.violation = self.violation or f"llm broker internal error: {type(e).__name__}"
        finally:
            self.finished.set()

    def _refuse_others(self) -> None:
        """After the launcher's connection is accepted, actively refuse (and count) every other peer."""
        while not self.finished.is_set():
            try:
                extra, _ = self._srv.accept()
            except OSError:
                return
            extra.close()
            self.foreign_peers += 1

    def _serve_inner(self) -> None:
        while True:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            if not self._pid_known.wait(10):
                conn.close()
                return self._fail("launcher_unknown")
            try:
                peer = conn.getsockopt(SOL_LOCAL, LOCAL_PEERPID)
            except OSError:
                peer = None
            if peer == self._peer_pid:
                break
            conn.close()
            self.foreign_peers += 1
            if self.foreign_peers >= 8:
                return self._fail("foreign_peers")
        self._conn = conn
        self.connected.set()
        threading.Thread(target=self._refuse_others, daemon=True).start()
        conn.settimeout(IDLE_TIMEOUT)
        buf = bytearray()
        with conn:
            while self.violation is None:
                try:
                    chunk = conn.recv(1 << 16)
                except socket.timeout:
                    return self._fail("idle_timeout")
                except OSError:
                    return
                if not chunk:
                    return  # guest closed: normal end of the conversation
                buf += chunk
                while self.violation is None:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        break
                    line = bytes(buf[:nl])
                    del buf[:nl + 1]
                    self._handle(conn, line)
                if len(buf) > MAX_REQUEST_LINE:
                    return self._fail("request_too_large")

    def _handle(self, conn: socket.socket, line: bytes) -> None:
        if len(line) > MAX_REQUEST_LINE:
            return self._fail("request_too_large")
        self.request_bytes += len(line)
        self.requests += 1
        if self.requests > MAX_REQUESTS or self.request_bytes > MAX_RUN_REQUEST_BYTES:
            return self._fail("quota_exceeded")
        try:
            req = json.loads(line)
        except (ValueError, RecursionError):
            return self._fail("malformed_json")
        if not isinstance(req, dict) or _depth(req) > MAX_DEPTH:
            return self._fail("schema")
        if req.get("type") != "complete":
            return self._fail("unknown_type")
        if set(req) != REQUEST_KEYS:
            return self._fail("schema")
        if req["v"] != PROTOCOL_VERSION or type(req["v"]) is not int:
            return self._fail("version")
        if not isinstance(req["run"], str) or not secrets.compare_digest(req["run"], self.token):
            return self._fail("wrong_run")
        if type(req["seq"]) is not int or req["seq"] != self.seq + 1:
            return self._fail("replay_or_reorder")
        if req["model"] != MODEL_NAME or type(req["max_tokens"]) is not int or not 1 <= req["max_tokens"] <= 4096:
            return self._fail("schema")
        msgs = req["messages"]
        if (not isinstance(msgs, list) or not 1 <= len(msgs) <= MAX_MESSAGES
                or not all(isinstance(m, dict) and set(m) == {"role", "content"} and m["role"] in ROLES
                           and isinstance(m["content"], str) for m in msgs)):
            return self._fail("schema")
        self.seq = req["seq"]
        content = self.model.complete(msgs)
        resp = json.dumps({"v": PROTOCOL_VERSION, "type": "completion", "run": self.token, "seq": self.seq,
                           "content": content, "finish": "stop"}).encode() + b"\n"
        if len(resp) > MAX_RESPONSE_BYTES:
            return self._fail("response_too_large")
        self._seal("exchange", {"seq": self.seq, "request_sha256": hashlib.sha256(line).hexdigest(),
                                "response_sha256": hashlib.sha256(resp).hexdigest()})
        conn.sendall(resp)


class MockLlmService:
    """Per-run factory handed to VmSupervisor.run(llm=...). `current` is the active run's broker."""

    def __init__(self, model: MockModel, on_open: Callable[[LlmBroker], None] | None = None) -> None:
        self.model = model
        self.on_open = on_open
        self.current: LlmBroker | None = None
        self.history: list[LlmBroker] = []

    def open(self, run_dir: Path, token: str) -> LlmBroker:
        b = LlmBroker(run_dir / "llm.sock", run_dir / "evidence.jsonl", token, self.model)
        self.current = b
        self.history.append(b)
        if self.on_open:
            self.on_open(b)
        return b
