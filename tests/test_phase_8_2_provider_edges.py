"""Phase 8.2: boundary cases of the two components that parse what the (untrusted) agent sends.

[U] provider_broker.validate_chat_request: each schema rule refuses the request it is meant to refuse.
[U] the guest relay (vm/guest/provider_relay.py, run on the host over socketpairs standing in for the vsock
    channel): bodies arriving in fragments, chunked uploads, oversized headers and bodies, Expect: 100-continue,
    a client that disconnects early, and a broker channel that answers out of step (which must kill the
    channel, never mix responses between requests).
"""
from __future__ import annotations

import base64
import importlib.util
import json
import socket
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from noxx.vm.provider_broker import Budget, Denied, openrouter_free, validate_chat_request  # noqa: E402

MODEL = "z-ai/glm-5.3:free"


class ValidateChatRequestTests(unittest.TestCase):
    def setUp(self):
        self.profile = openrouter_free(MODEL, None)
        self.budget = Budget(max_requests=5)

    def check(self, **fields):
        req = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], **fields}
        return validate_chat_request(json.dumps(req).encode(), self.profile, self.budget, output_remaining=1000)

    def denied(self, code, **fields):
        with self.assertRaises(Denied) as c:
            self.check(**fields)
        self.assertEqual(str(c.exception.args[0]), code)

    def test_U_each_schema_rule_refuses_its_case(self):
        tool = {"type": "function", "function": {"name": "f"}}
        bad_call = {"role": "assistant", "content": None, "tool_calls": [{"type": "code_interpreter"}]}
        self.denied("schema_tool_call", messages=[{"role": "user", "content": "x"}, bad_call])
        self.denied("schema_tool_call", messages=[{"role": "assistant", "content": None,
                                                   "tool_calls": [{"type": "function", "function": {"arguments": {}}}]}])
        self.denied("schema_tools", tools="not-a-list")
        self.denied("schema_tools", tools=[tool] * 257)
        self.denied("tool_type_not_allowed", tools=[{"type": "web_search"}])
        self.denied("schema_tool_choice", tool_choice="always")
        self.denied("schema_tool_choice", tool_choice={"type": "function", "function": {"name": "f"}, "x": 1})
        self.denied("schema_stream", stream="yes")
        self.denied("schema_stream_options", stream_options={"include_usage": True, "extra": 1})
        self.denied("schema_reasoning", reasoning={"effort": "high", "provider_override": "x"})
        self.denied("schema_response_format", response_format={"type": "grammar"})
        self.denied("schema_max_tokens", max_tokens=0)
        self.denied("schema_max_tokens", max_completion_tokens="10")
        self.denied("schema_n", n=2)
        self.denied("model_not_allowed", model="openai/gpt-9")

    def test_U_accepted_request_is_rewritten_within_the_budget(self):
        out, facts = self.check(stream=True, max_completion_tokens=999_999, tools=[{"type": "function",
                                                                                    "function": {"name": "f"}}],
                                tool_choice={"type": "function", "function": {"name": "f"}})
        req = json.loads(out)
        self.assertEqual(req["max_tokens"], 1000)            # capped at the remaining output budget
        self.assertNotIn("max_completion_tokens", req)
        self.assertEqual(req["stream_options"], {"include_usage": True})
        self.assertEqual(facts, {"stream": True, "max_tokens": 1000})
        with self.assertRaises(Denied) as c:
            validate_chat_request(json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "x"}]}).encode(),
                                  self.profile, self.budget, output_remaining=0)
        self.assertEqual(c.exception.args[0], "output_token_budget_exhausted")


class RelayEdgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("provider_relay_edges", ROOT / "vm" / "guest" / "provider_relay.py")
        cls.relay = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.relay)

    def channel(self, frames_for):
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
                for fr in frames_for(req):
                    b.sendall(json.dumps({"v": 1, **fr}).encode() + b"\n")
        threading.Thread(target=host, daemon=True).start()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        return ch, seen

    @staticmethod
    def ok(r):
        return [{"type": "head", "seq": r["seq"], "status": 200},
                {"type": "data", "seq": r["seq"], "b64": base64.b64encode(b'{"ok":1}').decode()},
                {"type": "end", "seq": r["seq"]}]

    def http(self, ch, pieces: list[bytes], close_after=False) -> bytes:
        c, s = socket.socketpair()
        t = threading.Thread(target=self.relay.handle, args=(s, ch))
        t.start()
        try:
            for p in pieces:
                c.sendall(p)
            if close_after:
                c.shutdown(socket.SHUT_WR)
        except OSError:
            pass   # the relay may answer and close before the client has finished sending: still read its reply
        c.settimeout(10)
        out = b""
        while True:
            try:
                d = c.recv(65536)
            except socket.timeout:
                break
            if not d:
                break
            out += d
        t.join(10)
        c.close()
        return out

    def test_U_body_arriving_in_fragments_is_reassembled(self):
        ch, seen = self.channel(self.ok)
        body = json.dumps({"model": MODEL, "x": "y" * 5000}).encode()
        head = b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % len(body)
        out = self.http(ch, [head, body[:100], body[100:3000], body[3000:]])
        self.assertTrue(out.startswith(b"HTTP/1.1 200 OK"))
        self.assertEqual(base64.b64decode(seen[0]["body_b64"]), body)

    def test_U_chunked_upload_in_fragments_and_expect_continue(self):
        ch, seen = self.channel(self.ok)
        head = b"POST /v1/chat/completions HTTP/1.1\r\nExpect: 100-continue\r\nTransfer-Encoding: chunked\r\n\r\n"
        out = self.http(ch, [head, b"5\r\nhel", b"lo\r\n", b"6\r\n world\r\n", b"0\r\n\r\n"])
        self.assertTrue(out.startswith(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK"))
        self.assertEqual(base64.b64decode(seen[0]["body_b64"]), b"hello world")

    def test_U_oversized_or_truncated_requests_are_refused_locally(self):
        ch, seen = self.channel(self.ok)
        cases = [
            ([b"POST /v1/x HTTP/1.1\r\nX: " + b"a" * (self.relay.MAX_HEADER + 10)], b"431"),
            ([b"POST /v1/x HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % (self.relay.MAX_BODY + 1)], b"413"),
            ([b"POST /v1/x HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n",
              b"%x\r\n" % (self.relay.MAX_BODY + 1), b"z" * (self.relay.MAX_BODY + 1) + b"\r\n"], b"413"),
            ([b"POST /v1/x HTTP/1.1\r\nContent-Length: 50\r\n\r\nshort"], b"400"),          # EOF mid-body
            ([b"POST /v1/x HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nab"], b"400"),  # EOF mid-chunk
            ([b"POST /v1/x HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n5"], b"400"),        # EOF in size line
        ]
        for pieces, code in cases:
            with self.subTest(code=code, n=len(pieces[0])):
                out = self.http(ch, pieces, close_after=True)
                self.assertIn(b"HTTP/1.1 " + code, out[:40])
        self.assertEqual(seen, [])                       # nothing reached the broker
        self.assertIsNone(ch.dead)

    def test_U_client_disconnecting_before_a_request_sends_nothing(self):
        ch, seen = self.channel(self.ok)
        self.assertEqual(self.http(ch, [], close_after=True), b"")
        self.assertEqual((seen, ch.stats["requests"]), ([], 0))

    def test_U_out_of_step_or_unknown_frames_kill_the_channel(self):
        for name, frames in (("wrong seq", lambda r: [{"type": "head", "seq": r["seq"] + 1, "status": 200}]),
                             ("unknown frame", lambda r: [{"type": "surprise", "seq": r["seq"]}]),
                             ("data before head", lambda r: [{"type": "data", "seq": r["seq"], "b64": "eA=="}])):
            with self.subTest(name):
                ch, _seen = self.channel(frames)
                out = self.http(ch, [b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}"])
                self.assertIn(b"502", out[:20])
                self.assertTrue(ch.dead.startswith("channel failure"))
                # every later request is refused locally, never forwarded on a desynchronized channel
                again = self.http(ch, [b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}"])
                self.assertIn(b"503", again[:20])

    def test_U_agent_leaving_mid_stream_keeps_the_channel_in_step(self):
        ch, seen = self.channel(lambda r: [{"type": "head", "seq": r["seq"], "status": 200}] +
                                [{"type": "data", "seq": r["seq"], "b64": base64.b64encode(b"x" * 60000).decode()}] * 20 +
                                [{"type": "end", "seq": r["seq"]}])
        c, s = socket.socketpair()
        t = threading.Thread(target=self.relay.handle, args=(s, ch))
        t.start()
        c.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}")
        c.recv(100)
        c.close()                                         # the agent goes away while data is still streaming
        t.join(20)
        self.assertFalse(t.is_alive())
        self.assertIsNone(ch.dead)                        # all frames drained: the channel stays usable
        out = self.http(ch, [b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}"])
        self.assertTrue(out.startswith(b"HTTP/1.1 200"))
        self.assertEqual([r["seq"] for r in seen], [1, 2])


if __name__ == "__main__":
    unittest.main()
