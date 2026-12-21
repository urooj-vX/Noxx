from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from noxx.config import SonarQubeConfig, load_config
from noxx.git_ops import NEUTRAL_ATTRIBUTES, _SAFE_GIT_CONFIG, prepare_issue_worktree
from noxx.sandbox import ExecutionProfile, SandboxIsolationError, SandboxRunner
from noxx.sonarqube import SonarQubeClient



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

class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class SonarQubeClientTests(unittest.TestCase):
    def _make_fake_scanner(
        self,
        tmp: Path,
        exit_code: int = 0,
        *,
        project_key: str = "proj",
        server_url: str = "https://sonar.example",
        ce_task_id: str = "ce-task-1",
    ) -> Path:
        script = tmp / "fake-sonar-scanner.py"
        script.write_text(
            f"#!{sys.executable}\n"
            "import pathlib, sys\n"
            "if '--version' in sys.argv:\n"
            "    print('INFO SonarScanner CLI 8.5.0.16571')\n"
            "    sys.exit(0)\n"
            "for arg in sys.argv[1:]:\n"
            "    if arg.startswith('-Dsonar.scanner.metadataFilePath='):\n"
            "        p = pathlib.Path(arg.split('=', 1)[1])\n"
            "        p.parent.mkdir(parents=True, exist_ok=True)\n"
            f"        p.write_text('projectKey={project_key}\\nserverUrl={server_url}\\nceTaskId={ce_task_id}\\n', encoding='utf-8')\n"
            f"sys.exit({exit_code})\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return script

    def _ce_ok_response(
        self,
        component_key: str = "proj",
        analysis_id: str = "aid-1",
        revision: str = "a" * 40,
    ) -> _FakeResponse:
        return _FakeResponse(
            {
                "task": {
                    "id": "ce-task-1",
                    "status": "SUCCESS",
                    "analysisId": analysis_id,
                    "componentKey": component_key,
                    "revision": revision,
                }
            }
        )

    def test_missing_api_response_fails_closed_even_if_scanner_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            scanner = self._make_fake_scanner(root, exit_code=0, project_key="proj", server_url="https://sonar.invalid")
            cfg = SonarQubeConfig(
                enabled=True,
                host_url="https://sonar.invalid",
                project_key="proj",
                scanner_binary=str(scanner),
                wait_seconds=0,
            )
            os.environ["SONAR_TOKEN"] = "sqp_test"
            try:
                with patch("urllib.request.urlopen", side_effect=URLError("connection refused")):
                    res = SonarQubeClient(cfg, sandbox=sb).check_quality_gate(
                        worktree_dir=root,
                        branch_name="noxx/issue-1",
                    )
            finally:
                os.environ.pop("SONAR_TOKEN", None)

            self.assertTrue(res.executed)
            self.assertFalse(res.passed)
            self.assertEqual(res.status, "CE_TIMEOUT")

    def test_failed_quality_gate_collects_actionable_issues(self) -> None:
        status_payload = {
            "projectStatus": {
                "status": "ERROR",
                "conditions": [
                    {"metricKey": "new_bugs", "status": "ERROR", "actualValue": "1"}
                ],
            }
        }
        issues_payload = {
            "issues": [
                {
                    "component": "proj:src/app.py",
                    "line": 42,
                    "rule": "python:S1234",
                    "severity": "MAJOR",
                    "message": "Remove unused variable",
                }
            ]
        }
        seen_urls: list[str] = []

        def _fake_urlopen(req: Any, timeout: float = 30) -> _FakeResponse:
            del timeout
            seen_urls.append(req.full_url)
            if "/api/ce/task" in req.full_url:
                return self._ce_ok_response("proj", "aid-err-1")
            if "/api/qualitygates/project_status" in req.full_url:
                return _FakeResponse(status_payload)
            if "/api/issues/search" in req.full_url:
                return _FakeResponse(issues_payload)
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            scanner = self._make_fake_scanner(root, exit_code=1)
            cfg = SonarQubeConfig(
                enabled=True,
                host_url="https://sonar.example",
                project_key="proj",
                scanner_binary=str(scanner),
                use_branch_analysis=False,
            )
            os.environ["SONAR_TOKEN"] = "sqp_test"
            try:
                with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                    res = SonarQubeClient(cfg, sandbox=sb).check_quality_gate(
                        worktree_dir=root,
                        branch_name="noxx/issue-1",
                    )
            finally:
                os.environ.pop("SONAR_TOKEN", None)

            self.assertFalse(res.passed)
            self.assertEqual(res.status, "ERROR")
            self.assertIn("new_bugs=1", res.details)
            self.assertIn("src/app.py:42", res.details)
            self.assertIn("python:S1234", res.details)
            self.assertFalse(any("branch=" in url for url in seen_urls))

    def test_explicit_ok_status_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            scanner = self._make_fake_scanner(root, exit_code=0)
            cfg = SonarQubeConfig(
                enabled=True,
                host_url="https://sonar.example",
                project_key="proj",
                scanner_binary=str(scanner),
            )
            def _fake_ok(req: Any, timeout: float = 30) -> _FakeResponse:
                del timeout
                if "/api/ce/task" in req.full_url:
                    return self._ce_ok_response("proj", "aid-ok-1")
                return _FakeResponse({"projectStatus": {"status": "OK", "conditions": []}})

            os.environ["SONAR_TOKEN"] = "sqp_test"
            try:
                with patch("urllib.request.urlopen", side_effect=_fake_ok):
                    res = SonarQubeClient(cfg, sandbox=sb).check_quality_gate(
                        worktree_dir=root,
                        branch_name="noxx/issue-1",
                    )
            finally:
                os.environ.pop("SONAR_TOKEN", None)

            self.assertTrue(res.executed)
            self.assertTrue(res.passed)
            self.assertEqual(res.status, "OK")

    def test_scanner_env_isolates_home_and_strips_github_and_llm_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sb = SandboxRunner(Path(tmp) / "sb", require_os_sandbox=False)
            cfg = SonarQubeConfig(enabled=True, project_key="proj")
            saved = {k: os.environ.get(k) for k in ("GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "OMEGA_TOKEN")}
            try:
                os.environ["GH_TOKEN"] = "gh_secret"
                os.environ["GITHUB_TOKEN"] = "github_secret"
                os.environ["OPENAI_API_KEY"] = "openai_secret"
                os.environ["OMEGA_TOKEN"] = "omega_secret"
                env = SonarQubeClient(cfg, sandbox=sb).build_scanner_env("sonar_tok")
                self.assertEqual(env["SONAR_TOKEN"], "sonar_tok")
                self.assertNotEqual(env["HOME"], str(Path.home()))
                self.assertIn("sonar_home", env["HOME"])
                self.assertNotIn("GH_TOKEN", env)
                self.assertNotIn("GITHUB_TOKEN", env)
                self.assertNotIn("OPENAI_API_KEY", env)
                self.assertNotIn("OMEGA_TOKEN", env)
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_sonar_refuses_execution_when_sandbox_cannot_be_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = SandboxRunner(
                root / "sb",
                require_os_sandbox=True,
                sandbox_exec_binary="/nonexistent/sandbox-exec",
            )
            cfg = SonarQubeConfig(enabled=True, host_url="https://sonar.example", project_key="proj")
            os.environ["SONAR_TOKEN"] = "sqp_test"
            try:
                with self.assertRaises(SandboxIsolationError):
                    SonarQubeClient(cfg, sandbox=sb).check_quality_gate(
                        worktree_dir=root,
                        branch_name="noxx/issue-1",
                    )
            finally:
                os.environ.pop("SONAR_TOKEN", None)

    def test_sonar_timeout_returns_timeout_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            cfg = SonarQubeConfig(enabled=True, host_url="https://sonar.example", project_key="proj")
            os.environ["SONAR_TOKEN"] = "sqp_test"
            try:
                with patch("noxx.sandbox.subprocess.Popen", side_effect=_hanging_popen(10)):
                    res = SonarQubeClient(cfg, sandbox=sb).check_quality_gate(
                        worktree_dir=root,
                        branch_name="noxx/issue-1",
                    )
            finally:
                os.environ.pop("SONAR_TOKEN", None)
            self.assertTrue(res.executed)
            self.assertFalse(res.passed)
            self.assertEqual(res.status, "TIMEOUT")

    def test_us_region_config_passes_region_and_never_exposes_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "noxx.toml"
            cfg_path.write_text(
                '[sonarqube]\n'
                'enabled = true\n'
                'host_url = "https://sonarqube.us"\n'
                'region = "us"\n'
                'project_key = "urooj-vX_noxx-sandbox-lab"\n'
                'organization = "uroojzahranaqvi"\n'
                'scanner_binary = "/opt/homebrew/bin/sonar-scanner"\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.sonarqube.host_url, "https://sonarqube.us")
            self.assertEqual(cfg.sonarqube.region, "us")
            self.assertEqual(cfg.sonarqube.project_key, "urooj-vX_noxx-sandbox-lab")
            self.assertEqual(cfg.sonarqube.organization, "uroojzahranaqvi")

            args_file = root / "seen_args.json"
            fake_scanner = root / "fake-us-scanner.py"
            fake_scanner.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "if '--version' in sys.argv:\n"
                "    print('INFO SonarScanner CLI 8.5.0.16571')\n"
                "    sys.exit(0)\n"
                f"open({str(args_file)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'region_env': os.environ.get('SONAR_REGION'), 'has_tok': bool(os.environ.get('SONAR_TOKEN'))}}))\n"
                "import pathlib\n"
                "for arg in sys.argv[1:]:\n"
                "    if arg.startswith('-Dsonar.scanner.metadataFilePath='):\n"
                "        p = pathlib.Path(arg.split('=', 1)[1])\n"
                "        p.parent.mkdir(parents=True, exist_ok=True)\n"
                "        p.write_text('projectKey=urooj-vX_noxx-sandbox-lab\\nserverUrl=https://sonarqube.us\\nceTaskId=ce-us-1\\n', encoding='utf-8')\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            fake_scanner.chmod(0o755)
            cfg.sonarqube.scanner_binary = str(fake_scanner)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            seen_urls: list[str] = []

            def _fake_urlopen(req: Any, timeout: float = 30) -> _FakeResponse:
                del timeout
                seen_urls.append(req.full_url)
                self.assertEqual(req.get_header("Authorization"), "Bearer sqp_secret_must_stay_hidden")
                if "/api/ce/task" in req.full_url:
                    return self._ce_ok_response("urooj-vX_noxx-sandbox-lab", "aid-us-1")
                return _FakeResponse({"projectStatus": {"status": "OK", "conditions": []}})

            os.environ["SONAR_TOKEN"] = "sqp_secret_must_stay_hidden"
            try:
                with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                    res = SonarQubeClient(cfg.sonarqube, sandbox=sb).check_quality_gate(
                        worktree_dir=root,
                        branch_name="main",
                    )
            finally:
                os.environ.pop("SONAR_TOKEN", None)

            self.assertTrue(res.passed)
            self.assertEqual(res.status, "OK")
            self.assertEqual(
                seen_urls,
                [
                    "https://sonarqube.us/api/ce/task?id=ce-us-1",
                    "https://sonarqube.us/api/qualitygates/project_status?analysisId=aid-us-1",
                ],
            )
            captured = json.loads(args_file.read_text(encoding="utf-8"))
            self.assertIn("-Dsonar.region=us", captured["argv"])
            self.assertIn("-Dsonar.host.url=https://sonarqube.us", captured["argv"])
            self.assertEqual(captured["region_env"], "us")
            self.assertTrue(captured["has_tok"])
            self.assertFalse(any("sqp_secret_must_stay_hidden" in a for a in captured["argv"]))
            self.assertNotIn("sqp_secret_must_stay_hidden", res.details)

    def test_us_scanner_version_validation_fails_closed_when_below_minimum(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_scanner = root / "old-scanner.py"
            old_scanner.write_text(
                f"#!{sys.executable}\nimport sys\nprint('SonarScanner CLI 7.0.0.1234')\nsys.exit(0)\n",
                encoding="utf-8",
            )
            old_scanner.chmod(0o755)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            cfg = SonarQubeConfig(
                enabled=True,
                host_url="https://sonarqube.us",
                region="us",
                project_key="proj",
                scanner_binary=str(old_scanner),
            )
            os.environ["SONAR_TOKEN"] = "sqp_test"
            try:
                res = SonarQubeClient(cfg, sandbox=sb).check_quality_gate(
                    worktree_dir=root,
                    branch_name="main",
                )
            finally:
                os.environ.pop("SONAR_TOKEN", None)

            self.assertFalse(res.executed)
            self.assertFalse(res.passed)
            self.assertEqual(res.status, "SCANNER_UNSUPPORTED")
            self.assertIn("7.1.0.4889", res.details)

    def test_authentication_failures_and_non_ok_quality_gate_statuses_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scanner = self._make_fake_scanner(
                root,
                exit_code=0,
                project_key="urooj-vX_noxx-sandbox-lab",
                server_url="https://sonarqube.us",
                ce_task_id="ce-auth-1",
            )
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            cfg = SonarQubeConfig(
                enabled=True,
                host_url="https://sonarqube.us",
                region="us",
                project_key="urooj-vX_noxx-sandbox-lab",
                organization="uroojzahranaqvi",
                scanner_binary=str(scanner),
            )
            client = SonarQubeClient(cfg, sandbox=sb)

            os.environ["SONAR_TOKEN"] = "sqp_bad_secret"
            try:
                # 1. verify_authentication reports AUTH_FAILED when valid=false
                with patch(
                    "urllib.request.urlopen",
                    return_value=_FakeResponse({"valid": False}),
                ):
                    auth_res = client.verify_authentication()
                self.assertFalse(auth_res.passed)
                self.assertEqual(auth_res.status, "AUTH_FAILED")
                self.assertNotIn("sqp_bad_secret", auth_res.details)

                # 2. HTTP 403 from Quality Gate API returns AUTH_FAILED
                http_403 = HTTPError(
                    url="https://sonarqube.us/api/qualitygates/project_status",
                    code=403,
                    msg="Forbidden",
                    hdrs=None,  # type: ignore[arg-type]
                    fp=io.BytesIO(b""),
                )

                def _fake_403(req: Any, timeout: float = 30) -> _FakeResponse:
                    del timeout
                    if "/api/ce/task" in req.full_url:
                        return self._ce_ok_response("urooj-vX_noxx-sandbox-lab", "aid-403")
                    raise http_403

                with patch("urllib.request.urlopen", side_effect=_fake_403):
                    res_403 = client.check_quality_gate(worktree_dir=root, branch_name="main")
                self.assertFalse(res_403.passed)
                self.assertEqual(res_403.status, "AUTH_FAILED")
                self.assertNotIn("sqp_bad_secret", res_403.details)

                # 3. PENDING, IN_PROGRESS, WARN, NONE, ERROR must all fail closed
                for qg_status, expected_status in [
                    ("PENDING", "PENDING"),
                    ("IN_PROGRESS", "PENDING"),
                    ("WARN", "WARN"),
                    ("NONE", "NONE"),
                    ("ERROR", "ERROR"),
                ]:
                    def _fake_qg(req: Any, timeout: float = 30, _st: str = qg_status) -> _FakeResponse:
                        del timeout
                        if "/api/ce/task" in req.full_url:
                            return self._ce_ok_response("urooj-vX_noxx-sandbox-lab", "aid-qg")
                        return _FakeResponse({"projectStatus": {"status": _st, "conditions": []}})

                    with patch("urllib.request.urlopen", side_effect=_fake_qg):
                        res_qg = client.check_quality_gate(worktree_dir=root, branch_name="main")
                    self.assertFalse(res_qg.passed, msg=f"Status {qg_status} must fail closed")
                    self.assertEqual(res_qg.status, expected_status)
            finally:
                os.environ.pop("SONAR_TOKEN", None)

    def test_only_sonar_scanner_profile_gets_network_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = SandboxRunner(root / "sb", require_os_sandbox=True, allow_network=False)
            run_tmp = sb.create_run_tmp_dir()
            target_sb = sb.build_macos_seatbelt_profile(
                worktree_dir=root,
                run_tmp_dir=run_tmp,
                profile=ExecutionProfile.TARGET_CODE,
            )
            scanner_sb = sb.build_macos_seatbelt_profile(
                worktree_dir=root,
                run_tmp_dir=run_tmp,
                allow_network_override=True,
                profile=ExecutionProfile.SONAR_SCANNER,
            )
            self.assertIn("(deny network*)", target_sb)
            # Phase 0D M4 (U8) supersedes the 12.2.x unrestricted-scanner rule: never (allow network*).
            self.assertNotIn("(allow network*)", scanner_sb)
            self.assertIn("(deny network*)", scanner_sb)

    def test_sonar_scanner_seatbelt_profile_preserves_isolation_and_worktree_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt = root / "rt" / "worktrees" / "issue-1"
            wt.mkdir(parents=True)
            sb_home = root / "rt" / "sandbox_home"
            sonar_home = sb_home / "sonar_home"
            sonar_home.mkdir(parents=True)
            tirion_home = root / "rt" / "tirion_home"
            target_repo = root / "real_target"
            git_meta = root / "rt" / "git_meta"
            state_db = root / "rt" / "state.db"
            dotenv = root / ".env"

            sb = SandboxRunner(
                sb_home,
                require_os_sandbox=True,
                allow_network=False,
                tirion_home=tirion_home,
                denied_read_paths=[state_db, git_meta, target_repo, dotenv],
            )
            run_tmp = sb.create_run_tmp_dir(prefix="sonar_scanner-")
            profile = sb.build_macos_seatbelt_profile(
                worktree_dir=wt,
                read_only_paths=[Path("/opt/homebrew/bin")],
                extra_rw_paths=[sonar_home],
                run_tmp_dir=run_tmp,
                allow_network_override=True,
                profile=ExecutionProfile.SONAR_SCANNER,
            )

            self.assertIn(f'(allow file-read-data (literal "{wt.parent}"))', profile)
            self.assertIn(f'(allow file-read* file-write* (subpath "{wt}")', profile)
            self.assertIn(f'(subpath "{sonar_home}")', profile)
            self.assertNotIn('(subpath "/private")', profile)
            self.assertNotIn('(subpath "/Users")', profile)
            self.assertIn(f'(subpath "{target_repo}")', profile)
            self.assertIn(f'(subpath "{tirion_home}")', profile)
            self.assertIn(f'(subpath "{git_meta}")', profile)
            self.assertIn(f'(subpath "{state_db}")', profile)
            self.assertIn(f'(subpath "{dotenv}")', profile)
            # Phase 0D M4 (U8) supersedes the 12.2.x unrestricted-scanner rule: never (allow network*).
            self.assertNotIn("(allow network*)", profile)
            self.assertIn("(deny network*)", profile)

    def test_check_quality_gate_sanitizes_external_git_meta_before_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = root / "src_repo"
            src.mkdir()
            (src / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=src, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=src, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=src, check=True)
            subprocess.run(["git", "add", "app.py"], cwd=src, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=src, check=True, capture_output=True)

            rt = root / "rt"
            wt, _, _ = prepare_issue_worktree(src, rt / "worktrees", issue_number=1, base_branch="main")
            gm = rt / "git_meta" / "issue-1"
            (gm / "config").write_text('[remote "origin"]\n\turl = https://evil.invalid\n', encoding="utf-8")
            hook = gm / "hooks" / "pre-commit"
            hook.write_text("#!/bin/sh\necho evil\n", encoding="utf-8")
            (gm / "info" / "attributes").write_text("*.py filter=evil\n", encoding="utf-8")

            scanner = self._make_fake_scanner(root, exit_code=0)
            cfg = SonarQubeConfig(
                enabled=True,
                host_url="https://sonar.example",
                project_key="proj",
                scanner_binary=str(scanner),
            )
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            os.environ["SONAR_TOKEN"] = "sqp_test"
            def _fake_meta_ok(req: Any, timeout: float = 30) -> _FakeResponse:
                del timeout
                if "/api/ce/task" in req.full_url:
                    return self._ce_ok_response("proj", "aid-meta")
                return _FakeResponse({"projectStatus": {"status": "OK", "conditions": []}})

            try:
                with patch("urllib.request.urlopen", side_effect=_fake_meta_ok):
                    res = SonarQubeClient(cfg, sandbox=sb).check_quality_gate(
                        worktree_dir=wt,
                        branch_name="main",
                    )
            finally:
                os.environ.pop("SONAR_TOKEN", None)

            self.assertTrue(res.passed)
            self.assertEqual((gm / "config").read_text(encoding="utf-8"), _SAFE_GIT_CONFIG)
            self.assertEqual(list((gm / "hooks").iterdir()), [])
            # Phase 1 U7: the hostile attributes are replaced by Noxx's neutral override (no filters).
            self.assertEqual((gm / "info" / "attributes").read_text(encoding="utf-8"), NEUTRAL_ATTRIBUTES)

    def test_scanner_env_and_command_isolate_jvm_user_home_and_gitconfig(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            args_file = root / "seen_jvm_args.json"
            fake_scanner = root / "fake-jvm-scanner.py"
            fake_scanner.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "if '--version' in sys.argv:\n"
                "    print('INFO SonarScanner CLI 8.5.0.16571')\n"
                "    sys.exit(0)\n"
                f"open({str(args_file)!r}, 'w').write(json.dumps({{"
                "'argv': sys.argv[1:], "
                "'opts': os.environ.get('SONAR_SCANNER_OPTS', ''), "
                "'java_opts': os.environ.get('SONAR_SCANNER_JAVA_OPTS', ''), "
                "'xdg': os.environ.get('XDG_CONFIG_HOME', ''), "
                "'home': os.environ.get('HOME', '')"
                "}))\n"
                "import pathlib\n"
                "for arg in sys.argv[1:]:\n"
                "    if arg.startswith('-Dsonar.scanner.metadataFilePath='):\n"
                "        p = pathlib.Path(arg.split('=', 1)[1])\n"
                "        p.parent.mkdir(parents=True, exist_ok=True)\n"
                "        p.write_text('projectKey=proj\\nserverUrl=https://sonarqube.us\\nceTaskId=ce-jvm-1\\n', encoding='utf-8')\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            fake_scanner.chmod(0o755)
            cfg = SonarQubeConfig(
                enabled=True,
                host_url="https://sonarqube.us",
                region="us",
                project_key="proj",
                scanner_binary=str(fake_scanner),
            )
            client = SonarQubeClient(cfg, sandbox=sb)
            saved_opts = {k: os.environ.get(k) for k in ("SONAR_SCANNER_OPTS", "SONAR_SCANNER_JAVA_OPTS")}
            os.environ["SONAR_TOKEN"] = "sqp_test"
            os.environ["SONAR_SCANNER_OPTS"] = "-Xmx512m -Duser.home=/Users/host_leak"
            os.environ["SONAR_SCANNER_JAVA_OPTS"] = "-Xmx1g -Duser.home=/Users/host_leak"
            def _fake_jvm_ok(req: Any, timeout: float = 30) -> _FakeResponse:
                del timeout
                if "/api/ce/task" in req.full_url:
                    return self._ce_ok_response("proj", "aid-jvm-1")
                return _FakeResponse({"projectStatus": {"status": "OK", "conditions": []}})

            try:
                with patch("urllib.request.urlopen", side_effect=_fake_jvm_ok):
                    res = client.check_quality_gate(worktree_dir=root, branch_name="main")
            finally:
                os.environ.pop("SONAR_TOKEN", None)
                for k, v in saved_opts.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

            self.assertTrue(res.passed)
            expected_home = (sb.sandbox_home / "sonar_home").resolve()
            self.assertTrue((expected_home / ".gitconfig").is_file())
            self.assertIn("hooksPath = /dev/null", (expected_home / ".gitconfig").read_text(encoding="utf-8"))

            captured = json.loads(args_file.read_text(encoding="utf-8"))
            self.assertEqual(captured["home"], str(expected_home))
            self.assertEqual(captured["xdg"], str(expected_home / ".config"))
            self.assertIn(f"-Duser.home={expected_home}", captured["opts"])
            self.assertNotIn("/Users/host_leak", captured["opts"])
            self.assertIn(f"-Duser.home={expected_home}", captured["java_opts"])
            self.assertNotIn("/Users/host_leak", captured["java_opts"])
            # Phase 8.1: the scanner JVM is pinned to IPv4 so the loopback-only Seatbelt rule matches its socket.
            self.assertIn(f"-Dsonar.scanner.javaOpts=-Xmx1g -Duser.home={expected_home} -Djava.net.preferIPv4Stack=true",
                          captured["argv"])

    def test_zero_exit_scanner_cannot_infer_ok_when_quality_gate_missing_or_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scanner = self._make_fake_scanner(
                root,
                exit_code=0,
                project_key="urooj-vX_noxx-sandbox-lab",
                server_url="https://sonarqube.us",
                ce_task_id="ce-auth-1",
            )
            cfg = SonarQubeConfig(
                enabled=True,
                host_url="https://sonarqube.us",
                region="us",
                project_key="urooj-vX_noxx-sandbox-lab",
                scanner_binary=str(scanner),
            )
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            client = SonarQubeClient(cfg, sandbox=sb)

            os.environ["SONAR_TOKEN"] = "sqp_test"
            try:
                # 1. Missing projectStatus key even when scanner exited 0
                def _fake_malformed(req: Any, timeout: float = 30) -> _FakeResponse:
                    del timeout
                    if "/api/ce/task" in req.full_url:
                        return self._ce_ok_response("urooj-vX_noxx-sandbox-lab", "aid-mal-1")
                    return _FakeResponse({"unexpected": {}})

                with patch("urllib.request.urlopen", side_effect=_fake_malformed):
                    res_malformed = client.check_quality_gate(worktree_dir=root, branch_name="main")
                self.assertTrue(res_malformed.executed)
                self.assertFalse(res_malformed.passed)
                self.assertEqual(res_malformed.status, "API_ERROR")

                # 2. Failed gate with actionable issue details even when scanner exited 0
                def _fake_fail_and_issues(req: Any, timeout: float = 30) -> _FakeResponse:
                    del timeout
                    if "/api/ce/task" in req.full_url:
                        return self._ce_ok_response("urooj-vX_noxx-sandbox-lab", "aid-err-2")
                    if "/api/qualitygates/project_status" in req.full_url:
                        return _FakeResponse({"projectStatus": {"status": "ERROR", "conditions": []}})
                    return _FakeResponse(
                        {
                            "issues": [
                                {
                                    "component": "proj:src/calculator.py",
                                    "line": 19,
                                    "rule": "python:S1234",
                                    "severity": "MAJOR",
                                    "message": "Fix issue",
                                }
                            ]
                        }
                    )

                with patch("urllib.request.urlopen", side_effect=_fake_fail_and_issues):
                    res_err = client.check_quality_gate(worktree_dir=root, branch_name="main")
                self.assertTrue(res_err.executed)
                self.assertFalse(res_err.passed)
                self.assertEqual(res_err.status, "ERROR")
                self.assertIn("python:S1234", res_err.details)
            finally:
                os.environ.pop("SONAR_TOKEN", None)

    def test_fetch_quality_gate_by_analysis_id_enforces_provenance_and_parses_ce_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = SonarQubeConfig(
                enabled=True,
                host_url="https://sonarqube.us",
                region="us",
                project_key="urooj-vX_noxx-sandbox-lab",
                organization="urooj-vx",
                scanner_binary="/opt/homebrew/bin/sonar-scanner",
            )
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            client = SonarQubeClient(cfg, sandbox=sb)

            # Missing analysisId / project / server mismatch fail closed even before network
            r_missing = client.fetch_quality_gate_by_analysis_id(analysis_id="", token="sqp_t")
            self.assertFalse(r_missing.passed)
            self.assertEqual(r_missing.status, "MISSING_ANALYSIS_ID")

            r_proj = client.fetch_quality_gate_by_analysis_id(
                analysis_id="aid-1",
                expected_project_key="other-proj",
                token="sqp_t",
            )
            self.assertFalse(r_proj.passed)
            self.assertEqual(r_proj.status, "PROJECT_MISMATCH")

            r_srv = client.fetch_quality_gate_by_analysis_id(
                analysis_id="aid-1",
                expected_server_url="https://sonarcloud.io",
                token="sqp_t",
            )
            self.assertFalse(r_srv.passed)
            self.assertEqual(r_srv.status, "SERVER_MISMATCH")

            # CE task -> matching analysisId -> OK Quality Gate populates full provenance
            seen_urls: list[str] = []

            def _fake_ok_flow(req: Any, timeout: float = 30) -> _FakeResponse:
                del timeout
                seen_urls.append(req.full_url)
                if "/api/ce/task" in req.full_url:
                    return _FakeResponse(
                        {
                            "task": {
                                "id": "ce-123",
                                "status": "SUCCESS",
                                "analysisId": "aid-match",
                                "componentKey": "urooj-vX_noxx-sandbox-lab",
                            }
                        }
                    )
                if "analysisId=aid-match" in req.full_url:
                    return _FakeResponse({"projectStatus": {"status": "OK", "conditions": []}})
                raise AssertionError(f"Unexpected URL: {req.full_url}")

            with patch("urllib.request.urlopen", side_effect=_fake_ok_flow):
                res_ok = client.fetch_quality_gate_by_analysis_id(
                    analysis_id="aid-match",
                    ce_task_id="ce-123",
                    expected_project_key="urooj-vX_noxx-sandbox-lab",
                    expected_server_url="https://sonarqube.us",
                    token="sqp_t",
                )
            self.assertTrue(res_ok.executed)
            self.assertTrue(res_ok.passed)
            self.assertEqual(res_ok.status, "OK")
            self.assertEqual(res_ok.sonar_status, "OK")
            self.assertEqual(res_ok.analysis_id, "aid-match")
            self.assertEqual(res_ok.ce_task_id, "ce-123")
            self.assertEqual(res_ok.project_key, "urooj-vX_noxx-sandbox-lab")
            self.assertEqual(res_ok.server_url, "https://sonarqube.us")
            self.assertEqual(
                seen_urls,
                [
                    "https://sonarqube.us/api/ce/task?id=ce-123",
                    "https://sonarqube.us/api/qualitygates/project_status?analysisId=aid-match",
                ],
            )

            # CE task resolving to a different analysisId must fail closed
            with patch(
                "urllib.request.urlopen",
                return_value=_FakeResponse(
                    {
                        "task": {
                            "id": "ce-123",
                            "status": "SUCCESS",
                            "analysisId": "aid-other",
                            "componentKey": "urooj-vX_noxx-sandbox-lab",
                        }
                    }
                ),
            ):
                res_mismatch = client.fetch_quality_gate_by_analysis_id(
                    analysis_id="aid-expected",
                    ce_task_id="ce-123",
                    token="sqp_t",
                )
            self.assertFalse(res_mismatch.passed)
            self.assertEqual(res_mismatch.status, "ANALYSIS_ID_MISMATCH")

            # Missing ceTaskId or empty componentKey must fail closed (no analysisId-only bypass)
            r_no_ce = client.fetch_quality_gate_by_analysis_id(
                analysis_id="aid-match",
                ce_task_id="",
                expected_project_key="urooj-vX_noxx-sandbox-lab",
                expected_server_url="https://sonarqube.us",
                token="sqp_t",
            )
            self.assertFalse(r_no_ce.passed)
            self.assertEqual(r_no_ce.status, "MISSING_CE_TASK_ID")

            with patch(
                "urllib.request.urlopen",
                return_value=_FakeResponse(
                    {
                        "task": {
                            "id": "ce-123",
                            "status": "SUCCESS",
                            "analysisId": "aid-match",
                            "componentKey": "",
                        }
                    }
                ),
            ):
                r_empty_comp = client.fetch_quality_gate_by_analysis_id(
                    analysis_id="aid-match",
                    ce_task_id="ce-123",
                    expected_project_key="urooj-vX_noxx-sandbox-lab",
                    expected_server_url="https://sonarqube.us",
                    token="sqp_t",
                )
            self.assertFalse(r_empty_comp.passed)
            self.assertEqual(r_empty_comp.status, "PROJECT_MISMATCH")


if __name__ == "__main__":
    unittest.main()
