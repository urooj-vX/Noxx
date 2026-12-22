"""Restricted host-side model-provider broker for disposable guests (Phase 6).

The guest never holds a provider credential and has no network interface. Its only path to a model is
ONE extra vsock port (single-use, relayed by the launcher to a per-run Unix socket, peer-checked here).
A guest-side relay (vm/guest/provider_relay.py) turns the agent's loopback HTTP requests into frames on
that channel. This broker:

  * accepts exactly the request shape of ONE configured wire API (OpenAI Chat Completions) on ONE path,
  * validates the JSON body against a strict allowlist (no hosted tools, plugins, web search, URL-bearing
    content parts, fallback model lists or provider overrides), pins the model, clamps max_tokens,
  * enforces per-run request / byte / token budgets, a minimum request interval, a host-wide daily quota,
    timeouts and cancellation, and fails closed on any protocol violation,
  * adds the credential itself (read from an owner-only file at the moment of use, never logged),
  * sends the request only to the profile's fixed HTTPS host (TLS-verified, public addresses only),
  * streams the response back within size and idle limits, checks the served model, and accounts usage.

It is NOT a proxy: the guest chooses neither host, scheme, port, headers nor credentials, only a path from
a one-element allowlist and a validated body. Nothing here executes commands.

Protocol `noxx-provider/1` (newline-delimited JSON on the vsock channel):
  guest -> host  {"v":1,"type":"request","run":<token>,"seq":<n>,"method":"POST","path":"/chat/completions",
                  "body_b64":<base64>}
  host -> guest  {"v":1,"type":"head","seq":n,"status":<int>,"content_type":<str>}
                 {"v":1,"type":"data","seq":n,"b64":<base64>} ...   (bounded)
                 {"v":1,"type":"end","seq":n}
                 {"v":1,"type":"error","seq":n,"code":<str>}      (then the channel is closed: run fails)
One request at a time; `seq` must be previous+1 from 1; `run` must equal this run's token.
"""
from __future__ import annotations

import base64
import binascii
import dataclasses
import datetime
import fcntl
import hashlib
import http.client
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import ssl
import stat
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

from ..credentials import CredentialError, read_secret

PROTOCOL_VERSION = 1
PROVIDER_PORT = 7002
SOL_LOCAL, LOCAL_PEERPID = 0, 0x002
MAX_DEPTH = 64
FRAME_CHUNK = 48 * 1024
REQUEST_FRAME_KEYS = frozenset({"v", "type", "run", "seq", "method", "path", "body_b64"})

# ---- Chat Completions body allowlist -------------------------------------------------------------------
CHAT_TOP_KEYS = frozenset({
    "model", "messages", "tools", "tool_choice", "stream", "stream_options", "max_tokens", "max_completion_tokens",
    "temperature", "top_p", "parallel_tool_calls", "reasoning", "reasoning_effort", "response_format", "stop",
    "seed", "frequency_penalty", "presence_penalty", "n",
})
# Explicitly refused (documented OpenRouter/OpenAI features that would widen the boundary).
CHAT_FORBIDDEN_KEYS = frozenset({
    "models", "route", "provider", "plugins", "transforms", "web_search_options", "prediction", "user",
    "metadata", "store", "audio", "modalities", "logit_bias", "service_tier", "safety_identifier", "usage",
})
MESSAGE_KEYS = frozenset({"role", "content", "name", "tool_calls", "tool_call_id", "reasoning", "reasoning_content",
                          "reasoning_details", "refusal"})
ROLES = frozenset({"system", "developer", "user", "assistant", "tool"})


class ProviderError(RuntimeError):
    """Configuration, credential or upstream failure. Never falls back to another provider or a mock."""


