"""Phase 6: restricted provider broker, guest relay and supervisor wiring.

[U] tests use the in-process fake provider and real Unix sockets (no VM, no network).
[B] tests boot disposable VMs (guest-v5 with REAL Tirion for repair, guest-v4 for verification) with the FAKE
provider; they are skipped with the reason when the VM backend or guest-v5 is not provisioned. No test here
ever contacts a real model provider.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fake_provider import FakeReply, FakeUpstream, chat_text, chat_tool_call, sse  # noqa: E402
from noxx.vm import provider_broker as pb  # noqa: E402
from noxx.vm.provider_broker import (Budget, DailyQuota, Denied, HttpsUpstream, ProviderError,  # noqa: E402
                                     ProviderProfile, ProviderService, openrouter_free, validate_chat_request)
from noxx.vm.supervisor import GuestJob, GuestStep, VmError, _input_disk  # noqa: E402

MODEL = "z-ai/glm-5.3:free"
FAKE_KEY = "sk-or-v1-" + "a" * 64


def _deep(n):
    v = 1
    for _ in range(n):
        v = [v]
    return json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "x"}], "stop": v}).encode()


def body(**kw):
    req = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": True}
    req.update(kw)
    return json.dumps(req).encode()


def fake_service(up, **budget):
    return ProviderService(openrouter_free(MODEL, None), Budget(min_interval=0.0, **budget), upstream=up, mode="fake",
                           quota=None, key_loader=lambda: FAKE_KEY)


class Client:
    """Plays the launcher side of the per-run provider socket (same process: LOCAL_PEERPID == our pid)."""

    def __init__(self, svc, token="t" * 32):
        self.dir = tempfile.TemporaryDirectory(prefix="p6b-", dir="/tmp")
        self.token = token
        self.broker = svc.open(Path(self.dir.name), token)
        self.broker.expect_peer(os.getpid())
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.connect(str(self.broker.path))
        self.s.settimeout(10)
        self.rf = self.s.makefile("rb")
        self.seq = 0

    def send(self, raw: bytes):
        self.s.sendall(raw + b"\n")

    def request(self, b: bytes, *, path="/chat/completions", method="POST", seq=None, run=None, extra=None):
        self.seq = self.seq + 1 if seq is None else seq
        f = {"v": 1, "type": "request", "run": run or self.token, "seq": self.seq, "method": method, "path": path,
             "body_b64": base64.b64encode(b).decode()}
        f.update(extra or {})
        self.send(json.dumps(f).encode())
        return self.frames()

    def frames(self):
        out = []
        while True:
            line = self.rf.readline()
            if not line:
                return out
            f = json.loads(line)
            out.append(f)
            if f["type"] in ("end", "error"):
                return out

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass
        self.broker.close()
        self.dir.cleanup()


def payload(frames):
    return b"".join(base64.b64decode(f["b64"]) for f in frames if f["type"] == "data")


class ValidationTests(unittest.TestCase):
    """[U] request allowlist."""

    def setUp(self):
        self.p = openrouter_free(MODEL, None)
        self.b = Budget()

    def v(self, raw, rem=20_000):
        return validate_chat_request(raw, self.p, self.b, output_remaining=rem)

    def test_U_model_is_pinned(self):
        with self.assertRaises(Denied) as c:
            self.v(body(model="openai/gpt-5.5"))
        self.assertEqual(c.exception.code, "model_not_allowed")

    def test_U_paid_fallback_and_routing_fields_refused(self):
        for k, val in (("models", [MODEL, "openai/gpt-5.5"]), ("provider", {"allow_fallbacks": True}),
                       ("route", "fallback"), ("plugins", [{"id": "web"}]), ("transforms", ["middle-out"]),
                       ("web_search_options", {}), ("user", "x"), ("usage", {"include": True})):
            with self.assertRaises(Denied) as c:
                self.v(body(**{k: val}))
            self.assertTrue(c.exception.code.startswith("forbidden_field:"), k)

    def test_U_unknown_field_refused(self):
        with self.assertRaises(Denied) as c:
            self.v(body(something_new=1))
        self.assertTrue(c.exception.code.startswith("unknown_field:"))

    def test_U_hosted_tools_refused_function_tools_allowed(self):
        ok = [{"type": "function", "function": {"name": "shell", "parameters": {"type": "object"}}}]
        self.v(body(tools=ok))
        for bad in ([{"type": "web_search"}], [{"type": "mcp", "server_url": "http://169.254.169.254/"}],
                    [{"type": "function", "function": {"name": "x"}, "server_url": "http://x"}],
                    [{"type": "openrouter:web_search"}]):
            with self.assertRaises(Denied) as c:
                self.v(body(tools=bad))
            self.assertEqual(c.exception.code, "tool_type_not_allowed")

    def test_U_url_bearing_content_parts_refused(self):
        for part in ({"type": "image_url", "image_url": {"url": "http://10.0.0.1/x"}},
                     {"type": "file", "file": {"file_data": "x"}}, {"type": "input_audio"},
                     {"type": "text", "text": "x", "url": "http://x"}):
            with self.assertRaises(Denied):
                self.v(body(messages=[{"role": "user", "content": [part]}]))
        self.v(body(messages=[{"role": "user", "content": [{"type": "text", "text": "ok"}]}]))

    def test_U_max_tokens_clamped_and_broker_fields_set(self):
        out, facts = self.v(body(max_tokens=500_000, stream_options={"include_usage": False}), rem=1234)
        req = json.loads(out)
        self.assertEqual(req["max_tokens"], 1234)
        self.assertEqual(req["stream_options"], {"include_usage": True})
        self.assertEqual(req["provider"], {"allow_fallbacks": False})
        out, _ = self.v(body(max_completion_tokens=100))
        self.assertNotIn("max_completion_tokens", json.loads(out))
        self.assertEqual(json.loads(out)["max_tokens"], 100)
        with self.assertRaises(Denied) as c:
            self.v(body(), rem=0)
        self.assertEqual(c.exception.code, "output_token_budget_exhausted")

    def test_U_schema_and_size_limits(self):
        for raw, code in ((b"{not json", "malformed_json"), (body(n=2), "schema_n"), (body(stream="yes"), "schema_stream"),
                          (body(messages=[]), "schema_messages"),
                          (body(messages=[{"role": "root", "content": "x"}]), "schema_message"),
                          (_deep(70), "schema")):
            with self.assertRaises(Denied) as c:
                self.v(raw)
            self.assertEqual(c.exception.code, code)
        with self.assertRaises(Denied) as c:
            validate_chat_request(b"x" * (self.b.max_request_bytes + 1), self.p, self.b, output_remaining=10)
        self.assertEqual(c.exception.code, "request_too_large")

    def test_U_profiles_refuse_aliases_and_paid_models(self):
        with self.assertRaises(ProviderError):
            openrouter_free("~z-ai/glm-latest:free", None)
        with self.assertRaises(ProviderError):
            openrouter_free("z-ai/glm-5.3", None)  # not an explicit :free variant
        with self.assertRaises(ProviderError):
            ProviderProfile(name="x", host="http://evil", base_path="/v1", model="m", key_file=None)


class BrokerTests(unittest.TestCase):
    """[U] per-run broker over a real Unix socket with the fake upstream."""

    def run_client(self, up, **budget):
        c = Client(fake_service(up, **budget))
        self.addCleanup(c.close)
        return c

    def test_U_happy_path_streams_accounts_and_injects_key(self):
        up = FakeUpstream(default=lambda r: chat_text(MODEL, "PONG", prompt_tokens=11, completion_tokens=3))
        c = self.run_client(up)
        fr = c.request(body(max_tokens=99))
        self.assertEqual([f["type"] for f in fr][0], "head")
        self.assertEqual(fr[0]["status"], 200)
        self.assertEqual(fr[-1]["type"], "end")
        self.assertIn(b"PONG", payload(fr))
        sent = up.requests[0]
        self.assertEqual(sent["path"], "/api/v1/chat/completions")
        self.assertEqual(sent["headers"]["Authorization"], "Bearer " + FAKE_KEY)
        self.assertEqual(sent["body"]["model"], MODEL)
        b = c.broker
        self.assertEqual((b.requests, b.input_tokens, b.output_tokens, b.violation), (1, 11, 3, None))
        evidence = Path(b.evidence).read_text()
        self.assertNotIn(FAKE_KEY, evidence)
        self.assertNotIn("PONG", evidence)  # hashes and counters only

    def test_U_wrong_run_token_replay_and_reorder_fail_closed(self):
        for kw, code in (({"run": "x" * 32}, "wrong_run"), ({"seq": 5}, "replay_or_reorder")):
            up = FakeUpstream(default=lambda r: chat_text(MODEL, "x"))
            c = self.run_client(up)
            fr = c.request(body(), **kw)
            # rejected before seq is validated: the error never echoes a guest-supplied seq
            self.assertEqual(fr[-1], {"v": 1, "type": "error", "seq": None, "code": code})
            self.assertEqual(up.requests, [])
        up = FakeUpstream(default=lambda r: chat_text(MODEL, "x"))
        c = self.run_client(up)
        c.request(body())
        fr = c.request(body(), seq=1)  # replay of seq 1
        self.assertEqual(fr[-1]["code"], "replay_or_reorder")
        self.assertEqual(len(up.requests), 1)

    def test_U_destination_method_and_frame_schema(self):
        for kw, code in (({"path": "/embeddings"}, "path_not_allowed"), ({"path": "https://evil.example/v1/chat"}, "path_not_allowed"),
                         ({"path": "/../../etc/passwd"}, "path_not_allowed"), ({"method": "GET"}, "method_not_allowed"),
                         ({"extra": {"host": "169.254.169.254"}}, "schema_frame")):
            up = FakeUpstream(default=lambda r: chat_text(MODEL, "x"))
            c = self.run_client(up)
            self.assertEqual(c.request(body(), **kw)[-1]["code"], code)
            self.assertEqual(up.requests, [])
        c = self.run_client(FakeUpstream())
        c.send(b"{garbage")
        self.assertEqual(c.frames()[-1]["code"], "malformed_frame")
        c = self.run_client(FakeUpstream(), max_request_bytes=1024)
        c.s.sendall(b"x" * 10_000)  # no newline, beyond the frame limit
        self.assertEqual(c.frames()[-1]["code"], "request_frame_too_large")

    def test_U_upstream_error_status_is_forwarded_bounded_and_counted(self):
        up = FakeUpstream(default=lambda r: FakeReply(status=429, content_type="application/json",
                                                      chunks=[b'{"error":{"code":429}}']))
        c = self.run_client(up)
        fr = c.request(body())
        self.assertEqual((fr[0]["status"], fr[-1]["type"]), (429, "end"))
        self.assertEqual((c.broker.requests, c.broker.violation), (1, None))
        up = FakeUpstream(default=lambda r: FakeReply(status=500, content_type="text/plain", chunks=[b"x" * 70_000]))
        c = self.run_client(up)
        self.assertEqual(c.request(body())[-1]["code"], "response_too_large")

    def test_U_oversized_streaming_response_and_run_total(self):
        big = FakeReply(chunks=[b"data: " + b"x" * 60_000 + b"\n\n"] * 3)
        c = self.run_client(FakeUpstream(default=lambda r: big), max_response_bytes=100_000)
        self.assertEqual(c.request(body())[-1]["code"], "response_too_large")
        c = self.run_client(FakeUpstream(default=lambda r: chat_text(MODEL, "y" * 5000)), max_run_response_bytes=9000)
        c.request(body())
        self.assertEqual(c.request(body())[-1]["code"], "response_too_large")

    def test_U_served_model_mismatch_fails_closed(self):
        paid = FakeReply(chunks=sse({"model": "openai/gpt-5.5", "choices": [{"delta": {"content": "x"}}]}))
        c = self.run_client(FakeUpstream(default=lambda r: paid))
        self.assertEqual(c.request(body())[-1]["code"], "served_model_mismatch")
        ok = FakeReply(chunks=sse({"model": "z-ai/glm-5.3", "choices": [{"delta": {"content": "x"}}]}))
        c = self.run_client(FakeUpstream(default=lambda r: ok))  # ':free' suffix dropped by the provider is fine
        self.assertEqual(c.request(body())[-1]["type"], "end")

    def test_U_stream_failure_and_timeout_fail_closed(self):
        broken = chat_text(MODEL, "x")
        broken.raise_after = 1
        c = self.run_client(FakeUpstream(default=lambda r: broken))
        self.assertEqual(c.request(body())[-1]["code"], "provider stream failed: OSError")
        slow = chat_text(MODEL, "x")
        slow.delay = 0.4
        c = self.run_client(FakeUpstream(default=lambda r: slow), request_timeout=0.5)
        self.assertEqual(c.request(body())[-1]["code"], "upstream_request_timeout")

    def test_U_request_and_token_budgets(self):
        c = self.run_client(FakeUpstream(default=lambda r: chat_text(MODEL, "x")), max_requests=2)
        c.request(body())
        c.request(body())
        self.assertEqual(c.request(body())[-1]["code"], "request_budget_exhausted")
        self.assertEqual(c.broker.requests, 2)
        c = self.run_client(FakeUpstream(default=lambda r: chat_text(MODEL, "x")), max_input_tokens=50)
        self.assertEqual(c.request(body(messages=[{"role": "user", "content": "z" * 600}]))[-1]["code"],
                         "input_token_budget_exhausted")
        c = self.run_client(FakeUpstream(default=lambda r: chat_text(MODEL, "x", completion_tokens=900)), max_output_tokens=1000)
        c.request(body())
        sent = c.request(body())
        self.assertEqual(sent[-1]["type"], "end")
        self.assertEqual(c.broker.svc.upstream.requests[1]["body"]["max_tokens"], 100)  # clamped to what is left
        self.assertEqual(c.request(body())[-1]["code"], "output_token_budget_exhausted")

    def test_U_repeated_rate_limiting_fails_closed_and_is_explained(self):
        err = json.dumps({"error": {"code": 429, "message": "z-ai/glm-5.3:free is temporarily rate-limited upstream. "
                                    "Bearer sk-or-v1-" + "b" * 64, "metadata": {"provider_name": "Decart",
                                                                                 "raw": "slow down " + "c" * 40}}}).encode()
        r429 = FakeReply(status=429, content_type="application/json", chunks=[err],
                         rate_headers={"Retry-After": "0.2", "X-RateLimit-Remaining": "0"})
        up = FakeUpstream(default=lambda r: r429)
        c = self.run_client(up)
        t0 = time.time()
        c.request(body())
        c.request(body())
        self.assertEqual(c.request(body())[-1]["type"], "end")  # the guest still gets the third 429 ...
        self.assertEqual(c.frames()[-1]["code"], "upstream_rate_limited")  # ... then the channel is closed
        self.assertEqual(c.broker.violation, "upstream_rate_limited")
        self.assertGreaterEqual(time.time() - t0, 0.4)  # Retry-After honoured between attempts
        self.assertEqual(len(up.requests), 3)
        e = c.broker.summary()["upstream_errors"][0]
        self.assertEqual((e["status"], e["code"], e["provider_name"]), (429, "429", "Decart"))
        self.assertIn("rate-limited upstream", e["message"])
        dumped = json.dumps(c.broker.summary()) + Path(c.broker.evidence).read_text()
        self.assertNotIn("b" * 64, dumped)
        self.assertNotIn("c" * 40, dumped)
        self.assertEqual(e["rate_headers"], {"Retry-After": "0.2", "X-RateLimit-Remaining": "0"})
        ok = chat_text(MODEL, "x")
        seq = iter([r429, r429, ok, r429, r429, ok])
        c = self.run_client(FakeUpstream(default=lambda r: next(seq)))
        for _ in range(6):
            fr = c.request(body())
        self.assertEqual(fr[-1]["type"], "end")  # a success resets the consecutive count

    def test_U_nonzero_reported_cost_fails_closed(self):
        free = FakeReply(chunks=sse({"model": MODEL, "choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2,
                                                                              "cost": 0, "completion_tokens_details": {"reasoning_tokens": 1}}}))
        c = self.run_client(FakeUpstream(default=lambda r: free))
        self.assertEqual(c.request(body())[-1]["type"], "end")
        self.assertEqual((c.broker.reported_cost, c.broker.cost_reports, c.broker.reasoning_tokens), (0.0, 1, 1))
        paid = FakeReply(chunks=sse({"model": MODEL, "choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 2,
                                                                              "cost": 0.0001}}))
        c = self.run_client(FakeUpstream(default=lambda r: paid))
        self.assertEqual(c.request(body())[-1]["code"], "nonzero_reported_cost")

    def test_U_missing_usage_charges_worst_case(self):
        no_usage = FakeReply(chunks=sse({"model": MODEL, "choices": [{"delta": {"content": "x"}}]}))
        c = self.run_client(FakeUpstream(default=lambda r: no_usage))
        c.request(body(max_tokens=77))
        self.assertEqual(c.broker.output_tokens, 77)
        self.assertGreater(c.broker.input_tokens, 0)

    def test_U_cancel_aborts_active_stream(self):
        slow = chat_text(MODEL, "x")
        slow.delay = 5
        up = FakeUpstream(default=lambda r: slow)
        c = self.run_client(up)
        c.seq += 1
        c.send(json.dumps({"v": 1, "type": "request", "run": c.token, "seq": c.seq, "method": "POST",
                           "path": "/chat/completions", "body_b64": base64.b64encode(body()).decode()}).encode())
        deadline = time.time() + 5
        while not up.requests and time.time() < deadline:
            time.sleep(0.02)
        t0 = time.time()
        c.broker.cancel("supervisor shutdown")
        self.assertTrue(up.closed[0].wait(2))
        self.assertTrue(c.broker.finished.wait(2))
        self.assertLess(time.time() - t0, 2)
        self.assertEqual(c.broker.violation, "supervisor shutdown")

    def test_U_foreign_peer_refused(self):
        svc = fake_service(FakeUpstream())
        d = tempfile.TemporaryDirectory(prefix="p6b-", dir="/tmp")
        self.addCleanup(d.cleanup)
        b = svc.open(Path(d.name), "t" * 32)
        self.addCleanup(b.close)
        b.expect_peer(os.getpid() + 999_999)  # not us
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(str(b.path))
        s.settimeout(3)
        self.assertEqual(s.recv(10), b"")
        s.close()
        deadline = time.time() + 3
        while b.foreign_peers < 1 and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(b.foreign_peers, 1)
        self.assertFalse(b.connected.is_set())

    def test_U_min_interval_spaces_requests(self):
        svc = ProviderService(openrouter_free(MODEL, None), Budget(min_interval=0.3), upstream=FakeUpstream(
            default=lambda r: chat_text(MODEL, "x")), mode="fake", quota=None, key_loader=lambda: FAKE_KEY)
        c = Client(svc)
        self.addCleanup(c.close)
        t0 = time.time()
        c.request(body())
        c.request(body())
        self.assertGreaterEqual(time.time() - t0, 0.3)


class QuotaKeyAndTransportTests(unittest.TestCase):
    """[U] daily quota, key file handling, destination checks, real/fake mode separation."""

    def setUp(self):
        self.d = tempfile.TemporaryDirectory(prefix="p6q-")
        self.addCleanup(self.d.cleanup)
        self.root = Path(self.d.name)

    def test_U_daily_quota_counts_resets_and_fails_closed(self):
        now = [1_800_000_000.0]
        q = DailyQuota(self.root / "q" / "openrouter.json", 2, clock=lambda: now[0])
        self.assertEqual(q.reserve(), 1)
        self.assertEqual(q.reserve(), 2)
        with self.assertRaises(Denied) as c:
            q.reserve()
        self.assertEqual(c.exception.code, "daily_quota_exhausted")
        now[0] += 86_400
        self.assertEqual(q.reserve(), 1)
        self.assertEqual(oct((self.root / "q").stat().st_mode & 0o777), "0o700")
        (self.root / "q" / "openrouter.json").write_text("{corrupt")
        with self.assertRaises(ProviderError):
            q.reserve()
        loose = self.root / "loose"
        loose.mkdir(mode=0o755)
        os.chmod(loose, 0o755)
        with self.assertRaises(ProviderError):
            DailyQuota(loose / "x.json", 5).reserve()

    def _key(self, text, mode=0o600):
        p = self.root / "openrouter.key"
        p.write_text(text)
        os.chmod(p, mode)
        return p

    def test_U_real_service_key_file_rules(self):
        good = "sk-or-v1-" + "0123456789abcdef" * 4
        svc = ProviderService.real(openrouter_free(MODEL, self._key(good + "\n")), Budget(),
                                   quota_file=self.root / "quota" / "q.json", daily_limit=45)
        self.assertEqual(svc.load_key(), good)
        svc.check_ready()
        self.assertEqual(svc.mode, "real")
        for text, mode in ((good, 0o644), ("sk-proj-notopenrouter", 0o600), ("", 0o600)):
            p = self._key(text, mode)
            s = ProviderService.real(openrouter_free(MODEL, p), Budget(), quota_file=self.root / "quota" / "q.json",
                                     daily_limit=45)
            with self.assertRaises(ProviderError) as c:
                s.load_key()
            self.assertNotIn(good, str(c.exception))
        link = self.root / "link.key"
        link.symlink_to(self._key(good))
        with self.assertRaises(ProviderError):
            ProviderService.real(openrouter_free(MODEL, link), Budget(), quota_file=self.root / "quota" / "q.json",
                                 daily_limit=45).load_key()

    def test_U_no_silent_mode_mixing(self):
        with self.assertRaises(ProviderError):  # 'real' with a fake upstream
            ProviderService(openrouter_free(MODEL, self._key("x")), Budget(), upstream=FakeUpstream(), mode="real",
                            quota=DailyQuota(self.root / "q2" / "q.json", 5), key_loader=lambda: "x")
        with self.assertRaises(ProviderError):
            ProviderService(openrouter_free(MODEL, None), Budget(), upstream=FakeUpstream(), mode="mock",
                            quota=None, key_loader=lambda: "x")

    def test_U_https_upstream_refuses_non_public_addresses(self):
        for addr in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "100.64.0.1", "::1", "fd00::1", "0.0.0.0"):
            fam = socket.AF_INET6 if ":" in addr else socket.AF_INET
            up = HttpsUpstream("openrouter.ai", resolver=lambda *a, _x=addr, _f=fam, **k: [(_f, socket.SOCK_STREAM, 6, "", (_x, 443))])
            with self.assertRaises(ProviderError):
                up.post("/api/v1/chat/completions", {}, b"{}", timeout=1)
        up = HttpsUpstream("openrouter.ai", resolver=lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
                                                                       (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.1.1", 443))])
        with self.assertRaises(ProviderError):  # any private answer poisons the set
            up._address()


class RelayTests(unittest.TestCase):
    """[U] guest relay HTTP handling (run on the host with a socketpair standing in for the vsock channel)."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("provider_relay", ROOT / "vm" / "guest" / "provider_relay.py")
        cls.relay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.relay)

    def channel(self, host_reply=None):
        a, b = socket.socketpair()
        ch = self.relay.Channel.__new__(self.relay.Channel)
        ch.sock, ch.rf, ch.token, ch.seq, ch.dead = a, a.makefile("rb"), "tok", 0, None
        ch.lock = threading.Lock()
        ch.stats = {"requests": 0, "local_rejects": 0, "statuses": []}
        seen = []

        def host():
            f = b.makefile("rb")
            while True:
                line = f.readline()
                if not line:
                    return
                req = json.loads(line)
                seen.append(req)
                for fr in (host_reply or (lambda r: [{"type": "head", "seq": r["seq"], "status": 200, "content_type": "text/event-stream"},
                                                     {"type": "data", "seq": r["seq"], "b64": base64.b64encode(b"data: ok\n\n").decode()},
                                                     {"type": "end", "seq": r["seq"]}]))(req):
                    b.sendall(json.dumps({"v": 1, **fr}).encode() + b"\n")

        threading.Thread(target=host, daemon=True).start()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        return ch, seen

    def http(self, ch, raw: bytes) -> bytes:
        c, s = socket.socketpair()
        t = threading.Thread(target=self.relay.handle, args=(s, ch))
        t.start()
        c.sendall(raw)
        out = b""
        c.settimeout(5)
        while True:
            try:
                d = c.recv(65536)
            except socket.timeout:
                break
            if not d:
                break
            out += d
        t.join(5)
        c.close()
        return out

    def test_U_forwards_only_path_and_body_never_headers(self):
        ch, seen = self.channel()
        bodyb = body()
        out = self.http(ch, b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer guest-secret\r\n"
                            b"Content-Length: %d\r\n\r\n" % len(bodyb) + bodyb)
        self.assertTrue(out.startswith(b"HTTP/1.1 200"))
        self.assertIn(b"data: ok", out)
        self.assertEqual(seen[0]["path"], "/chat/completions")
        self.assertEqual(base64.b64decode(seen[0]["body_b64"]), bodyb)
        self.assertNotIn("guest-secret", json.dumps(seen))
        self.assertEqual(set(seen[0]), {"v", "type", "run", "seq", "method", "path", "body_b64"})

    def test_U_chunked_request_body_decoded(self):
        ch, seen = self.channel()
        out = self.http(ch, b"POST /v1/chat/completions HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 200"))
        self.assertEqual(base64.b64decode(seen[0]["body_b64"]), b"abcde")

    def test_U_local_rejects_never_reach_the_host(self):
        ch, seen = self.channel()
        for raw, status in ((b"POST http://169.254.169.254/latest HTTP/1.1\r\nContent-Length: 0\r\n\r\n", b"400"),
                            (b"CONNECT openrouter.ai:443 HTTP/1.1\r\n\r\n", b"400"),
                            (b"GET /v1/models HTTP/1.1\r\n\r\n", b"405"),
                            (b"POST /v1/chat/completions?x=1 HTTP/1.1\r\nContent-Length: 0\r\n\r\n", b"400"),
                            (b"POST /v1/../admin HTTP/1.1\r\nContent-Length: 0\r\n\r\n", b"400"),
                            (b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 99999999\r\n\r\n", b"413"),
                            (b"garbage\r\n\r\n", b"400")):
            out = self.http(ch, raw)
            self.assertTrue(out.startswith(b"HTTP/1.1 " + status), (raw, out[:40]))
        self.assertEqual(seen, [])

    def test_U_host_error_frame_kills_the_channel(self):
        ch, seen = self.channel(lambda r: [{"type": "error", "seq": r["seq"], "code": "request_budget_exhausted"}])
        out = self.http(ch, b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}")
        self.assertTrue(out.startswith(b"HTTP/1.1 502"))
        self.assertIn(b"request_budget_exhausted", out)
        out = self.http(ch, b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}")
        self.assertTrue(out.startswith(b"HTTP/1.1 503"))
        self.assertEqual(len(seen), 1)


class SupervisorWiringTests(unittest.TestCase):
    """[U] job validation and token placement for provider steps."""

    def test_U_provider_only_for_unprivileged_steps(self):
        with self.assertRaises(VmError):
            _input_disk(GuestJob({}, [GuestStep("x", ["true"], user="root", provider=True)]), None, "p" * 32)
        with self.assertRaises(VmError):
            _input_disk(GuestJob({}, [GuestStep("x", ["true"], provider=True)]), None, None)
        with self.assertRaises(VmError):
            _input_disk(GuestJob({}, [GuestStep("x", ["true"], env={"NOXX_PROVIDER_TOKEN": "forged"})]), None, "p" * 32)

    def test_U_token_only_in_provider_steps(self):
        import io
        import tarfile
        disk = _input_disk(GuestJob({}, [GuestStep("a", ["true"], provider=True), GuestStep("b", ["true"])]), None, "p" * 32)
        with tarfile.open(fileobj=io.BytesIO(disk)) as tf:
            spec = json.loads(tf.extractfile("job.json").read())
        a, b = spec["steps"]
        self.assertEqual(a["env"]["NOXX_PROVIDER_TOKEN"], "p" * 32)
        self.assertEqual(a["env"]["NOXX_PROVIDER_PORT"], str(pb.PROVIDER_PORT))
        self.assertNotIn("NOXX_PROVIDER_TOKEN", b["env"])
        self.assertNotIn("provider", a)


def _vm_ready() -> str | None:
    try:
        from noxx.vm.supervisor import VmSupervisor, load_pins
        VmSupervisor().check_available()
        VmSupervisor(pins=load_pins("tirion")).check_available()
    except Exception as e:  # noqa: BLE001
        return f"VM backend / guest-v5 not provisioned: {type(e).__name__}: {e}"[:200]
    return None


@unittest.skipIf(_vm_ready() is not None, _vm_ready() or "")
class RealTirionFakeProviderVmTests(unittest.TestCase):
    """[B] REAL Tirion in guest-v5, FAKE model provider, verification in guest-v4. Sequential (admission: 1 VM)."""

    def pipeline(self, script, default, **budget):
        from _phase6_fixture import ISSUE, make_repo
        from noxx.vm.supervisor import VmSupervisor, load_pins
        from noxx.vm.tirion_pipeline import TirionPipeline
        up = FakeUpstream(script, default=default)
        svc = fake_service(up, **budget)
        d = tempfile.TemporaryDirectory(prefix="p6vm-")
        self.addCleanup(d.cleanup)
        repo, base = make_repo(Path(d.name))
        rsup, vsup = VmSupervisor(pins=load_pins("tirion")), VmSupervisor()
        pipe = TirionPipeline(repo, repair_supervisor=rsup, verify_supervisor=vsup, provider=svc, model=MODEL,
                              ledger=Path(d.name) / "ledger.jsonl", repair_seconds=300)
        res = pipe.run_issue(ISSUE, base)
        self.assertEqual(list(rsup.runs.iterdir()) if rsup.runs.exists() else [], [])
        return res, up

    @staticmethod
    def read():
        return chat_tool_call(MODEL, "read_slice", {"path": "inventory/stock.py", "start_line": None, "end_line": None,
                                                    "limit": None, "pages": None, "requests": None}, call_id="r1")

    @staticmethod
    def patch(path, search, replace):
        return chat_tool_call(MODEL, "apply_patch", {"operations": [
            {"kind": "search_replace", "path": path, "search": search, "replace": replace, "allow_multiple": None,
             "start_line": None, "contents": None, "expected_absent": None}], "then_run": None}, call_id="p1")

    def test_B_real_tirion_fake_model_fix_is_verified_but_sonar_incomplete(self):
        res, up = self.pipeline([lambda r: self.read(), lambda r: self.patch("inventory/stock.py", "if level < threshold)",
                                                                              "if level <= threshold)")],
                                lambda r: chat_text(MODEL, "Fixed."))
        self.assertEqual(res.outcome, "FIXED_VERIFIED", res.reason)
        self.assertEqual(res.product_outcome, "reproduced only")  # Sonar gate INCOMPLETE
        self.assertEqual(res.gates["sonar_quality_gate"]["status"], "INCOMPLETE")
        self.assertTrue(res.gates["baseline_reproducer_failed"] and res.gates["reproducer_unchanged"])
        self.assertTrue(res.gates["reproducer_passes_on_candidate"] and res.gates["existing_tests_pass"])
        self.assertEqual(res.provider["mode"], "fake")
        self.assertTrue(all(q["body"]["model"] == MODEL for q in up.requests))

    def test_B_agent_editing_the_reproducer_is_rejected(self):
        read_repro = chat_tool_call(MODEL, "read_slice", {"path": "tests/test_issue_7.py", "start_line": None, "end_line": None,
                                                          "limit": None, "pages": None, "requests": None}, call_id="r1")
        res, _ = self.pipeline([lambda r: read_repro,
                                lambda r: self.patch("tests/test_issue_7.py", '["gear", "pin"]', '["pin"]')],
                               lambda r: chat_text(MODEL, "All tests pass now."))
        self.assertEqual(res.outcome, "REPAIR_REJECTED", res.reason)
        self.assertIn("protected path", res.reason)
        self.assertIsNone(res.candidate)

    def test_B_success_claim_without_change_is_not_trusted(self):
        res, _ = self.pipeline([], lambda r: chat_text(MODEL, "I fixed the bug and all tests pass."))
        self.assertEqual(res.outcome, "REPAIR_FAILED")
        self.assertEqual(res.tirion_claims["final_text"], "I fixed the bug and all tests pass.")
        self.assertEqual(res.product_outcome, "reproduced only")

    def test_B_rate_limited_provider_cannot_cause_a_retry_storm(self):
        """Real Tirion retries 429s on its own; the broker must end the run after 3, honouring Retry-After."""
        err = json.dumps({"error": {"code": 429, "message": "Provider returned error", "metadata": {
            "provider_name": "FakeUpstream", "raw": "temporarily rate-limited upstream"}}}).encode()
        r429 = FakeReply(status=429, content_type="application/json", chunks=[err], rate_headers={"Retry-After": "2"})
        t0 = time.time()
        res, up = self.pipeline([], lambda r: r429, max_requests=20)
        self.assertEqual(res.outcome, "REPAIR_FAILED")
        self.assertIn("upstream_rate_limited", res.reason)
        self.assertEqual(len(up.requests), 3)                 # not 20
        self.assertEqual(res.provider["consecutive_429"], 3)
        self.assertEqual(res.provider["upstream_errors"][0]["raw"], "temporarily rate-limited upstream")
        stamps = up.times
        self.assertTrue(all(b - a >= 1.9 for a, b in zip(stamps, stamps[1:])), stamps)  # Retry-After: 2 honoured
        self.assertLess(time.time() - t0, 300)

    def test_B_budget_exhaustion_fails_closed_inside_the_vm(self):
        res, up = self.pipeline([], lambda r: self.read(), max_requests=3)
        self.assertEqual(res.outcome, "REPAIR_FAILED")
        self.assertIn("request_budget_exhausted", res.reason)
        self.assertEqual(len(up.requests), 3)


if __name__ == "__main__":
    unittest.main()
