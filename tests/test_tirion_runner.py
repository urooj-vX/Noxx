from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from noxx.config import (
    GitHubConfig,
    NoxxConfig,
    PathsConfig,
    SandboxConfig,
    SonarQubeConfig,
    TirionConfig,
    VerificationConfig,
    load_config,
)
from noxx.logging_utils import RunLogger
from noxx.models import GitHubIssue, ReproducerArtifact, SonarResult, TriageResult
from noxx.reproducer_guard import ReproducerGuard
from noxx.roles.reproduce import capture_baseline_suite_evidence
from noxx.roles.repair import RepairRole
from noxx.sandbox import SandboxIsolationError, SandboxRunner
from noxx.tirion_runner import (
    TirionCliRunner,
    TirionRunResult,
    build_redacted_excerpt,
    redact_sensitive_text,
)



_REAL_POPEN = subprocess.Popen


def _hanging_popen(hang_timeout: float):
    """Phase 12.2.10: SandboxRunner now executes via contained `Popen` + bounded `wait`.

    Simulate a hung command with a REAL long-running process whose bounded wait expires, so the
    timeout path and containment's termination of the real process group are both exercised.
    """

    def _factory(cmd, **kwargs):
        if list(cmd)[:1] == ["/bin/ps"]:  # containment's own process enumeration stays real
            return _REAL_POPEN(cmd, **kwargs)
        proc = _REAL_POPEN(["/bin/sleep", "60"], **kwargs)
        real_wait = proc.wait
        calls = {"n": 0}

        def _wait(timeout=None):  # noqa: ASYNC109 - mirrors Popen.wait
            calls["n"] += 1
            if calls["n"] == 1:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=hang_timeout)
            return real_wait(timeout=timeout)

        proc.wait = _wait  # type: ignore[method-assign]
        return proc

    return _factory

