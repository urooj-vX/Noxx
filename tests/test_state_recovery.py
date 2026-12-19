from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from noxx.config import (
    GitHubConfig,
    NoxxConfig,
    OmegaConfig,
    PathsConfig,
    SandboxConfig,
    SonarQubeConfig,
    TirionConfig,
    VerificationConfig,
)
from noxx.logging_utils import RunLogger
from noxx.models import GitHubIssue, Outcome, SonarResult, Stage, VerificationResult
from noxx.pipeline import IssuePipeline
from noxx.state import CheckpointStore
from noxx.tirion_runner import TirionRunResult

REPRO_RUNNER_CMD = [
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


def _init_buggy_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "calc.py").write_text(
        "def divide(a: float, b: float) -> float:\n"
        "    return a + b  # bug\n",
        encoding="utf-8",
    )
    (repo_dir / "test_calc.py").write_text(
        "import unittest\n"
        "from calc import divide\n\n"
        "class CalcTests(unittest.TestCase):\n"
        "    def test_smoke(self):\n"
        "        self.assertTrue(callable(divide))\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "baseline"], cwd=repo_dir, check=True, capture_output=True)


class _CrashingThenFixingTirion:
    def __init__(self) -> None:
        self.calls: list[int] = []

    def run_repair(self, *, worktree_dir: Path, prompt: str, attempt: int) -> TirionRunResult:  # noqa: ARG002
        self.calls.append(attempt)
        if attempt == 1:
            (worktree_dir / "calc.py").write_text(
                "def divide(a: float, b: float) -> float:\n"
                "    return a * b  # still wrong\n",
                encoding="utf-8",
            )
            return TirionRunResult(exit_code=0, outcome="success", final_text="attempt 1")

        (worktree_dir / "calc.py").write_text(
            "def divide(a: float, b: float) -> float:\n"
            "    if b == 0:\n"
            "        raise ValueError('zero')\n"
            "    return a / b\n",
            encoding="utf-8",
        )
        return TirionRunResult(exit_code=0, outcome="success", final_text="attempt 2 fixed")


class _FakeGitHub:
    def __init__(self, issue: GitHubIssue) -> None:
        self.issue = issue
        self.pr_calls = 0
        self.existing_pr: str | None = None

    def list_issues(self, *, label: str, limit: int) -> list[GitHubIssue]:  # noqa: ARG002
        return [self.issue]

    def get_issue(self, issue_number: int) -> GitHubIssue:
        assert issue_number == self.issue.number
        return self.issue

    def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None:  # noqa: ARG002
        return self.existing_pr

    def create_draft_pr(self, *, head_branch: str, base_branch: str, title: str, body: str) -> str:  # noqa: ARG002
        self.pr_calls += 1
        self.existing_pr = f"https://github.com/org/repo/pull/{100 + self.pr_calls}"
        return self.existing_pr


class _PassingSonar:
    def check_quality_gate(self, *, worktree_dir: Path, branch_name: str) -> SonarResult:  # noqa: ARG002
        return SonarResult(executed=True, passed=True, status="OK", details="Passed")


class StateRecoveryTests(unittest.TestCase):
    def test_checkpoint_persists_and_recovers_after_simulated_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_repo = root / "target_fork"
            runtime_dir = root / "runtime"
            _init_buggy_repo(target_repo)

            issue = GitHubIssue(
                number=7,
                title="divide() adds instead of dividing",
                body="Repro:\n```python\nfrom calc import divide\nassert divide(10, 2) == 5\n```\n",
            )
            cfg = NoxxConfig(
                github=GitHubConfig(fork_repo="org/fork", issue_repo="org/fork", base_branch="main"),
                paths=PathsConfig(target_repo_dir=target_repo, runtime_dir=runtime_dir),
                omega=OmegaConfig(enabled=False),
                tirion=TirionConfig(max_repair_attempts=2),
                sandbox=SandboxConfig(require_os_sandbox=False),
                verification=VerificationConfig(
                    existing_test_command=[sys.executable, "-m", "unittest", "discover", "-q"],
                    reproducer_command=REPRO_RUNNER_CMD,
                ),
                sonarqube=SonarQubeConfig(enabled=True, project_key="proj"),
            )

            run_id = "20261217T220000Z"
            gh = _FakeGitHub(issue)
            tirion1 = _CrashingThenFixingTirion()
            store1 = CheckpointStore(cfg.state_db_path)
            logger1 = RunLogger(cfg.logs_dir, run_id)

            store1.start_run(run_id)
            p1 = IssuePipeline(
                config=cfg,
                store=store1,
                logger=logger1,
                github=gh,
                tirion=tirion1,
                sonar=_PassingSonar(),
                push_branch_fn=lambda wt, b, m: "abc1234",
            )
            orig_run_repair = tirion1.run_repair

            def _crash_on_attempt_2(*, worktree_dir: Path, prompt: str, attempt: int) -> TirionRunResult:
                if attempt == 2:
                    raise SystemExit("Simulated SIGKILL / process crash")
                return orig_run_repair(worktree_dir=worktree_dir, prompt=prompt, attempt=attempt)

            tirion1.run_repair = _crash_on_attempt_2  # type: ignore[method-assign]
            with self.assertRaises(SystemExit):
                p1.run_queue(run_id, [issue])

            store2 = CheckpointStore(cfg.state_db_path)
            incomplete = store2.list_incomplete_issues(run_id)
            self.assertEqual(len(incomplete), 1)
            self.assertEqual(incomplete[0].stage, Stage.REPAIR)
            self.assertEqual(len(incomplete[0].repair_attempts), 1)
            saved_repro_sha = incomplete[0].reproducer["sha256"]

            tirion2 = _CrashingThenFixingTirion()
            logger2 = RunLogger(cfg.logs_dir, run_id)
            p2 = IssuePipeline(
                config=cfg,
                store=store2,
                logger=logger2,
                github=gh,
                tirion=tirion2,
                sonar=_PassingSonar(),
                push_branch_fn=lambda wt, b, m: "def5678",
            )
            resumed = p2.resume_run(run_id)
            self.assertEqual(len(resumed), 1)
            cp = resumed[0]
            self.assertEqual(cp.stage, Stage.DONE)
            self.assertEqual(cp.outcome, Outcome.REPRODUCED_AND_FIXED)
            self.assertEqual(tirion2.calls, [2])
            self.assertEqual(len(cp.repair_attempts), 2)
            self.assertEqual(cp.reproducer["sha256"], saved_repro_sha)
            self.assertEqual(gh.pr_calls, 1)

            cp_again = p2.process_issue(run_id, issue)
            self.assertEqual(cp_again.outcome, Outcome.REPRODUCED_AND_FIXED)
            self.assertEqual(gh.pr_calls, 1)

    def test_recovers_existing_pr_when_crash_happens_before_journal_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_repo = root / "target_fork"
            _init_buggy_repo(target_repo)
            issue = GitHubIssue(number=8, title="Existing PR check", body="")
            cfg = NoxxConfig(
                github=GitHubConfig(fork_repo="org/fork", issue_repo="org/fork", base_branch="main"),
                paths=PathsConfig(target_repo_dir=target_repo, runtime_dir=root / "runtime"),
                sandbox=SandboxConfig(require_os_sandbox=False),
            )
            store = CheckpointStore(cfg.state_db_path)
            logger = RunLogger(cfg.logs_dir, "run-pr-idemp")
            gh = _FakeGitHub(issue)
            gh.existing_pr = "https://github.com/org/repo/pull/999"

            pipeline = IssuePipeline(
                config=cfg,
                store=store,
                logger=logger,
                github=gh,
                tirion=_CrashingThenFixingTirion(),
                sonar=_PassingSonar(),
                push_branch_fn=lambda wt, b, m: "abc",
            )
            cp = pipeline.store.load_checkpoint("run-pr-idemp", 8)
            self.assertIsNone(cp)

            from noxx.models import IssueCheckpoint

            cp = IssueCheckpoint(
                run_id="run-pr-idemp",
                issue_number=8,
                issue_title=issue.title,
                issue_url="",
                branch_name="noxx/issue-8",
                reproducer={"sha256": "deadbeef" * 8},
            )
            verify_res = VerificationResult(
                baseline_reproducer_failed=True,
                reproducer_hash_unchanged=True,
                post_patch_reproducer_passed=True,
                existing_tests_passed=True,
                sonarqube_gate_passed=True,
                verified=True,
                sonar_details="OK",
            )
            url = pipeline._create_draft_pr_idempotent("run-pr-idemp", issue, cp, target_repo, verify_res)
            self.assertEqual(url, "https://github.com/org/repo/pull/999")
            self.assertEqual(gh.pr_calls, 0)


if __name__ == "__main__":
    unittest.main()
