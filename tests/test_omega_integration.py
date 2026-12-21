from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

from omega_client import connect

from noxx.config import load_config
from noxx.git_ops import GitPushTransport
from noxx.logging_utils import RunLogger
from noxx.models import GitHubIssue, Outcome, SonarResult, Stage
from noxx.omega_runtime import (
    OmegaExecutionError,
    OmegaFatalSecurityError,
    OmegaWorktreeError,
)
from noxx.pipeline import IssuePipeline
from noxx.sandbox import SandboxIsolationError
from noxx.stage_cli import execute_stage
from noxx.state import CheckpointStore
from noxx.tirion_runner import TirionRunResult

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _publication_fakes import InMemoryPushTransport  # noqa: E402


class _FakeGitHub:
    def __init__(self, issues: dict[int, GitHubIssue]) -> None:
        self.issues = issues
        self.get_issue_calls = 0
        self.pr_creations = 0

    def list_issues(self, *, label: str, limit: int) -> list[GitHubIssue]:  # noqa: ARG002
        return list(self.issues.values())

    def get_issue(self, issue_number: int) -> GitHubIssue:
        self.get_issue_calls += 1
        return self.issues[issue_number]

    def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None:  # noqa: ARG002
        return None

    def create_draft_pr(self, *, head_branch: str, base_branch: str, title: str, body: str) -> str:  # noqa: ARG002
        self.pr_creations += 1
        return f"https://github.com/org/fork/pull/{70 + self.pr_creations}"


