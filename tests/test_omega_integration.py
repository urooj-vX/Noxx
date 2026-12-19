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
from noxx.git_ops import commit_and_push_branch
from noxx.logging_utils import RunLogger
from noxx.models import GitHubIssue, Outcome, SonarResult, Stage
from noxx.omega_runtime import OmegaExecutionError
from noxx.pipeline import IssuePipeline
from noxx.stage_cli import execute_stage
from noxx.state import CheckpointStore
from noxx.tirion_runner import TirionRunResult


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
        return SonarResult(executed=True, passed=True, status="OK", details="OK")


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
                    push_fn = (
                        (
                            lambda wt, branch, msg: commit_and_push_branch(
                                wt,
                                branch_name=branch,
                                commit_message=msg,
                                target_repo_dir=self.target_repo,
                            )
                        )
                        if self.target_repo is not None
                        else None
                    )
                    execute_stage(
                        stage="verify",
                        payload=inp,
                        github=self.gh,
                        tirion=self.tirion,
                        sonar=sonar,
                        push_branch=push_fn,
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
                # Initial run: retries 503 -> gets failed run (d1)
                with self.assertRaises(OmegaExecutionError):
                    pipeline.run_queue("run-omega-resume", [issue])

                # First resume: must rotate to d2 (NOT reuse d1), gets failed run (d2)
                with self.assertRaises(OmegaExecutionError):
                    pipeline.resume_run("run-omega-resume")

                # Second resume: must rotate to d3 and finish cleanly
                resumed = pipeline.resume_run("run-omega-resume")
                self.assertEqual(len(resumed), 1)
                cp = resumed[0]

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
            # Persisted issue_data means triage fetches once and reproduce/repair/verify reuse it.
            self.assertEqual(gh.get_issue_calls, 1)
            self.assertIsNotNone(cp.issue_data)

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


if __name__ == "__main__":
    unittest.main()