class TirionRunnerTests(unittest.TestCase):
    def test_build_command_and_isolated_home_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sb = SandboxRunner(Path(tmp) / "sb", require_os_sandbox=False)
            cfg = TirionConfig(host_execution="test-double",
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

            res = TirionCliRunner(TirionConfig(host_execution="test-double", binary=str(fake_tirion)), sandbox=sb).run_repair(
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
                TirionConfig(host_execution="test-double", binary=str(bad_json_tirion)), sandbox=sb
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
                TirionConfig(host_execution="test-double", binary=str(err_json_tirion)), sandbox=sb
            ).run_repair(worktree_dir=root, prompt="hello", attempt=1)
            self.assertEqual(err_res.exit_code, 1)
            self.assertEqual(err_res.outcome, "failure")
            self.assertEqual(err_res.session_id, "sess_1")
            self.assertEqual(err_res.final_text, "auth failed")

            missing_res = TirionCliRunner(
                TirionConfig(host_execution="test-double", binary="/nonexistent/tirion"), sandbox=sb
            ).run_repair(worktree_dir=root, prompt="hello", attempt=1)
            self.assertEqual(missing_res.exit_code, 127)
            self.assertEqual(missing_res.outcome, "binary_not_found")

    def test_tirion_subprocess_timeout_returns_143(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            runner = TirionCliRunner(TirionConfig(host_execution="test-double", binary="tirion", timeout_seconds=5), sandbox=sb)
            with patch("noxx.sandbox.subprocess.Popen", side_effect=_hanging_popen(35)):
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
            runner = TirionCliRunner(TirionConfig(host_execution="test-double", binary="tirion"), sandbox=sb)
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
            self.assertEqual(cfg.tirion.host_execution, "refuse")  # U10: noxx.toml can never enable host Tirion
            cfg.tirion.binary = str(fake_no_oauth)
            cfg.tirion.host_execution = "test-double"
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

    def test_redacts_secrets_from_tirion_excerpts_and_distinguishes_cli_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            bare_ok = root / "bare-ok.py"
            bare_ok.write_text(f"#!{sys.executable}\nprint('finished')\n", encoding="utf-8")
            bare_ok.chmod(0o755)
            res = TirionCliRunner(TirionConfig(host_execution="test-double", binary=str(bare_ok)), sandbox=sb).run_repair(
                worktree_dir=root,
                prompt="hello",
                attempt=1,
            )
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.outcome, "cli_completed")

        saved_gh = os.environ.get("GH_TOKEN")
        try:
            os.environ["GH_TOKEN"] = "super_secret_runtime_token_value"
            raw = (
                "Edit blocked; Bearer eyJhbGciOi.secret123; "
                "ghp_1234567890abcdef token=abc123xyz99 "
                "runtime=super_secret_runtime_token_value"
            )
            redacted = redact_sensitive_text(raw)
            self.assertNotIn("eyJhbGciOi", redacted)
            self.assertNotIn("ghp_1234567890abcdef", redacted)
            self.assertNotIn("abc123xyz99", redacted)
            self.assertNotIn("super_secret_runtime_token_value", redacted)
            self.assertIn("Edit blocked", redacted)
            excerpt = build_redacted_excerpt("  line1\n\n  " + raw, max_chars=50)
            self.assertLessEqual(len(excerpt), 50)
            self.assertTrue(excerpt.endswith("..."))
        finally:
            if saved_gh is None:
                os.environ.pop("GH_TOKEN", None)
            else:
                os.environ["GH_TOKEN"] = saved_gh

    def test_repair_role_does_not_mark_zero_exit_noop_as_success_and_logs_excerpt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wt = root / "wt"
            wt.mkdir()
            (wt / "calc.py").write_text("VALUE = 1\n", encoding="utf-8")
            (wt / "test_calc.py").write_text(
                "import unittest\nimport calc\n\n"
                "class CalcTests(unittest.TestCase):\n"
                "    def test_value_is_int(self) -> None:\n"
                "        self.assertIsInstance(calc.VALUE, int)\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "init", "-b", "main"], cwd=wt, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=wt, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=wt, check=True)
            subprocess.run(["git", "add", "."], cwd=wt, check=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=wt, check=True, capture_output=True)

            repro_dir = root / "repro"
            guard = ReproducerGuard(repro_dir)
            repro_path, sha = guard.write_and_lock(1, "assert False\n", worktree_dir=wt)
            repro = ReproducerArtifact(
                path=str(repro_path),
                sha256=sha,
                baseline_commit=subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, capture_output=True, text=True, check=True).stdout.strip(),  # Phase 12.2.10: real baseline HEAD (test-integrity reads the baseline Git tree)
                baseline_failed=True,
                baseline_output="AssertionError",
            )
            issue = GitHubIssue(number=1, title="Bug", body="Details")
            triage = TriageResult(actionable=True, summary="bug", reason="ok")
            # A real unittest suite (inventory-capable) and its baseline evidence, captured on the
            # unpatched baseline with the production capture function.
            pass_verification = VerificationConfig(
                existing_test_command=[sys.executable, "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"],
                reproducer_command=[sys.executable, "-c", "import sys; sys.exit(0)"],
            )
            repro_ok = ReproducerArtifact(
                **{
                    **repro.__dict__,
                    **capture_baseline_suite_evidence(
                        pass_verification,
                        SandboxRunner(root / "sb-base", require_os_sandbox=False),
                        issue_number=1,
                        worktree_dir=wt,
                    ),
                }
            )

            class _NoopZeroExitAgent:
                def run_repair(self, *, worktree_dir: Path, prompt: str, attempt: int) -> TirionRunResult:  # noqa: ARG002
                    return TirionRunResult(
                        exit_code=0,
                        outcome="success",
                        final_text="Blocked by lease; Bearer secret_tok_987654. No files changed.",
                        session_id="sess_noop",
                    )

            class _PassingSonar:
                def check_quality_gate(self, *, worktree_dir: Path, branch_name: str) -> SonarResult:  # noqa: ARG002
                    return SonarResult(executed=True, passed=True, status="OK")

            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            cfg = NoxxConfig(
                github=GitHubConfig(fork_repo="o/f", issue_repo="o/f"),
                paths=PathsConfig(target_repo_dir=wt, runtime_dir=root / "rt"),
                tirion=TirionConfig(host_execution="test-double", max_repair_attempts=1),
                sandbox=SandboxConfig(require_os_sandbox=False),
                verification=VerificationConfig(
                    existing_test_command=[sys.executable, "-c", "import sys; sys.exit(1)"],
                    reproducer_command=[sys.executable, "-c", "import sys; sys.exit(1)"],
                ),
                sonarqube=SonarQubeConfig(enabled=True, project_key="k"),
            )
            logger = RunLogger(root / "logs", "noop-test")
            role = RepairRole(
                config=cfg,
                tirion=_NoopZeroExitAgent(),
                guard=guard,
                sandbox=sb,
                sonar=_PassingSonar(),
                logger=logger,
            )
            attempts = role.run(issue, triage, repro, worktree_dir=wt, branch_name="noxx/issue-1")
            self.assertEqual(len(attempts), 1)
            rec = attempts[0]
            self.assertEqual(rec.tirion_exit_code, 0)
            self.assertEqual(rec.cli_outcome, "success")
            self.assertEqual(rec.repair_outcome, "no_patch_applied")
            self.assertEqual(rec.tirion_outcome, "no_patch_applied")
            self.assertFalse(rec.patch_applied)
            self.assertNotIn("secret_tok_987654", rec.tirion_excerpt)
            self.assertIn("Blocked by lease", rec.tirion_excerpt)
            self.assertIn("patch_applied=False", rec.feedback)
            self.assertIn("Tirion response excerpt:", rec.feedback)

            logged_lines = logger.run_log_path.read_text(encoding="utf-8").splitlines()
            finished_details = [
                d for d in ( __import__("json").loads(ln) for ln in logged_lines )
                if d.get("event") == "tirion_repair_finished"
            ][0]["details"]
            self.assertFalse(finished_details["patch_applied"])
            self.assertEqual(finished_details["cli_outcome"], "success")
            self.assertEqual(finished_details["repair_outcome"], "no_patch_applied")
            self.assertNotIn("secret_tok_987654", finished_details["tirion_excerpt"])

            # Verify both patched outcome classifications too
            class _PatchingAgent:
                def run_repair(self, *, worktree_dir: Path, prompt: str, attempt: int) -> TirionRunResult:  # noqa: ARG002
                    (worktree_dir / "calc.py").write_text("VALUE = 2\n", encoding="utf-8")
                    return TirionRunResult(exit_code=0, outcome="success", final_text="fixed", session_id="sess_ok")

            role_fail_ver = RepairRole(
                config=cfg,
                tirion=_PatchingAgent(),
                guard=guard,
                sandbox=sb,
                sonar=_PassingSonar(),
                logger=logger,
            )
            fail_attempts = role_fail_ver.run(issue, triage, repro, worktree_dir=wt, branch_name="noxx/issue-1")
            self.assertTrue(fail_attempts[0].patch_applied)
            self.assertEqual(fail_attempts[0].repair_outcome, "patch_failed_verification")

            cfg_pass = NoxxConfig(
                github=cfg.github,
                paths=cfg.paths,
                tirion=cfg.tirion,
                sandbox=cfg.sandbox,
                verification=pass_verification,
                sonarqube=cfg.sonarqube,
            )
            role_ok = RepairRole(
                config=cfg_pass,
                tirion=_PatchingAgent(),
                guard=guard,
                sandbox=sb,
                sonar=_PassingSonar(),
                logger=logger,
            )
            ok_attempts = role_ok.run(issue, triage, repro_ok, worktree_dir=wt, branch_name="noxx/issue-1")
            self.assertTrue(ok_attempts[0].patch_applied)
            self.assertEqual(ok_attempts[0].repair_outcome, "verified_fix")


if __name__ == "__main__":
    unittest.main()
