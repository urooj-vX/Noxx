from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from noxx.config import TirionConfig, load_config
from noxx.sandbox import SandboxIsolationError, SandboxRunner
from noxx.tirion_runner import TirionCliRunner


class TirionRunnerTests(unittest.TestCase):
    def test_build_command_and_isolated_home_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sb = SandboxRunner(Path(tmp) / "sb", require_os_sandbox=False)
            cfg = TirionConfig(
                binary="tirion",
                provider_profile="chatgpt-2",
                model="gpt-6-luna",
                reasoning_effort="high",
                timeout_seconds=120,
                permission_mode="fail-on-ask",
            )
            runner = TirionCliRunner(cfg, sandbox=sb)
            self.assertFalse(runner.tirion_home.is_relative_to(sb.sandbox_home))
            cmd = runner.build_command("fix bug")
            self.assertEqual(
                cmd,
                [
                    "tirion",
                    "--in-process",
                    "--prompt",
                    "fix bug",
                    "--format",
                    "result-json",
                    "--timeout",
                    "120",
                    "--prompt-permission-mode",
                    "fail-on-ask",
                    "--build-provider-profile",
                    "chatgpt-2",
                    "--build-base-model",
                    "gpt-6-luna",
                    "--reasoning-effort",
                    "high",
                ],
            )

            saved = {
                k: os.environ.get(k)
                for k in (
                    "GH_TOKEN",
                    "GITHUB_TOKEN",
                    "SONAR_TOKEN",
                    "AWS_SECRET_ACCESS_KEY",
                    "SSH_AUTH_SOCK",
                    "TIRION_HOME",
                    "TIRION_CREDENTIALS_JSON",
                    "OPENAI_API_KEY",
                )
            }
            try:
                os.environ["GH_TOKEN"] = "gh_secret"
                os.environ["GITHUB_TOKEN"] = "github_secret"
                os.environ["SONAR_TOKEN"] = "sonar_secret"
                os.environ["AWS_SECRET_ACCESS_KEY"] = "aws_secret"
                os.environ["SSH_AUTH_SOCK"] = "/tmp/ssh.sock"
                os.environ["TIRION_HOME"] = "/Users/real/.tirion"
                os.environ["TIRION_CREDENTIALS_JSON"] = '{"openai":"secret"}'
                os.environ.pop("OPENAI_API_KEY", None)

                env = runner.build_env()
                for secret in (
                    "GH_TOKEN",
                    "GITHUB_TOKEN",
                    "SONAR_TOKEN",
                    "AWS_SECRET_ACCESS_KEY",
                    "SSH_AUTH_SOCK",
                    "TIRION_CREDENTIALS_JSON",
                    "OPENAI_API_KEY",
                ):
                    self.assertNotIn(secret, env)
                # Must NEVER inherit host HOME or host TIRION_HOME, and stays outside sandbox_home
                self.assertNotEqual(env["HOME"], str(Path.home()))
                self.assertIn("tirion_home", env["HOME"])
                self.assertFalse(Path(env["HOME"]).resolve().is_relative_to(sb.sandbox_home))
                self.assertNotEqual(env["TIRION_HOME"], "/Users/real/.tirion")
                self.assertIn("tirion_home", env["TIRION_HOME"])
                self.assertEqual(Path(env["HOME"]).stat().st_mode & 0o777, 0o700)
                self.assertEqual(Path(env["TIRION_HOME"]).stat().st_mode & 0o777, 0o700)
                self.assertEqual(env["GIT_CONFIG_GLOBAL"], "/dev/null")
                self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_parses_result_json_malformed_output_and_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)

            fake_tirion = root / "fake-tirion.py"
            fake_tirion.write_text(
                f"#!{sys.executable}\n"
                "import json\n"
                "print(json.dumps({'exit_classification': 'success', 'final_text': 'done', 'session_id': 'sess-9'}))\n",
                encoding="utf-8",
            )
            fake_tirion.chmod(0o755)

            res = TirionCliRunner(TirionConfig(binary=str(fake_tirion)), sandbox=sb).run_repair(
                worktree_dir=root,
                prompt="hello",
                attempt=1,
            )
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.outcome, "success")
            self.assertEqual(res.final_text, "done")
            self.assertEqual(res.session_id, "sess-9")

            # Malformed non-JSON stdout must not crash and must preserve fallback outcome
            bad_json_tirion = root / "bad-json-tirion.py"
            bad_json_tirion.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "print('unexpected log line')\n"
                "print('{broken json')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            bad_json_tirion.chmod(0o755)
            bad_res = TirionCliRunner(
                TirionConfig(binary=str(bad_json_tirion)), sandbox=sb
            ).run_repair(worktree_dir=root, prompt="hello", attempt=1)
            self.assertEqual(bad_res.exit_code, 1)
            self.assertEqual(bad_res.outcome, "failed")
            self.assertIn("{broken json", bad_res.final_text)

            # Real Tirion result-json error payloads place the message under "error"
            err_json_tirion = root / "err-json-tirion.py"
            err_json_tirion.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "print(json.dumps({'exit_classification': 'failure', 'session_id': 'sess_1', 'error': 'auth failed'}))\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            err_json_tirion.chmod(0o755)
            err_res = TirionCliRunner(
                TirionConfig(binary=str(err_json_tirion)), sandbox=sb
            ).run_repair(worktree_dir=root, prompt="hello", attempt=1)
            self.assertEqual(err_res.exit_code, 1)
            self.assertEqual(err_res.outcome, "failure")
            self.assertEqual(err_res.session_id, "sess_1")
            self.assertEqual(err_res.final_text, "auth failed")

            missing_res = TirionCliRunner(
                TirionConfig(binary="/nonexistent/tirion"), sandbox=sb
            ).run_repair(worktree_dir=root, prompt="hello", attempt=1)
            self.assertEqual(missing_res.exit_code, 127)
            self.assertEqual(missing_res.outcome, "binary_not_found")

    def test_tirion_subprocess_timeout_returns_143(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            runner = TirionCliRunner(TirionConfig(binary="tirion", timeout_seconds=5), sandbox=sb)
            with patch(
                "noxx.sandbox.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["tirion"], timeout=35, output=b"partial"),
            ):
                res = runner.run_repair(worktree_dir=root, prompt="hello", attempt=2)
            self.assertEqual(res.exit_code, 143)
            self.assertEqual(res.outcome, "timeout")
            self.assertIn("timed out on attempt 2", res.final_text)

    def test_tirion_refuses_execution_when_sandbox_cannot_be_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = SandboxRunner(
                root / "sb",
                require_os_sandbox=True,
                sandbox_exec_binary="/nonexistent/sandbox-exec",
            )
            runner = TirionCliRunner(TirionConfig(binary="tirion"), sandbox=sb)
            with self.assertRaises(SandboxIsolationError):
                runner.run_repair(worktree_dir=root, prompt="hello", attempt=1)

    def test_config_loads_chatgpt_profile_and_missing_oauth_fails_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "noxx.toml"
            cfg_path.write_text(
                '[paths]\nruntime_dir = ".rt"\n'
                '[tirion]\n'
                'binary = "tirion"\n'
                'provider_profile = "chatgpt-2"\n'
                'model = "gpt-6-luna"\n'
                'reasoning_effort = "high"\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.tirion.provider_profile, "chatgpt-2")
            self.assertEqual(cfg.tirion.model, "gpt-6-luna")
            self.assertEqual(cfg.tirion.reasoning_effort, "high")
            self.assertFalse(cfg.tirion_home_dir.is_relative_to(cfg.sandbox_home_dir))

            sb = SandboxRunner(
                cfg.sandbox_home_dir,
                require_os_sandbox=False,
                tirion_home=cfg.tirion_home_dir,
            )
            fake_no_oauth = root / "fake-tirion-no-oauth.py"
            fake_no_oauth.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "assert os.environ.get('HOME') == %r\n"
                "assert os.environ.get('TIRION_HOME') == %r\n"
                "assert '--build-provider-profile' in sys.argv and sys.argv[sys.argv.index('--build-provider-profile') + 1] == 'chatgpt-2'\n"
                "assert '--build-base-model' in sys.argv and sys.argv[sys.argv.index('--build-base-model') + 1] == 'gpt-6-luna'\n"
                "assert '--reasoning-effort' in sys.argv and sys.argv[sys.argv.index('--reasoning-effort') + 1] == 'high'\n"
                "print(json.dumps({'exit_classification': 'failure', 'error': 'No ChatGPT sign-in · sign in again'}))\n"
                "sys.exit(1)\n" % (str(cfg.tirion_home_dir), str(cfg.tirion_home_dir / '.tirion')),
                encoding="utf-8",
            )
            fake_no_oauth.chmod(0o755)
            cfg.tirion.binary = str(fake_no_oauth)
            res = TirionCliRunner(cfg.tirion, sandbox=sb, tirion_home=cfg.tirion_home_dir).run_repair(
                worktree_dir=root,
                prompt="hello",
                attempt=1,
            )
            self.assertEqual(res.exit_code, 1)
            self.assertEqual(res.outcome, "failure")
            self.assertIn("No ChatGPT sign-in", res.final_text)

    def test_single_attempt_and_unittest_verification_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "noxx.toml"
            cfg_path.write_text(
                '[tirion]\n'
                'binary = "tirion"\n'
                'provider_profile = "chatgpt-2"\n'
                'model = "gpt-6-luna"\n'
                'reasoning_effort = "high"\n'
                'max_repair_attempts = 1\n'
                '[verification]\n'
                'existing_test_command = ["python3", "-m", "unittest", "discover", "-s", "tests", "-v"]\n'
                'reproducer_command = ["python3", "-c", "pass"]\n'
                'timeout_seconds = 180\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.tirion.max_repair_attempts, 1)
            self.assertEqual(
                cfg.verification.existing_test_command,
                ["python3", "-m", "unittest", "discover", "-s", "tests", "-v"],
            )
            self.assertEqual(cfg.verification.reproducer_command[:2], ["python3", "-c"])

        repo_cfg_path = Path(__file__).resolve().parent.parent / "noxx.toml"
        if repo_cfg_path.exists():
            live_cfg = load_config(repo_cfg_path)
            self.assertEqual(live_cfg.tirion.provider_profile, "chatgpt-2")
            self.assertEqual(live_cfg.tirion.model, "gpt-6-luna")
            self.assertEqual(live_cfg.tirion.reasoning_effort, "high")
            self.assertEqual(live_cfg.tirion.max_repair_attempts, 1)
            self.assertEqual(live_cfg.verification.existing_test_command[1:4], ["-m", "unittest", "discover"])
            self.assertIn("unittest", " ".join(live_cfg.verification.reproducer_command))


if __name__ == "__main__":
    unittest.main()
