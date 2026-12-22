"""scripts/phase6_compat_probe.py refuses unsafe invocations before any request, and a dry run sends nothing."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("phase6_compat_probe", ROOT / "scripts" / "phase6_compat_probe.py")
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)  # type: ignore[union-attr]


class ProbeCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        os.chmod(d, 0o700)
        self.quota = d / "quota"
        self.quota.mkdir(mode=0o700)
        self.gemini_key = d / "gemini.key"
        self.gemini_key.write_text("AIza" + "0" * 35 + "\n")
        os.chmod(self.gemini_key, 0o600)
        # Point both providers' quota files at the temporary directory, never the operator's home.
        self.providers = {name: (prof, self.quota / f"{name}.json", limit)
                          for name, (prof, _q, limit) in probe.PROVIDERS.items()}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_main(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(probe, "PROVIDERS", self.providers), mock.patch.object(sys, "argv", ["probe", *argv]), \
                mock.patch.object(probe.ProviderService, "open", side_effect=AssertionError("would send")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = probe.main()
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else 1
        return rc, out.getvalue(), err.getvalue()

    def test_gemini_needs_the_operators_no_billing_confirmation(self) -> None:
        rc, _, err = self.run_main("--provider", "gemini", "--key-file", str(self.gemini_key), "--model", "gemini-helium")
        self.assertEqual(rc, 2)
        self.assertIn("--free-tier-no-billing-confirmed", err)
        self.assertEqual(list(self.quota.iterdir()), [])

    def test_gemini_dry_run_builds_the_request_and_sends_nothing(self) -> None:
        rc, out, _ = self.run_main("--provider", "gemini", "--free-tier-no-billing-confirmed",
                                   "--key-file", str(self.gemini_key), "--model", "gemini-helium")
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("dry run; would send:"))
        self.assertIn('"model": "gemini-helium"', out)
        self.assertNotIn("AIza", out)
        self.assertEqual(json.loads((self.quota / "gemini.json").read_text())["used"], 0)

    def test_a_moving_gemini_alias_is_refused(self) -> None:
        with self.assertRaisesRegex(probe.__dict__["gemini_free"].__globals__["ProviderError"], "no '-latest' alias"):
            self.run_main("--provider", "gemini", "--free-tier-no-billing-confirmed",
                          "--key-file", str(self.gemini_key), "--model", "gemini-flash-latest")

    def test_openrouter_keeps_its_own_key_format_and_free_model_rule(self) -> None:
        err_t = probe.__dict__["openrouter_free"].__globals__["ProviderError"]
        with self.assertRaisesRegex(err_t, "unexpected format"):
            self.run_main("--key-file", str(self.gemini_key), "--model", "prime-intellect/intellect-4:free")
        with self.assertRaisesRegex(err_t, ":free"):
            self.run_main("--key-file", str(self.gemini_key), "--model", "openai/gpt-5.5")


if __name__ == "__main__":
    unittest.main()
