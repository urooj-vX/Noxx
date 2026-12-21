"""Phase 8.2: the operator scripts that can spend real provider requests send NOTHING without the explicit flag.

[U] scripts/phase6_compat_probe.py and scripts/phase6_real_repair.py in dry-run mode, with every network
primitive replaced by a tripwire that fails the test if touched, a well-formed dummy key and a temporary
quota file (the real quota file is never read or written). Also: non-':free' models are refused before
anything else, an exhausted daily quota refuses, and the probe's log scrubber redacts key-shaped strings.
"""
from __future__ import annotations

import contextlib
import io
import json
import socket
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import phase6_compat_probe as probe  # noqa: E402
import phase6_real_repair as repair  # noqa: E402

MODEL = "prime-intellect/intellect-4:free"


class Tripwire(AssertionError):
    pass


def _trip(*_a, **_k):
    raise Tripwire("network primitive used in a dry run")


class DryRunTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory(prefix="p82inf-")
        self.addCleanup(self.d.cleanup)
        self.tmp = Path(self.d.name)
        self.key = self.tmp / "openrouter.key"
        self.key.write_text("sk-or-v1-" + "a" * 64 + "\n")
        self.key.chmod(0o600)
        self.quota = self.tmp / "quota.json"
        for target in (mock.patch.object(socket, "socket", _trip), mock.patch.object(socket, "create_connection", _trip),
                       mock.patch.object(urllib.request, "urlopen", _trip),
                       mock.patch.object(probe, "QUOTA_FILE", self.quota), mock.patch.object(repair, "QUOTA_FILE", self.quota)):
            target.start()
            self.addCleanup(target.stop)

    def run_script(self, mod, argv):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["x", *argv]), contextlib.redirect_stdout(out):
            rc = mod.main()
        return rc, out.getvalue()

    def test_U_probe_dry_run_sends_nothing(self):
        rc, out = self.run_script(probe, ["--key-file", str(self.key), "--model", MODEL])
        self.assertEqual(rc, 0)
        self.assertIn("dry run; would send:", out)
        self.assertNotIn("a" * 20, out)               # the key never appears in output
        self.assertFalse(self.quota.exists() and json.loads(self.quota.read_text() or "{}").get("used"))

    def test_U_probe_refuses_non_free_models_and_exhausted_quota(self):
        with self.assertRaises(Exception):
            self.run_script(probe, ["--key-file", str(self.key), "--model", "openai/gpt-9"])
        from noxx.vm.provider_broker import DailyQuota
        q = DailyQuota(self.quota, 45)
        for _ in range(45):
            q.reserve()
        with self.assertRaises(Exception) as c:
            self.run_script(probe, ["--key-file", str(self.key), "--model", MODEL])
        self.assertIn("quota", str(c.exception))

    def test_U_probe_refuses_an_unsafe_key_file(self):
        self.key.chmod(0o644)
        with self.assertRaises(Exception):
            self.run_script(probe, ["--key-file", str(self.key), "--model", MODEL])

    def test_U_real_repair_dry_run_sends_nothing_and_creates_no_run(self):
        out_dir = self.tmp / "run"
        with mock.patch.object(repair, "keyless_model_check", return_value={"model": MODEL, "endpoints": []}) as chk:
            rc, out = self.run_script(repair, ["--key-file", str(self.key), "--model", MODEL, "--out", str(out_dir)])
        self.assertEqual(rc, 0)
        chk.assert_called_once_with(MODEL, False)
        self.assertIn("dry run: pass --i-understand-this-sends-real-requests", out)
        plan = json.loads(out[:out.rindex("}") + 1])
        self.assertEqual((plan["model"], plan["budget"]["max_requests"], plan["daily_limit"]), (MODEL, 20, 45))
        self.assertFalse(out_dir.exists())

    def test_U_real_repair_caps_the_daily_limit(self):
        with mock.patch.object(repair, "keyless_model_check", return_value={}):
            _rc, out = self.run_script(repair, ["--key-file", str(self.key), "--model", MODEL, "--out", str(self.tmp / "r"),
                                                "--daily-limit", "500"])
        self.assertEqual(json.loads(out[:out.rindex("}") + 1])["daily_limit"], 50)

    def test_U_scrub_redacts_key_shaped_values(self):
        s = probe.scrub({"auth": "sk-or-v1-" + "b" * 64, "id": "x" * 45, "ok": "short"})
        self.assertNotIn("b" * 20, s)
        self.assertNotIn("x" * 45, s)
        self.assertIn("short", s)
        self.assertEqual(probe.scrub("y" * 5000), "[redacted]")      # a long token-like run
        self.assertEqual(len(probe.scrub("word " * 1000, 50)), 50)       # ordinary text is truncated


if __name__ == "__main__":
    unittest.main()