class Denied(Exception):
    """A guest request that breaks policy. The run fails closed with this code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclasses.dataclass(frozen=True)
class ProviderProfile:
    name: str
    host: str                    # fixed upstream host; HTTPS 443 only
    base_path: str               # e.g. "/api/v1"
    model: str                   # the ONE model this run may use
    key_file: Path | None        # owner-only (0600) file holding the API key; read at use time
    key_pattern: str = r"^[A-Za-z0-9_\-]{20,256}$"
    paths: tuple[str, ...] = ("/chat/completions",)
    require_free_model: bool = False   # refuse any model id that is not an explicit ':free' variant
    extra_body: tuple[tuple[str, Any], ...] = ()       # fields the BROKER sets (never the guest)
    extra_headers: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", self.host):
            raise ProviderError("provider host must be a plain DNS name")
        if not re.fullmatch(r"(/[A-Za-z0-9._-]+)+", self.base_path) or not self.paths:
            raise ProviderError("bad provider base path")
        if not re.fullmatch(r"[A-Za-z0-9._/:-]{1,128}", self.model) or self.model.startswith("~"):
            raise ProviderError("model must be a fixed id (aliases such as '~…-latest' are refused)")
        if self.require_free_model and not self.model.endswith(":free"):
            raise ProviderError("this profile only allows explicit ':free' model variants")


def openrouter_free(model: str, key_file: Path | None) -> ProviderProfile:
    """OpenRouter, Chat Completions, one explicit ':free' model, provider fallbacks disabled.

    No `models` fallback array is ever sent (the broker refuses it from the guest), so a request cannot be
    re-routed to a paid model; with a $0-credit account a paid model would be refused (402) regardless.
    """
    return ProviderProfile(
        name="openrouter", host="openrouter.ai", base_path="/api/v1", model=model, key_file=key_file,
        key_pattern=r"^sk-or-v1-[0-9a-f]{64}$", require_free_model=True,
        extra_body=(("provider", {"allow_fallbacks": False}),),
        extra_headers=(("X-Title", "Noxx"),),
    )


def gemini_free(model: str, key_file: Path | None) -> ProviderProfile:
    """Google Gemini API, free tier, through its OpenAI-compatible Chat Completions endpoint (Phase 8.1: prepared,
    NOT yet exercised: no request has been sent).

    Google has no ':free' model suffix. The tier is free only while the key's Cloud project has NO billing account
    linked, which no API call can prove, so the stage refuses this mode unless the plan records the operator's
    explicit confirmation. Free-tier prompts may be used by Google to improve its products (data handling differs
    from OpenRouter). Nothing is added to the request body: the endpoint rejects unknown fields.
    """
    if not re.fullmatch(r"gemini-[a-z0-9.-]{1,60}", model or "") or "latest" in model:
        raise ProviderError("gemini profile needs one fixed 'gemini-…' model id (no '-latest' alias)")
    return ProviderProfile(
        name="gemini", host="generativelanguage.googleapis.com", base_path="/v1beta/openai", model=model,
        # Two key formats: the classic API key (AIza + 35) and Google's newer auth key, a two-letter prefix and a
        # dot. Neither allows a character that could break out of the Authorization header.
        key_file=key_file, key_pattern=r"^(?:AIza[0-9A-Za-z_\-]{35}|[A-Za-z]{2}\.[0-9A-Za-z_\-]{30,200})$")


@dataclasses.dataclass(frozen=True)
class Budget:
    max_requests: int = 30
    max_input_tokens: int = 200_000
    max_output_tokens: int = 20_000
    max_tokens_per_request: int = 8_192
    max_request_bytes: int = 2 * 1024 * 1024
    max_response_bytes: int = 8 * 1024 * 1024       # per request
    max_run_response_bytes: int = 32 * 1024 * 1024
    max_error_body_bytes: int = 64 * 1024
    request_timeout: float = 240.0                  # whole request, connect to last byte
    idle_timeout: float = 90.0                      # between upstream bytes
    channel_idle_timeout: float = 900.0             # guest silent on the channel
    min_interval: float = 3.2                       # stay under 20 requests/minute
    max_seconds: float = 1200.0                     # whole run
    max_consecutive_rate_limited: int = 3           # 429s in a row end the run instead of burning the budget
    max_retry_after: float = 60.0                   # longest provider Retry-After the broker will honour

    def __post_init__(self) -> None:
        if min(self.max_requests, self.max_input_tokens, self.max_output_tokens, self.max_tokens_per_request) < 1:
            raise ProviderError("budgets must be positive")


def estimate_tokens(n_bytes: int) -> int:
    """Conservative pre-flight input estimate (UTF-8 bytes / 3, rounded up)."""
    return math.ceil(n_bytes / 3)


# ---- daily quota (host-wide, survives restarts) --------------------------------------------------------
class DailyQuota:
    """Counts upstream requests per UTC day in an owner-only file under an owner-only directory (flock)."""

    def __init__(self, path: Path, limit: int, *, clock: Callable[[], float] = time.time) -> None:
        self.path, self.limit, self.clock = path, limit, clock

    def _today(self) -> str:
        return datetime.datetime.fromtimestamp(self.clock(), datetime.timezone.utc).strftime("%Y-%m-%d")

    def _open(self) -> int:
        d = self.path.parent
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = os.lstat(d)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ProviderError("quota directory must be an owner-only (0700) directory")
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            os.close(fd)
            raise ProviderError("quota file must be an owner-only regular file")
        return fd

    def _rw(self, mutate: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        fd = self._open()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            raw = os.pread(fd, 4096, 0)
            try:
                rec = json.loads(raw) if raw else {}
            except ValueError as e:
                raise ProviderError("quota file is corrupt; refusing (fail closed)") from e
            if not isinstance(rec, dict) or rec.get("date") != self._today():
                rec = {"date": self._today(), "used": 0}
            if type(rec.get("used")) is not int or rec["used"] < 0:
                raise ProviderError("quota file is corrupt; refusing (fail closed)")
            mutate(rec)
            data = json.dumps(rec).encode()
            os.ftruncate(fd, 0)
            os.pwrite(fd, data, 0)
            os.fsync(fd)
            return rec
        finally:
            os.close(fd)

    def reserve(self) -> int:
        def m(rec: dict[str, Any]) -> None:
            if rec["used"] >= self.limit:
                raise Denied("daily_quota_exhausted")
            rec["used"] += 1
        return self._rw(m)["used"]

    def used(self) -> int:
        return self._rw(lambda rec: None)["used"]


# ---- upstream transport -------------------------------------------------------------------------------
RATE_HEADERS = ("Retry-After", "X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset")
_SECRETISH = re.compile(r"(sk-[A-Za-z0-9_-]{8,}|Bearer\s+\S+|[A-Za-z0-9_-]{32,})")


def error_summary(body: bytes) -> dict[str, Any]:
    """Bounded, sanitized summary of a provider error body (code and message only; token-like runs removed)."""
    try:
        e = json.loads(body[:4096].decode("utf-8", "replace")).get("error")
    except (ValueError, AttributeError):
        e = None
    if not isinstance(e, dict):
        return {"code": None, "message": None, "parsed": False}

    def clean(v: Any, n: int) -> str | None:
        if v is None:
            return None
        t = _SECRETISH.sub("[redacted]", re.sub(r"[^\x20-\x7e]", " ", str(v)))
        return t[:n]
    meta = e.get("metadata") if isinstance(e.get("metadata"), dict) else {}
    return {"code": clean(e.get("code"), 20), "message": clean(e.get("message"), 300),
            "provider_name": clean(meta.get("provider_name"), 60), "raw": clean(meta.get("raw"), 300), "parsed": True}


class UpstreamResponse(Protocol):
    status: int
    content_type: str

    def chunks(self) -> Iterator[bytes]: ...
    def close(self) -> None: ...


class Upstream(Protocol):
    def post(self, path: str, headers: dict[str, str], body: bytes, *, timeout: float) -> UpstreamResponse: ...


class _HttpsResponse:
    def __init__(self, conn: http.client.HTTPSConnection, resp: http.client.HTTPResponse) -> None:
        self._conn, self._resp = conn, resp
        self.status = resp.status
        self.content_type = (resp.getheader("Content-Type") or "application/octet-stream")[:100]
        self.rate_headers = {k: v for k in RATE_HEADERS
                             if (v := re.sub(r"[^0-9.]", "", resp.getheader(k) or "")[:20])}

    def chunks(self) -> Iterator[bytes]:
        while True:
            b = self._resp.read1(65536)
            if not b:
                return
            yield b

    def close(self) -> None:
        try:
            self._conn.close()
        except OSError:
            pass


class HttpsUpstream:
    """POSTs to https://<host><path> only. DNS answers must all be public unicast addresses; TLS verified."""

    def __init__(self, host: str, *, resolver: Callable[..., list] = socket.getaddrinfo) -> None:
        self.host, self.resolver = host, resolver
        self.ctx = ssl.create_default_context()
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        self.active: _HttpsResponse | None = None

    def _address(self) -> str:
        infos = self.resolver(self.host, 443, type=socket.SOCK_STREAM)
        addrs = sorted({i[4][0] for i in infos})
        if not addrs:
            raise ProviderError("provider host did not resolve")
        for a in addrs:
            ip = ipaddress.ip_address(a.split("%")[0])
            if not ip.is_global or ip.is_multicast:
                raise ProviderError("provider host resolved to a non-public address; refusing")
        return addrs[0]

    def post(self, path: str, headers: dict[str, str], body: bytes, *, timeout: float) -> UpstreamResponse:
        addr = self._address()
        host, ctx = self.host, self.ctx

        class _Conn(http.client.HTTPSConnection):
            def connect(self) -> None:  # connect to the vetted address, verify TLS for the fixed host name
                raw = socket.create_connection((addr, 443), timeout=timeout)
                self.sock = ctx.wrap_socket(raw, server_hostname=host)

        conn = _Conn(host, 443, timeout=timeout, context=ctx)
        try:
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException) as e:
            conn.close()
            raise ProviderError(f"provider connection failed: {type(e).__name__}") from None
        self.active = _HttpsResponse(conn, resp)
        return self.active