class _IncrementalTirion:
    """Fails attempt 1, succeeds attempt 2."""

    def __init__(self) -> None:
        self.attempts_seen: list[int] = []

    def run_repair(self, *, worktree_dir: Path, prompt: str, attempt: int) -> TirionRunResult:  # noqa: ARG002
        self.attempts_seen.append(attempt)
        if attempt == 1:
            (worktree_dir / "mod.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
        else:
            (worktree_dir / "mod.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        return TirionRunResult(exit_code=0, outcome="success", final_text=f"attempt {attempt}")


class _PassSonar:
    def check_quality_gate(self, *, worktree_dir: Path, branch_name: str) -> SonarResult:  # noqa: ARG002
        from noxx.git_ops import head_commit

        return SonarResult(
            executed=True,
            passed=True,
            status="OK",
            sonar_status="OK",
            details="OK",
            analysis_id="aid-omega-1",
            ce_task_id="ce-omega-1",
            project_key="proj",
            server_url="https://sonarcloud.io",
            revision=head_commit(worktree_dir),
        )


class _FakeHTTPResponse:
    def __init__(self, status: int, payload: dict[str, Any]) -> None:
        self.status = status
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)

    def close(self) -> None:
        self._buf.close()


class _InProcessOmegaTransport:
    """Simulates Omega Studio HTTP /studio/v1 including idempotency-key deduplication."""

    def __init__(
        self,
        gh: _FakeGitHub,
        tirion: _IncrementalTirion,
        target_repo: Path | None = None,
    ) -> None:
        self.gh = gh
        self.tirion = tirion
        self.target_repo = target_repo
        self.requests: list[dict[str, Any]] = []
        self.seen_runs_by_key: dict[str, dict[str, Any]] = {}
        self.run_counter = 0
        self.scripted_behaviors: list[str] = []

    def open_request(self, req: Any, timeout: float | None = None) -> _FakeHTTPResponse:
        del timeout
        method = req.get_method()
        full_url = req.full_url
        path = "/" + full_url.split("://", 1)[1].split("/", 1)[1]
        raw = req.data.decode("utf-8") if req.data else "{}"
        body = json.loads(raw) if raw else {}
        headers = {k.lower(): v for k, v in req.header_items()}
        idem_key = headers.get("idempotency-key")
        self.requests.append(
            {
                "method": method,
                "path": path,
                "body": body,
                "authorization": headers.get("authorization"),
                "idempotency_key": idem_key,
            }
        )

        if method == "GET" and path == "/studio/v1/entries":
            return _FakeHTTPResponse(
                200,
                {"entries": [{"id": "noxx-issue-pipeline", "kind": "workflow", "label": "Noxx"}]},
            )

        if method == "POST" and path == "/studio/v1/threads":
            tid = body.get("threadId", "t-1")
            return _FakeHTTPResponse(200, {"id": tid, "entryId": body.get("entryId")})

        if method == "POST" and path.startswith("/studio/v1/threads/") and path.endswith("/runs"):
            # Mirror Omega's real Idempotency-Key deduplication: same key returns prior run!
            if idem_key and idem_key in self.seen_runs_by_key:
                return _FakeHTTPResponse(200, self.seen_runs_by_key[idem_key])

            self.run_counter += 1
            mode = self.scripted_behaviors.pop(0) if self.scripted_behaviors else "succeed"
            if mode == "503":
                err_body = json.dumps(
                    {"error": {"code": "service_unavailable", "message": "temporary"}}
                ).encode("utf-8")
                raise HTTPError(full_url, 503, "Service Unavailable", Message(), io.BytesIO(err_body))

            inp = dict(body.get("input", {}))
            sonar = _PassSonar()

            if mode == "fail_after_repro":
                triage = execute_stage(stage="triage", payload=inp, github=self.gh, tirion=self.tirion, sonar=sonar)
                if triage.get("actionable"):
                    execute_stage(stage="reproduce", payload=inp, github=self.gh, tirion=self.tirion, sonar=sonar)
                resp = {"id": f"omega-run-{self.run_counter}", "status": "failed", "output": {}}
                if idem_key:
                    self.seen_runs_by_key[idem_key] = resp
                return _FakeHTTPResponse(200, resp)

            if mode == "fail_immediately":
                resp = {"id": f"omega-run-{self.run_counter}", "status": "failed", "output": {}}
                if idem_key:
                    self.seen_runs_by_key[idem_key] = resp
                return _FakeHTTPResponse(200, resp)

            triage = execute_stage(stage="triage", payload=inp, github=self.gh, tirion=self.tirion, sonar=sonar)
            if triage.get("actionable"):
                repro = execute_stage(stage="reproduce", payload=inp, github=self.gh, tirion=self.tirion, sonar=sonar)
                if repro.get("baseline_failed"):
                    execute_stage(stage="repair", payload=inp, github=self.gh, tirion=self.tirion, sonar=sonar)
                    execute_stage(
                        stage="verify",
                        payload=inp,
                        github=self.gh,
                        tirion=self.tirion,
                        sonar=sonar,
                        push_transport=(
                            GitPushTransport(target_repo_dir=self.target_repo)
                            if self.target_repo is not None
                            else None
                        ),
                    )
            resp = {"id": f"omega-run-{self.run_counter}", "status": "succeeded", "output": triage}
            if idem_key:
                self.seen_runs_by_key[idem_key] = resp
            return _FakeHTTPResponse(200, resp)

        return _FakeHTTPResponse(404, {"error": {"code": "not_found", "message": path}})


class OmegaIntegrationTests(unittest.TestCase):
    def _setup_workspace(self, root: Path) -> tuple[Path, Path]:
        target_repo = root / "fork"
        remote_bare = root / "remote.git"
        target_repo.mkdir()
        subprocess.run(["git", "init", "--bare", str(remote_bare)], check=True, capture_output=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=target_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=target_repo, check=True)
        subprocess.run(["git", "config", "user.name", "Dev"], cwd=target_repo, check=True)
        (target_repo / "mod.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (target_repo / "test_mod.py").write_text(
            "import unittest\nfrom mod import add\n\n"
            "class ModTests(unittest.TestCase):\n"
            "    def test_import(self):\n        self.assertTrue(callable(add))\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=target_repo, check=True)
        subprocess.run(["git", "commit", "-m", "baseline"], cwd=target_repo, check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote_bare)], cwd=target_repo, check=True)

        repro_cmd = json.dumps(
            [
                sys.executable,
                "-c",
                (
                    "import importlib.util, sys; "
                    "spec = importlib.util.spec_from_file_location('repro', sys.argv[1]); "
                    "mod = importlib.util.module_from_spec(spec); "
                    "spec.loader.exec_module(mod); "
                    "[getattr(mod, k)() for k in dir(mod) if k.startswith('test_')]"
                ),
            ]
        )
        cfg_file = root / "noxx.toml"
        cfg_file.write_text(
            f"""
[github]
fork_repo = "org/fork"
issue_repo = "org/fork"
base_branch = "main"

[paths]
target_repo_dir = "{target_repo}"
runtime_dir = "{root / 'runtime'}"

[omega]
enabled = true
url = "http://127.0.0.1:4100"
entry_id = "noxx-issue-pipeline"

[tirion]
max_repair_attempts = 2

[sandbox]
require_os_sandbox = false

[verification]
existing_test_command = {json.dumps([sys.executable, "-m", "unittest", "discover", "-q"])}
reproducer_command = {repro_cmd}

[sonarqube]
enabled = true
project_key = "proj"
""",
            encoding="utf-8",
        )
        return cfg_file, target_repo

    def _make_real_omega_client(self, transport: _InProcessOmegaTransport):
        def _factory(url: str, token: str, timeout: int):
            client = connect(url, token, timeout=timeout)
            client._opener.open = transport.open_request  # type: ignore[method-assign]
            return client

        return _factory

    def test_retry_reuses_idempotency_key_while_resume_rotates_key_and_preserves_checkpoints(self) -> None:
        issue = GitHubIssue(
            number=21,
            title="add() subtracts",
            body="```python\nfrom mod import add\nassert add(2, 3) == 5\n```",
        )
        gh = _FakeGitHub({21: issue})
        tirion = _IncrementalTirion()

        with tempfile.TemporaryDirectory() as tmp:
            cfg_file, target_repo = self._setup_workspace(Path(tmp))
            transport = _InProcessOmegaTransport(gh, tirion, target_repo=target_repo)
            # 1) Initial run: 503 transport error -> retry with SAME key d1 -> fails after reproduce!
            # 2) First resume: fails immediately (d2)
            # 3) Second resume: succeeds (d3), running repair+verify without re-running triage/reproduce
            transport.scripted_behaviors = ["503", "fail_after_repro", "fail_immediately", "succeed"]
            cfg = load_config(cfg_file)
            store = CheckpointStore(cfg.state_db_path)
            logger = RunLogger(cfg.logs_dir, "run-omega-resume")

            os.environ["OMEGA_TOKEN"] = "local-dev-token"
            try:
                pipeline = IssuePipeline(
                    config=cfg,
                    store=store,
                    logger=logger,
                    github=gh,
                    tirion=tirion,
                    sonar=_PassSonar(),
                    omega_client_factory=self._make_real_omega_client(transport),
                )
                # Initial run: retries 503 -> isolated resumable failure after repro (d1)
                init_res = pipeline.run_queue("run-omega-resume", [issue])
                self.assertEqual(len(init_res), 1)
                self.assertEqual(init_res[0].failure_kind, "resumable_failure")
                self.assertEqual(init_res[0].stage, Stage.REPAIR)

                # First resume: must rotate to d2 (NOT reuse d1), remains resumable (d2)
                resume_1 = pipeline.resume_run("run-omega-resume")
                self.assertEqual(len(resume_1), 1)
                self.assertEqual(resume_1[0].failure_kind, "resumable_failure")
                self.assertNotEqual(resume_1[0].stage, Stage.DONE)

                # Second resume: must rotate to d3 and finish cleanly
                resumed = pipeline.resume_run("run-omega-resume")
                self.assertEqual(len(resumed), 1)
                cp = resumed[0]
                self.assertEqual(cp.failure_kind, "")

                # Third resume: issue is DONE, so resume_run does zero new runs
                resumed_again = pipeline.resume_run("run-omega-resume")
                self.assertEqual(resumed_again, [])
            finally:
                os.environ.pop("OMEGA_TOKEN", None)

            run_reqs = [r for r in transport.requests if r["path"].endswith("/runs")]
            keys = [r["idempotency_key"] for r in run_reqs]
            self.assertEqual(
                keys,
                [
                    "run-omega-resume-issue-21-d1",  # initial attempt 1 (503)
                    "run-omega-resume-issue-21-d1",  # retry of same run reuses d1
                    "run-omega-resume-issue-21-d2",  # resume 1 rotates to d2
                    "run-omega-resume-issue-21-d3",  # resume 2 rotates to d3
                ],
            )
            self.assertEqual(cp.stage, Stage.DONE)
            self.assertEqual(cp.outcome, Outcome.REPRODUCED_AND_FIXED)
            self.assertEqual(cp.omega_dispatch_seq, 3)
            self.assertEqual(gh.pr_creations, 1)
            # Queue initialization pre-populates issue_data, so stages need zero extra get_issue calls.
            self.assertEqual(gh.get_issue_calls, 0)
            self.assertIsNotNone(cp.issue_data)

            log_lines = [
                json.loads(line)
                for line in logger.run_log_path.read_text(encoding="utf-8").splitlines()
            ]
            events = {entry["event"] for entry in log_lines}
            self.assertIn("queue_initialized", events)
            self.assertIn("stage_started", events)
            self.assertIn("stage_completed", events)
            self.assertIn("draft_pr_created", events)

            # Verify configurable stage & auto-sized repair timeouts are sent to Omega.
            first_input = run_reqs[0]["body"]["input"]
            self.assertEqual(first_input["stageTimeoutMs"], 1800 * 1000)
            self.assertGreater(first_input["repairTimeoutMs"], 1800 * 1000)

    def test_stage_cli_main_isolates_stdout_to_structured_json(self) -> None:
        from noxx import stage_cli

        fake_result = {"stage": "triage", "actionable": False}
        buf_out = io.StringIO()
        buf_err = io.StringIO()

        def _noisy_execute(*, stage: str, payload: dict[str, Any]) -> dict[str, Any]:  # noqa: ARG001
            print("stray stdout diagnostic")
            return fake_result

        orig_execute = stage_cli.execute_stage
        orig_stdin = sys.stdin
        orig_stdout = sys.stdout
        orig_stderr = sys.stderr
        stage_cli.execute_stage = _noisy_execute  # type: ignore[assignment]
        sys.stdin = io.StringIO('{"issueNumber": 1, "configPath": "noxx.toml", "runId": "r1"}')
        sys.stdout = buf_out
        sys.stderr = buf_err
        try:
            rc = stage_cli.main(["--stage", "triage"])
        finally:
            stage_cli.execute_stage = orig_execute  # type: ignore[assignment]
            sys.stdin = orig_stdin
            sys.stdout = orig_stdout
            sys.stderr = orig_stderr

        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf_out.getvalue()), fake_result)
        self.assertIn("stray stdout diagnostic", buf_err.getvalue())

    def test_omega_propagates_fatal_sandbox_and_worktree_errors_distinct_from_resumable(self) -> None:
        from noxx import stage_cli

        issue1 = GitHubIssue(
            number=31,
            title="Sandbox failure issue",
            body="```python\nfrom mod import add\nassert add(2, 3) == 5\n```",
        )
        issue2 = GitHubIssue(
            number=32,
            title="Second issue should not run after sandbox failure",
            body="```python\nfrom mod import add\nassert add(2, 3) == 5\n```",
        )
        gh = _FakeGitHub({31: issue1, 32: issue2})
        tirion = _IncrementalTirion()

        class _ErrorPropagatingTransport(_InProcessOmegaTransport):
            def __init__(self, gh_src: _FakeGitHub, tir: _IncrementalTirion, repo: Path) -> None:
                super().__init__(gh_src, tir, target_repo=repo)
                self.injected_modes: list[str] = []

            def open_request(self, req: Any, timeout: float | None = None) -> _FakeHTTPResponse:
                del timeout
                method = req.get_method()
                path = "/" + req.full_url.split("://", 1)[1].split("/", 1)[1]
                raw = req.data.decode("utf-8") if req.data else "{}"
                body = json.loads(raw) if raw else {}
                headers = {k.lower(): v for k, v in req.header_items()}
                idem_key = headers.get("idempotency-key")
                self.requests.append({"method": method, "path": path, "body": body, "idempotency_key": idem_key})
                if method == "GET" and path == "/studio/v1/entries":
                    return _FakeHTTPResponse(
                        200,
                        {"entries": [{"id": "noxx-issue-pipeline", "kind": "workflow", "label": "Noxx"}]},
                    )
                if method == "POST" and path == "/studio/v1/threads":
                    return _FakeHTTPResponse(200, {"id": body.get("threadId", "t"), "entryId": body.get("entryId")})
                if method == "POST" and path.endswith("/runs"):
                    self.run_counter += 1
                    mode = self.injected_modes.pop(0) if self.injected_modes else "succeed"
                    inp = dict(body.get("input", {}))
                    sonar = _PassSonar()
                    if mode == "sandbox_error":
                        try:
                            cfg = load_config(Path(str(inp["configPath"])))
                            # Inject SandboxIsolationError through execute_stage
                            from unittest.mock import patch

                            with patch(
                                "noxx.stage_cli.SandboxRunner.from_config",
                                side_effect=SandboxIsolationError("sandbox-exec rejected policy"),
                            ):
                                execute_stage(stage="triage", payload=inp, github=self.gh, tirion=self.tirion, sonar=sonar)
                        except SandboxIsolationError as exc:
                            return _FakeHTTPResponse(
                                200,
                                {
                                    "id": f"omega-run-{self.run_counter}",
                                    "status": "failed",
                                    "error": f"__NOXX_STAGE_ERROR_V1__={json.dumps({'exit_code': 2, 'failure_kind': 'fatal_sandbox_error', 'message': str(exc)})}",
                                },
                            )
                    if mode == "worktree_error":
                        try:
                            from unittest.mock import patch
                            from noxx.git_ops import WorktreeStateError

                            with patch(
                                "noxx.stage_cli.acquire_issue_worktree",
                                side_effect=WorktreeStateError("tampered worktree"),
                            ):
                                execute_stage(stage="triage", payload=inp, github=self.gh, tirion=self.tirion, sonar=sonar)
                        except Exception as exc:
                            return _FakeHTTPResponse(
                                200,
                                {
                                    "id": f"omega-run-{self.run_counter}",
                                    "status": "failed",
                                    "error": str(exc),
                                },
                            )
                    execute_stage(stage="triage", payload=inp, github=self.gh, tirion=self.tirion, sonar=sonar)
                    repro = execute_stage(stage="reproduce", payload=inp, github=self.gh, tirion=self.tirion, sonar=sonar)
                    if repro.get("baseline_failed"):
                        execute_stage(stage="repair", payload=inp, github=self.gh, tirion=self.tirion, sonar=sonar)
                        execute_stage(
                            stage="verify",
                            payload=inp,
                            github=self.gh,
                            tirion=self.tirion,
                            sonar=sonar,
                            push_transport=InMemoryPushTransport() if self.target_repo else None,
                        )
                    return _FakeHTTPResponse(200, {"id": f"omega-run-{self.run_counter}", "status": "succeeded", "output": {}})
                return _FakeHTTPResponse(404, {})

        with tempfile.TemporaryDirectory() as tmp:
            cfg_file, target_repo = self._setup_workspace(Path(tmp))
            cfg = load_config(cfg_file)
            store = CheckpointStore(cfg.state_db_path)
            os.environ["OMEGA_TOKEN"] = "local-dev-token"
            try:
                # 1. Confirmed SandboxIsolationError MUST abort the queue immediately (issue #32 never dispatched).
                transport = _ErrorPropagatingTransport(gh, tirion, target_repo)
                transport.injected_modes = ["sandbox_error", "succeed"]
                pipe1 = IssuePipeline(
                    config=cfg,
                    store=store,
                    logger=RunLogger(cfg.logs_dir, "run-fatal-omega"),
                    github=gh,
                    tirion=tirion,
                    sonar=_PassSonar(),
                    omega_client_factory=self._make_real_omega_client(transport),
                )
                with self.assertRaises(OmegaFatalSecurityError):
                    pipe1.run_queue("run-fatal-omega", [issue1, issue2])
                run_reqs = [r for r in transport.requests if r["path"].endswith("/runs")]
                self.assertEqual(len(run_reqs), 1)
                cp31 = store.load_checkpoint("run-fatal-omega", 31)
                assert cp31 is not None
                self.assertEqual(cp31.failure_kind, "fatal_sandbox_error")
                self.assertNotEqual(cp31.stage, Stage.DONE)

                # 2. Issue-level WorktreeStateError is recorded as terminal FAILED, allowing issue #32 to succeed.
                transport2 = _ErrorPropagatingTransport(gh, tirion, target_repo)
                transport2.injected_modes = ["worktree_error", "succeed"]
                pipe2 = IssuePipeline(
                    config=cfg,
                    store=store,
                    logger=RunLogger(cfg.logs_dir, "run-wt-omega"),
                    github=gh,
                    tirion=tirion,
                    sonar=_PassSonar(),
                    omega_client_factory=self._make_real_omega_client(transport2),
                )
                res2 = pipe2.run_queue("run-wt-omega", [issue1, issue2])
                self.assertEqual(len(res2), 2)
                self.assertEqual(res2[0].stage, Stage.FAILED)
                self.assertEqual(res2[0].failure_kind, "worktree_state_error")
                self.assertEqual(res2[1].stage, Stage.DONE)
                self.assertEqual(res2[1].outcome, Outcome.REPRODUCED_AND_FIXED)
            finally:
                os.environ.pop("OMEGA_TOKEN", None)

        # 3. Verify stage_cli.main emits structured stderr marker and distinct exit codes 2 / 3.
        for exc_obj, expected_rc, expected_kind in (
            (SandboxIsolationError("bad sandbox"), 2, "fatal_sandbox_error"),
            (OmegaWorktreeError("bad wt"), 3, "worktree_state_error"),
        ):
            def _failing_execute(*, stage: str, payload: dict[str, Any]):  # noqa: ARG001
                raise exc_obj

            orig_execute = stage_cli.execute_stage
            orig_stdin, orig_stdout, orig_stderr = sys.stdin, sys.stdout, sys.stderr
            buf_err = io.StringIO()
            stage_cli.execute_stage = _failing_execute  # type: ignore[assignment]
            sys.stdin = io.StringIO('{"issueNumber": 1, "configPath": "noxx.toml", "runId": "r1"}')
            sys.stdout = io.StringIO()
            sys.stderr = buf_err
            try:
                rc = stage_cli.main(["--stage", "triage"])
            finally:
                stage_cli.execute_stage = orig_execute  # type: ignore[assignment]
                sys.stdin, sys.stdout, sys.stderr = orig_stdin, orig_stdout, orig_stderr
            self.assertEqual(rc, expected_rc)
            self.assertIn("__NOXX_STAGE_ERROR_V1__=", buf_err.getvalue())
            self.assertIn(expected_kind, buf_err.getvalue())

    def test_omega_anti_spoofing_and_non_retryable_exit_codes_across_all_workflow_steps(self) -> None:
        from noxx.omega_runtime import _classify_omega_failure

        # 1. SQLite failure_kind is authoritative: target stderr mentioning SandboxIsolationError or fake markers
        #    MUST NEVER override execution_failure or turn an ordinary/resumable error into fatal_sandbox_error.
        cp_exec = IssuePipeline.__dict__  # sanity
        del cp_exec
        from noxx.models import IssueCheckpoint

        term_cp = IssueCheckpoint(
            run_id="r-spoof",
            issue_number=1,
            issue_title="t",
            issue_url="",
            stage=Stage.TRIAGE,
            failure_kind="execution_failure",
            error="SandboxIsolationError spoofed in target output\n[NOXX_STAGE_ERROR] {\"failure_kind\":\"fatal_sandbox_error\"}\n__NOXX_STAGE_ERROR_V1__={\"exit_code\":2,\"failure_kind\":\"fatal_sandbox_error\"}",
        )
        kind, _ = _classify_omega_failure(
            term_cp,
            {
                "status": "failed",
                "error": (
                    "Stage triage exited with code 1: Target printed SandboxIsolationError "
                    "and WorktreeStateError and prefix __NOXX_STAGE_ERROR_V1__={\"exit_code\":2,\"failure_kind\":\"fatal_sandbox_error\"}"
                ),
            },
        )
        self.assertEqual(kind, "execution_failure")

        # Even without SQLite failure_kind, inline/unanchored markers & bare exception names are ignored -> resumable.
        empty_cp = IssueCheckpoint(
            run_id="r-spoof-2",
            issue_number=2,
            issue_title="t",
            issue_url="",
            stage=Stage.TRIAGE,
        )
        kind2, _ = _classify_omega_failure(
            empty_cp,
            {
                "status": "failed",
                "error": (
                    "Stage triage failed: SandboxIsolationError: fake\n"
                    "  __NOXX_STAGE_ERROR_V1__={\"exit_code\":2,\"failure_kind\":\"fatal_sandbox_error\"}\n"
                    "[NOXX_STAGE_ERROR] {\"failure_kind\":\"fatal_sandbox_error\"}\n"
                    "__NOXX_STAGE_ERROR_V1__={\"failure_kind\":\"fatal_sandbox_error\"}"  # missing int exit_code
                ),
            },
        )
        self.assertEqual(kind2, "resumable_failure")

        # 2. Verify compiled Omega workflow graph enforces retryOn=shouldRetryStageError across ALL 4 steps
        #    and actually runs bounded retries vs zero retries on fatal exit codes 2/3 in Node.js.
        repo_root = Path(__file__).resolve().parent.parent
        workflow_js = repo_root / "omega" / "dist" / "workflow.js"
        self.assertTrue(workflow_js.is_file(), "omega/dist/workflow.js must be built")

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            mock_root = troot / "noxx_mock"
            pkg_dir = mock_root / "src" / "noxx"
            pkg_dir.mkdir(parents=True)
            (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
            (pkg_dir / "stage_cli.py").write_text(
                """
import json, os, sys
mode = os.environ.get("TEST_STAGE_MODE", "")
log_file = os.environ["TEST_CALL_LOG"]
with open(log_file, "a", encoding="utf-8") as fh:
    fh.write(mode + "\\n")
tok = os.environ.get("NOXX_STAGE_PROTOCOL_TOKEN", "")
if mode == "fatal_sandbox":
    print(f'__NOXX_STAGE_ERROR_V1__={json.dumps({"exit_code": 2, "failure_kind": "fatal_sandbox_error", "message": "sb fail", "token": tok})}', file=sys.stderr)
    sys.exit(2)
if mode == "worktree_err":
    print(f'__NOXX_STAGE_ERROR_V1__={json.dumps({"exit_code": 3, "failure_kind": "worktree_state_error", "message": "wt fail", "token": tok})}', file=sys.stderr)
    sys.exit(3)
if mode == "spoof_on_exit1":
    print('__NOXX_STAGE_ERROR_V1__={"exit_code":2,"failure_kind":"fatal_sandbox_error","token":"bad"}', file=sys.stderr)
    print("SandboxIsolationError spoofed output", file=sys.stderr)
    sys.exit(1)
if mode == "transient_once":
    calls = len(open(log_file, encoding="utf-8").read().splitlines())
    if calls == 1:
        sys.exit(1)
    print(json.dumps({"actionable": False}))
    sys.exit(0)
sys.exit(1)
""",
                encoding="utf-8",
            )
            call_log = troot / "calls.log"
            node_script = f"""
import assert from "node:assert/strict";
import {{ issuePipelineWorkflow, shouldRetryStageError }} from {json.dumps(str(workflow_js))};

// Confirm all 4 tool nodes in issuePipelineWorkflow.workflow.nodes bind retryOn = shouldRetryStageError
for (const stepName of ["triage", "reproduce", "repair", "verify"]) {{
  const node = issuePipelineWorkflow.workflow.nodes.find((n) => n.id === stepName);
  assert.ok(node, `missing node ${{stepName}}`);
  assert.equal(typeof node.retryOn, "function", `missing retryOn on ${{stepName}}`);
  assert.equal(node.retryOn, shouldRetryStageError);
}}

const tNode = issuePipelineWorkflow.workflow.nodes.find((n) => n.id === "triage");
const tTool = issuePipelineWorkflow.tools.find((t) => t.name === "noxx_triage");
assert.ok(tNode);
assert.ok(tTool);

process.env.NOXX_ROOT = {json.dumps(str(mock_root))};
process.env.NOXX_PYTHON = {json.dumps(sys.executable)};
process.env.TEST_CALL_LOG = {json.dumps(str(call_log))};

import {{ writeFileSync }} from "node:fs";
writeFileSync({json.dumps(str(call_log))}, "", "utf-8");

// Simulate Omega runner retry loop faithfully against the real node.config.retry + node.retryOn + tool.execute:
async function simulateOmegaStep(node, toolObj, mode) {{
  writeFileSync({json.dumps(str(call_log))}, "", "utf-8");
  process.env.TEST_STAGE_MODE = mode;
  const maxAttempts = node.config.retry.maxAttempts;
  let attempts = 0;
  let lastErr = null;
  while (attempts < maxAttempts) {{
    attempts += 1;
    try {{
      const res = await toolObj.execute({{ issueNumber: 1, configPath: "noxx.toml", runId: "r" }});
      return {{ attempts, res }};
    }} catch (err) {{
      lastErr = err;
      if (!node.retryOn(err)) {{
        return {{ attempts, err }};
      }}
    }}
  }}
  return {{ attempts, err: lastErr }};
}}

const sbOut = await simulateOmegaStep(tNode, tTool, "fatal_sandbox");
assert.equal(sbOut.attempts, 1, "fatal sandbox MUST NOT be retried");
assert.equal(sbOut.err.retryable, false);
assert.equal(sbOut.err.exitCode, 2);

const wtOut = await simulateOmegaStep(tNode, tTool, "worktree_err");
assert.equal(wtOut.attempts, 1, "worktree error MUST NOT be retried");
assert.equal(wtOut.err.retryable, false);
assert.equal(wtOut.err.exitCode, 3);

const spoofOut = await simulateOmegaStep(tNode, tTool, "spoof_on_exit1");
assert.equal(spoofOut.attempts, 2, "spoofed error token on exit 1 MUST be ignored (retried cleanly)");
assert.equal(shouldRetryStageError(spoofOut.err), true);

const okRetry = await simulateOmegaStep(tNode, tTool, "transient_once");
assert.equal(okRetry.attempts, 2, "transient failure MUST succeed on retry");
assert.deepEqual(okRetry.res, {{ actionable: false }});
console.log("NODE_RETRY_AND_SPOOF_PASS");
"""
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", node_script],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
            self.assertIn("NODE_RETRY_AND_SPOOF_PASS", proc.stdout)

    def test_adversarial_protocol_token_not_leaked_to_stage_and_all_steps_non_retryable(self) -> None:
        from noxx import stage_cli

        # 1. Protocol token MUST be popped from os.environ BEFORE execute_stage runs (zero leakage to child tools)
        seen_token_inside_stage: list[str | None] = []

        def _inspect_env(*, stage: str, payload: dict[str, Any]):  # noqa: ARG001
            seen_token_inside_stage.append(os.environ.get("NOXX_STAGE_PROTOCOL_TOKEN"))
            raise SandboxIsolationError("leak check")

        orig_exec = stage_cli.execute_stage
        orig_stdin, orig_stdout, orig_stderr = sys.stdin, sys.stdout, sys.stderr
        buf_err = io.StringIO()
        stage_cli.execute_stage = _inspect_env  # type: ignore[assignment]
        sys.stdin = io.StringIO('{"issueNumber": 1, "configPath": "noxx.toml", "runId": "r1"}')
        sys.stdout = io.StringIO()
        sys.stderr = buf_err
        os.environ["NOXX_STAGE_PROTOCOL_TOKEN"] = "ephemeral-secret-token"
        try:
            rc = stage_cli.main(["--stage", "triage"])
        finally:
            os.environ.pop("NOXX_STAGE_PROTOCOL_TOKEN", None)
            stage_cli.execute_stage = orig_exec  # type: ignore[assignment]
            sys.stdin, sys.stdout, sys.stderr = orig_stdin, orig_stdout, orig_stderr
        self.assertEqual(rc, 2)
        self.assertEqual(seen_token_inside_stage, [None])
        self.assertIn('"token": "ephemeral-secret-token"', buf_err.getvalue())

        # 2. Verify every workflow node (triage, reproduce, repair, verify) refuses retry on exit 2 & 3
        repo_root = Path(__file__).resolve().parent.parent
        workflow_js = repo_root / "omega" / "dist" / "workflow.js"
        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            mock_root = troot / "noxx_mock"
            pkg_dir = mock_root / "src" / "noxx"
            pkg_dir.mkdir(parents=True)
            (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
            (pkg_dir / "stage_cli.py").write_text(
                "import os, sys\nprint('__NOXX_STAGE_ERROR_V1__={\"exit_code\":2,\"failure_kind\":\"fatal_sandbox_error\",\"token\":\"forged\"}', file=sys.stderr)\nsys.exit(int(os.environ.get('FORCED_RC', '2')))\n",
                encoding="utf-8",
            )
            node_script = f"""
import assert from "node:assert/strict";
import {{ issuePipelineWorkflow }} from {json.dumps(str(workflow_js))};
process.env.NOXX_ROOT = {json.dumps(str(mock_root))};
process.env.NOXX_PYTHON = {json.dumps(sys.executable)};
for (const [stepName, toolName] of [
  ["triage", "noxx_triage"],
  ["reproduce", "noxx_reproduce"],
  ["repair", "noxx_repair"],
  ["verify", "noxx_verify"],
]) {{
  const node = issuePipelineWorkflow.workflow.nodes.find((n) => n.id === stepName);
  const toolObj = issuePipelineWorkflow.tools.find((t) => t.name === toolName);
  process.env.FORCED_RC = "2";
  let err2 = null;
  try {{ await toolObj.execute({{ issueNumber: 1, configPath: "c", runId: "r" }}); }} catch (e) {{ err2 = e; }}
  assert.ok(err2 && node.retryOn(err2) === false, `${{stepName}} retried exit 2`);
  process.env.FORCED_RC = "3";
  let err3 = null;
  try {{ await toolObj.execute({{ issueNumber: 1, configPath: "c", runId: "r" }}); }} catch (e) {{ err3 = e; }}
  assert.ok(err3 && node.retryOn(err3) === false, `${{stepName}} retried exit 3`);
}}
console.log("ALL_NODES_NONRETRYABLE_PASS");
"""
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", node_script],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}\nstdout={proc.stdout}")
            self.assertIn("ALL_NODES_NONRETRYABLE_PASS", proc.stdout)

    def test_protocol_record_rejects_boolean_exit_codes(self) -> None:
        from noxx.models import IssueCheckpoint, Stage
        from noxx.omega_runtime import _classify_omega_failure, _parse_strict_protocol_record

        for bool_json in ("true", "false"):
            rec = (
                '__NOXX_STAGE_ERROR_V1__={"failure_kind":"fatal_sandbox_error",'
                f'"exit_code":{bool_json},"message":"bool spoof"' + "}"
            )
            self.assertEqual(_parse_strict_protocol_record(rec), ("", ""))
            cp = IssueCheckpoint(
                run_id="run-bool",
                issue_number=1,
                issue_title="Bool test",
                issue_url="https://example.invalid/1",
                stage=Stage.TRIAGE,
                omega_run_id="r-bool",
            )
            kind, _ = _classify_omega_failure(cp, {"status": "failed", "error": rec})
            self.assertEqual(kind, "resumable_failure")

        valid_rec = (
            '__NOXX_STAGE_ERROR_V1__={"failure_kind":"fatal_sandbox_error",'
            '"exit_code":2,"message":"real sandbox error"}'
        )
        self.assertEqual(
            _parse_strict_protocol_record(valid_rec),
            ("fatal_sandbox_error", "real sandbox error"),
        )
        cp_ok = IssueCheckpoint(
            run_id="run-int",
            issue_number=1,
            issue_title="Int test",
            issue_url="https://example.invalid/1",
            stage=Stage.TRIAGE,
            omega_run_id="r-int",
        )
        kind_ok, msg_ok = _classify_omega_failure(cp_ok, {"status": "failed", "error": valid_rec})
        self.assertEqual(kind_ok, "fatal_sandbox_error")
        self.assertEqual(msg_ok, "real sandbox error")


if __name__ == "__main__":
    unittest.main()