# ---- request validation ---------------------------------------------------------------------------------
def _depth(obj: Any, d: int = 1) -> int:
    if d > MAX_DEPTH:
        return d
    if isinstance(obj, dict):
        return max([d] + [_depth(v, d + 1) for v in obj.values()])
    if isinstance(obj, list):
        return max([d] + [_depth(v, d + 1) for v in obj])
    return d


def _check_content(content: Any) -> None:
    if content is None or isinstance(content, str):
        return
    if not isinstance(content, list) or len(content) > 256:
        raise Denied("schema_content")
    for part in content:
        # Text parts only: image_url / file / input_audio parts would make the provider fetch or ingest
        # guest-chosen URLs or blobs.
        if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str) \
                or not set(part) <= {"type", "text", "cache_control"}:
            raise Denied("content_part_not_allowed")


def validate_chat_request(body: bytes, profile: ProviderProfile, budget: Budget, *, output_remaining: int) -> tuple[bytes, dict[str, Any]]:
    """Return the request bytes the broker will send, and facts for accounting. Raises Denied."""
    if len(body) > budget.max_request_bytes:
        raise Denied("request_too_large")
    try:
        req = json.loads(body)
    except (ValueError, RecursionError):
        raise Denied("malformed_json") from None
    if not isinstance(req, dict) or _depth(req) > MAX_DEPTH:
        raise Denied("schema")
    keys = set(req)
    if keys & CHAT_FORBIDDEN_KEYS:
        raise Denied("forbidden_field:" + sorted(keys & CHAT_FORBIDDEN_KEYS)[0])
    if not keys <= CHAT_TOP_KEYS:
        raise Denied("unknown_field:" + sorted(keys - CHAT_TOP_KEYS)[0][:40])
    if req.get("model") != profile.model:
        raise Denied("model_not_allowed")
    if req.get("n", 1) != 1:
        raise Denied("schema_n")
    msgs = req.get("messages")
    if not isinstance(msgs, list) or not 1 <= len(msgs) <= 4096:
        raise Denied("schema_messages")
    for m in msgs:
        if not isinstance(m, dict) or m.get("role") not in ROLES or not set(m) <= MESSAGE_KEYS:
            raise Denied("schema_message")
        _check_content(m.get("content"))
        for tc in m.get("tool_calls") or []:
            if (not isinstance(tc, dict) or tc.get("type", "function") != "function"
                    or not isinstance(tc.get("function"), dict)
                    or not isinstance(tc["function"].get("arguments", ""), str)):
                raise Denied("schema_tool_call")
    tools = req.get("tools")
    if tools is not None:
        if not isinstance(tools, list) or len(tools) > 256:
            raise Denied("schema_tools")
        for t in tools:
            # Function tools only (executed by the agent in the guest). Hosted/server tools are refused.
            if (not isinstance(t, dict) or t.get("type") != "function" or not set(t) <= {"type", "function"}
                    or not isinstance(t.get("function"), dict) or not isinstance(t["function"].get("name"), str)
                    or not set(t["function"]) <= {"name", "description", "parameters", "strict"}):
                raise Denied("tool_type_not_allowed")
    tc = req.get("tool_choice")
    if tc is not None and tc not in ("auto", "none", "required") and not (
            isinstance(tc, dict) and tc.get("type") == "function" and set(tc) == {"type", "function"}):
        raise Denied("schema_tool_choice")
    if "stream" in req and type(req["stream"]) is not bool:
        raise Denied("schema_stream")
    so = req.get("stream_options")
    if so is not None and (not isinstance(so, dict) or not set(so) <= {"include_usage"}):
        raise Denied("schema_stream_options")
    r = req.get("reasoning")
    if r is not None and (not isinstance(r, dict) or not set(r) <= {"effort", "max_tokens", "exclude", "enabled"}):
        raise Denied("schema_reasoning")
    rf = req.get("response_format")
    if rf is not None and (not isinstance(rf, dict) or rf.get("type") not in ("text", "json_object", "json_schema")):
        raise Denied("schema_response_format")
    for k in ("max_tokens", "max_completion_tokens"):
        if k in req and (type(req[k]) is not int or req[k] < 1):
            raise Denied("schema_max_tokens")
    if output_remaining < 1:
        raise Denied("output_token_budget_exhausted")
    cap = min(budget.max_tokens_per_request, output_remaining)
    asked = min([req[k] for k in ("max_tokens", "max_completion_tokens") if k in req] or [cap])
    req.pop("max_completion_tokens", None)
    req["max_tokens"] = min(asked, cap)
    if req.get("stream"):
        req["stream_options"] = {"include_usage": True}
    for k, v in profile.extra_body:
        req[k] = v
    out = json.dumps(req, separators=(",", ":"), ensure_ascii=False).encode()
    return out, {"stream": bool(req.get("stream")), "max_tokens": req["max_tokens"]}


# ---- response accounting ----------------------------------------------------------------------------------
def _norm_model(m: str) -> str:
    return m[:-5] if m.endswith(":free") else m


class _Accounting:
    """Incremental SSE / JSON scan of a provider response: served model, usage, mid-stream error."""

    MAX_EVENT = 4 * 1024 * 1024

    def __init__(self, stream: bool, model: str) -> None:
        self.stream, self.model = stream, model
        self.buf = bytearray()
        self.usage: dict[str, int] | None = None
        self.served: set[str] = set()
        self.stream_error = False
        self.cost: float | None = None
        self.reasoning_tokens: int | None = None

    def _event(self, obj: Any) -> None:
        if not isinstance(obj, dict):
            return
        m = obj.get("model")
        if isinstance(m, str) and m:
            self.served.add(m[:128])
        u = obj.get("usage")
        if isinstance(u, dict):
            pt, ct = u.get("prompt_tokens"), u.get("completion_tokens")
            if type(pt) is int and type(ct) is int and pt >= 0 and ct >= 0:
                self.usage = {"prompt_tokens": pt, "completion_tokens": ct}
            c = u.get("cost")
            if isinstance(c, (int, float)) and not isinstance(c, bool):
                self.cost = float(c)
            d = u.get("completion_tokens_details")
            if isinstance(d, dict) and type(d.get("reasoning_tokens")) is int:
                self.reasoning_tokens = d["reasoning_tokens"]
        if "error" in obj:
            self.stream_error = True

    def feed(self, data: bytes) -> None:
        self.buf += data
        if not self.stream:
            if len(self.buf) > self.MAX_EVENT:
                raise Denied("response_too_large")
            return
        while True:
            nl = self.buf.find(b"\n")
            if nl < 0:
                if len(self.buf) > self.MAX_EVENT:
                    raise Denied("response_event_too_large")
                return
            line = bytes(self.buf[:nl]).strip()
            del self.buf[:nl + 1]
            if line.startswith(b"data:"):
                payload = line[5:].strip()
                if payload and payload != b"[DONE]":
                    try:
                        self._event(json.loads(payload))
                    except (ValueError, RecursionError):
                        pass  # forwarded as-is; untrusted data for the agent

    def finish(self) -> None:
        if not self.stream and self.buf:
            try:
                self._event(json.loads(bytes(self.buf)))
            except (ValueError, RecursionError):
                pass

    def model_mismatch(self) -> bool:
        return any(_norm_model(s) != _norm_model(self.model) for s in self.served)


# ---- the per-run broker -----------------------------------------------------------------------------------
class ProviderBroker:
    def __init__(self, path: Path, evidence: Path, token: str, service: "ProviderService") -> None:
        self.path, self.evidence, self.token, self.svc = path, evidence, token, service
        self.profile, self.budget = service.profile, service.budget
        self.violation: str | None = None
        self.requests = 0          # upstream requests actually sent
        self.denied = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.reported_cost = 0.0
        self.cost_reports = 0
        self.reasoning_tokens = 0
        self.response_bytes = 0
        self.statuses: list[int] = []
        self.served_models: set[str] = set()
        self.seq = 0
        self.started = time.monotonic()
        self.last_request = 0.0
        self.not_before = 0.0
        self.consecutive_429 = 0
        self.upstream_errors: list[dict[str, Any]] = []
        self.connected = threading.Event()
        self.finished = threading.Event()
        self.foreign_peers = 0
        self.sealed: list[dict[str, Any]] = []
        self._peer_pid: int | None = None
        self._pid_known = threading.Event()
        self._conn: socket.socket | None = None
        self._active: UpstreamResponse | None = None
        self._lock = threading.Lock()
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(path))
        os.chmod(path, 0o600)
        self._srv.listen(4)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    # -- lifecycle --
    def expect_peer(self, pid: int) -> None:
        self._peer_pid = pid
        self._pid_known.set()

    def summary(self) -> dict[str, Any]:
        return {"mode": self.svc.mode, "provider": self.profile.name, "model": self.profile.model,
                "requests": self.requests, "denied": self.denied, "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens, "reasoning_tokens": self.reasoning_tokens,
                "reported_cost_usd": self.reported_cost, "cost_reports": self.cost_reports, "response_bytes": self.response_bytes,
                "statuses": list(self.statuses), "upstream_errors": list(self.upstream_errors),
                "consecutive_429": self.consecutive_429, "served_models": sorted(self.served_models),
                "violation": self.violation, "connected": self.connected.is_set(),
                "foreign_peers": self.foreign_peers, "sealed_exchanges": len(self.sealed)}

    def cancel(self, why: str = "cancelled") -> None:
        """Abort the active upstream request and the channel (supervisor shutdown, run timeout)."""
        self.violation = self.violation or why
        active = self._active
        if active is not None:
            active.close()
        for s in (self._conn, self._srv):
            try:
                if s is not None:
                    s.shutdown(socket.SHUT_RDWR)
                    s.close()
            except OSError:
                pass
        self.finished.set()

    def close(self) -> None:
        active = self._active
        if active is not None:
            active.close()
        try:
            self._srv.close()
        except OSError:
            pass
        self.finished.set()

    # -- evidence (hashes and counters only: never headers, keys or bodies) --
    def _seal(self, kind: str, payload: dict[str, Any]) -> None:
        line = json.dumps({"kind": kind, **payload}, sort_keys=True)
        rec = {"kind": "provider_" + kind, "sha256": hashlib.sha256(line.encode()).hexdigest(), "t": time.time(),
               **{k: v for k, v in payload.items() if k in ("seq", "status", "prompt_tokens", "completion_tokens", "code")}}
        with open(self.evidence, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self.sealed.append(rec)

    def _send(self, obj: dict[str, Any]) -> None:
        assert self._conn is not None
        self._conn.sendall(json.dumps({"v": PROTOCOL_VERSION, **obj}, sort_keys=True).encode() + b"\n")

    def _fail(self, code: str, seq: int | None = None) -> None:
        self.violation = self.violation or code
        try:
            self._seal("violation", {"code": code, "seq": seq})
        except OSError:
            pass
        if self._conn is not None:
            try:
                self._send({"type": "error", "seq": seq, "code": code})
            except OSError:
                pass
        self.finished.set()

    # -- channel --
    def _serve(self) -> None:
        try:
            self._serve_inner()
        except Exception as e:  # noqa: BLE001 -- any internal failure fails the run
            if not self.finished.is_set():
                self._fail(f"provider broker internal error: {type(e).__name__}")
        finally:
            self.finished.set()

    def _refuse_others(self) -> None:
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
        conn.settimeout(self.budget.channel_idle_timeout)
        max_line = (self.budget.max_request_bytes * 4) // 3 + 4096
        buf = bytearray()
        with conn:
            while self.violation is None:
                try:
                    chunk = conn.recv(1 << 16)
                except socket.timeout:
                    return self._fail("channel_idle_timeout")
                except OSError:
                    return
                if not chunk:
                    return
                buf += chunk
                while self.violation is None:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        break
                    line = bytes(buf[:nl])
                    del buf[:nl + 1]
                    self._handle(line)
                if len(buf) > max_line:
                    return self._fail("request_frame_too_large")

    def _parse_frame(self, line: bytes) -> tuple[int, bytes]:
        try:
            req = json.loads(line)
        except (ValueError, RecursionError):
            raise Denied("malformed_frame") from None
        if not isinstance(req, dict) or req.get("type") != "request" or set(req) != REQUEST_FRAME_KEYS:
            raise Denied("schema_frame")
        if type(req["v"]) is not int or req["v"] != PROTOCOL_VERSION:
            raise Denied("version")
        if not isinstance(req["run"], str) or not secrets.compare_digest(req["run"], self.token):
            raise Denied("wrong_run")
        if type(req["seq"]) is not int or req["seq"] != self.seq + 1:
            raise Denied("replay_or_reorder")
        if req["method"] != "POST":
            raise Denied("method_not_allowed")
        if req["path"] not in self.profile.paths:
            raise Denied("path_not_allowed")
        try:
            body = base64.b64decode(req["body_b64"], validate=True) if isinstance(req["body_b64"], str) else None
        except (ValueError, binascii.Error):
            body = None
        if body is None:
            raise Denied("schema_frame")
        return req["seq"], body

    def _handle(self, line: bytes) -> None:
        seq = None
        try:
            seq, body = self._parse_frame(line)
            self.seq = seq
            if time.monotonic() - self.started > self.budget.max_seconds:
                raise Denied("run_time_exhausted")
            if self.requests >= self.budget.max_requests:
                raise Denied("request_budget_exhausted")
            out, facts = validate_chat_request(body, self.profile, self.budget,
                                               output_remaining=self.budget.max_output_tokens - self.output_tokens)
            est_in = estimate_tokens(len(out))
            if self.input_tokens + est_in > self.budget.max_input_tokens:
                raise Denied("input_token_budget_exhausted")
            if self.response_bytes >= self.budget.max_run_response_bytes:
                raise Denied("response_budget_exhausted")
            wait = max(self.last_request + self.budget.min_interval, self.not_before) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.svc.quota_reserve()
            self._forward(seq, out, facts, est_in)
        except Denied as d:
            self.denied += 1
            return self._fail(d.code, seq)
        except ProviderError as e:
            return self._fail(str(e)[:200], seq)

    def _forward(self, seq: int, out: bytes, facts: dict[str, Any], est_in: int) -> None:
        key = self.svc.load_key()
        headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json",
                   "Accept": "text/event-stream" if facts["stream"] else "application/json",
                   "User-Agent": "noxx-provider-broker/1", **dict(self.profile.extra_headers)}
        del key
        self.requests += 1
        self.last_request = time.monotonic()
        deadline = time.monotonic() + self.budget.request_timeout
        acct = _Accounting(facts["stream"], self.profile.model)
        resp = self.svc.upstream.post(self.profile.base_path + "/chat/completions", headers, out,
                                      timeout=self.budget.idle_timeout)
        headers.clear()
        self._active = resp
        n = 0
        try:
            status = int(resp.status)
            self.statuses.append(status)
            ok = 200 <= status < 300
            errbuf = bytearray()
            limit = self.budget.max_response_bytes if ok else self.budget.max_error_body_bytes
            self._send({"type": "head", "seq": seq, "status": status,
                        "content_type": re.sub(r"[^A-Za-z0-9/+.;=\- ]", "", resp.content_type)[:100]})
            for chunk in resp.chunks():
                if self.violation is not None:
                    return
                if time.monotonic() > deadline:
                    raise Denied("upstream_request_timeout")
                n += len(chunk)
                if n > limit or self.response_bytes + n > self.budget.max_run_response_bytes:
                    raise Denied("response_too_large")
                if not ok and len(errbuf) < 4096:
                    errbuf += chunk[:4096 - len(errbuf)]
                if ok:
                    acct.feed(chunk)
                    if acct.model_mismatch():
                        raise Denied("served_model_mismatch")
                for i in range(0, len(chunk), FRAME_CHUNK):
                    self._send({"type": "data", "seq": seq, "b64": base64.b64encode(chunk[i:i + FRAME_CHUNK]).decode()})
            acct.finish()
            if not ok:
                summ = {"seq": seq, "status": status, **error_summary(bytes(errbuf)),
                        "rate_headers": dict(getattr(resp, "rate_headers", {}) or {})}
                if len(self.upstream_errors) < 25:
                    self.upstream_errors.append(summ)
                self._seal("upstream_error", summ)
            if status == 429:
                self.consecutive_429 += 1
                try:
                    ra = float(summ["rate_headers"].get("Retry-After") or 0)
                except ValueError:
                    ra = 0.0
                self.not_before = time.monotonic() + min(max(ra, 0.0), self.budget.max_retry_after)
            elif ok:
                self.consecutive_429 = 0
            if ok and acct.model_mismatch():
                raise Denied("served_model_mismatch")
            self.served_models |= acct.served
            if acct.cost is not None:
                self.reported_cost += acct.cost
                self.cost_reports += 1
            if acct.reasoning_tokens is not None:
                self.reasoning_tokens += acct.reasoning_tokens
            if acct.cost is not None and acct.cost != 0:   # the $0 limit: any reported charge ends the run
                raise Denied("nonzero_reported_cost")
            if ok and acct.usage is not None:
                pin, pout = acct.usage["prompt_tokens"], acct.usage["completion_tokens"]
            else:   # unknown usage: charge the worst case
                pin, pout = est_in, (facts["max_tokens"] if ok else 0)
            self.input_tokens += pin
            self.output_tokens += pout
            self.response_bytes += n
            self._seal("exchange", {"seq": seq, "status": status, "prompt_tokens": pin, "completion_tokens": pout,
                                    "request_sha256": hashlib.sha256(out).hexdigest(), "response_bytes": n,
                                    "usage_reported": acct.usage is not None, "stream_error": acct.stream_error,
                                    "reported_cost": acct.cost})
            self._send({"type": "end", "seq": seq})
            if self.consecutive_429 >= self.budget.max_consecutive_rate_limited:
                raise Denied("upstream_rate_limited")
            if status in (401, 403):   # a rejected credential cannot succeed on retry
                raise Denied("upstream_auth_failed")
        except (socket.timeout, TimeoutError):
            raise Denied("upstream_idle_timeout") from None
        except (OSError, http.client.HTTPException) as e:
            if self.violation is None:
                raise ProviderError(f"provider stream failed: {type(e).__name__}") from None
        finally:
            resp.close()
            self._active = None


# ---- per-run factory --------------------------------------------------------------------------------------
class ProviderService:
    """Handed to VmSupervisor.run(provider=...). `mode` is 'real' or 'fake'; there is no silent fallback.

    real : HttpsUpstream to profile.host, key from profile.key_file (owner-only, read per request), quota file.
    fake : an in-process Upstream supplied by a test; a fake key; never touches the network.
    """

    def __init__(self, profile: ProviderProfile, budget: Budget, *, upstream: Upstream, mode: str,
                 quota: DailyQuota | None, key_loader: Callable[[], str]) -> None:
        if mode not in ("real", "fake"):
            raise ProviderError("provider mode must be 'real' or 'fake'")
        if mode == "real" and (quota is None or not isinstance(upstream, HttpsUpstream) or profile.key_file is None):
            raise ProviderError("real provider mode requires the HTTPS upstream, a daily quota and a key file")
        self.profile, self.budget, self.upstream, self.mode = profile, budget, upstream, mode
        self.quota, self._key_loader = quota, key_loader
        # Optional persistent, cross-attempt request budget (Phase 7 run store): called BEFORE each upstream
        # request; it raises (or returns False) to refuse. Survives SIGKILL because it is flushed per request.
        self.run_budget: Callable[[], Any] | None = None
        self.current: ProviderBroker | None = None
        self.history: list[ProviderBroker] = []

    @classmethod
    def real(cls, profile: ProviderProfile, budget: Budget, *, quota_file: Path, daily_limit: int) -> "ProviderService":
        def load() -> str:
            try:
                key = read_secret(env_name="", file_path=profile.key_file)
            except CredentialError as e:
                raise ProviderError(f"provider key unavailable: {e}") from None
            if not re.fullmatch(profile.key_pattern, key):
                raise ProviderError("provider key file content has an unexpected format")
            return key
        return cls(profile, budget, upstream=HttpsUpstream(profile.host), mode="real",
                   quota=DailyQuota(quota_file, daily_limit), key_loader=load)

    def check_ready(self) -> None:
        """Pre-flight before booting a VM: key readable and well-formed, quota available (no network)."""
        self.load_key()
        if self.quota is not None and self.quota.used() >= self.quota.limit:
            raise ProviderError("daily provider quota already exhausted")

    def load_key(self) -> str:
        return self._key_loader()

    def quota_reserve(self) -> None:
        if self.run_budget is not None:
            try:
                self.run_budget()
            except Exception as e:  # noqa: BLE001 - any refusal of the persistent budget fails closed
                raise Denied("run_request_budget_exhausted" if "exhausted" in str(e) else "run_budget_unavailable") from None
        if self.quota is not None:
            self.quota.reserve()

    def open(self, run_dir: Path, token: str) -> ProviderBroker:
        b = ProviderBroker(run_dir / "provider.sock", run_dir / "evidence.jsonl", token, self)
        self.current = b
        self.history.append(b)
        return b
