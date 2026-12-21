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
from noxx.publication_errors import ManualReviewRequiredError, PublicationIntegrityError
from noxx.report import write_morning_report
from noxx.sandbox import SandboxIsolationError
from noxx.state import CheckpointStore
from noxx.tirion_runner import TirionRunResult

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _publication_fakes import InMemoryPushTransport  # noqa: E402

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
        from noxx.git_ops import head_commit

        return SonarResult(
            executed=True,
            passed=True,
            status="OK",
            sonar_status="OK",
            details="Passed",
            analysis_id="aid-state-1",
            ce_task_id="ce-state-1",
            project_key="proj",
            server_url="https://sonarcloud.io",
            revision=head_commit(worktree_dir),
        )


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
                push_transport=InMemoryPushTransport(),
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
                push_transport=InMemoryPushTransport(),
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

    def test_unproven_existing_pr_is_never_adopted_without_manifest_or_push(self) -> None:
        """Phase 12.2.10 (N3) intentionally reverses the old "adopt any open PR URL" behaviour.

        This fixture used to expect that a bare PR URL (on a *different* repository, with no
        verification manifest, commit or push journal) was adopted as this run's publication.
        That is exactly review finding N3. Now nothing is adopted and no duplicate PR is created;
        legitimate crash-after-PR recovery is covered by tests/test_phase_12_2_10.py.
        """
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
                push_transport=InMemoryPushTransport(),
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
            with self.assertRaises((PublicationIntegrityError, ManualReviewRequiredError)):
                pipeline._create_draft_pr_idempotent("run-pr-idemp", issue, cp, target_repo, verify_res)
            self.assertEqual(gh.pr_calls, 0)
            self.assertIsNone(store.get_journal("run-pr-idemp", 8, "create_draft_pr"))

    def test_durable_queue_initialization_idempotency_and_partial_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_repo = root / "target_fork"
            runtime_dir = root / "runtime"
            _init_buggy_repo(target_repo)
            store = CheckpointStore(runtime_dir / "state.db")
            run_id = "run-queue-init"
            store.start_run(run_id)

            i1 = GitHubIssue(
                number=10,
                title="First bug",
                body="```python\nfrom calc import divide\nassert divide(10, 2) == 5\n```",
            )
            i2 = GitHubIssue(number=20, title="Second unactionable", body="prose only")
            i3 = GitHubIssue(
                number=30,
                title="Third bug",
                body="```python\nfrom calc import divide\nassert divide(12, 3) == 4\n```",
            )

            # Duplicate submission is deduplicated and persisted as PENDING in order
            cps, dups = store.initialize_queue(run_id, [i1, i2, i1, i3])
            self.assertEqual(dups, [10])
            self.assertEqual([c.issue_number for c in cps], [10, 20, 30])
            self.assertTrue(all(c.stage == Stage.PENDING for c in cps))

            # Advance issue 10 and complete issue 30, then repeat queue submission -> idempotent
            c1 = store.load_checkpoint(run_id, 10)
            assert c1 is not None
            c1.stage = Stage.REPAIR
            store.save_checkpoint(c1)
            c3 = store.load_checkpoint(run_id, 30)
            assert c3 is not None
            c3.stage = Stage.DONE
            c3.outcome = Outcome.COULD_NOT_REPRODUCE
            store.save_checkpoint(c3)

            cps_again, _ = store.initialize_queue(run_id, [i1, i2, i3])
            self.assertEqual(cps_again[0].stage, Stage.REPAIR)
            self.assertEqual(cps_again[1].stage, Stage.PENDING)
            self.assertEqual(cps_again[2].stage, Stage.DONE)

            # Simulated restart before finishing remaining PENDING/REPAIR issues via resume_run
            incomplete = store.list_incomplete_issues(run_id)
            self.assertEqual([c.issue_number for c in incomplete], [10, 20])

            class _MultiGH(_FakeGitHub):
                def __init__(self) -> None:
                    super().__init__(i1)
                    self._map = {10: i1, 20: i2, 30: i3}

                def get_issue(self, issue_number: int) -> GitHubIssue:
                    return self._map[issue_number]

                def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None:  # noqa: ARG002
                    return None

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
            pipe = IssuePipeline(
                config=cfg,
                store=store,
                logger=RunLogger(cfg.logs_dir, run_id),
                github=_MultiGH(),
                tirion=_CrashingThenFixingTirion(),
                sonar=_PassingSonar(),
                push_transport=InMemoryPushTransport(),
            )
            # Verify queue restart from freshly initialized PENDING queue processes all 3
            runtime_dir2 = root / "runtime2"
            store2 = CheckpointStore(runtime_dir2 / "state.db")
            cfg2 = NoxxConfig(
                github=cfg.github,
                paths=PathsConfig(target_repo_dir=target_repo, runtime_dir=runtime_dir2),
                omega=cfg.omega,
                tirion=cfg.tirion,
                sandbox=cfg.sandbox,
                verification=cfg.verification,
                sonarqube=cfg.sonarqube,
            )
            run2 = "run-fresh-restart"
            store2.start_run(run2)
            store2.initialize_queue(run2, [i1, i2, i3])
            pipe2 = IssuePipeline(
                config=cfg2,
                store=store2,
                logger=RunLogger(cfg2.logs_dir, run2),
                github=_MultiGH(),
                tirion=_CrashingThenFixingTirion(),
                sonar=_PassingSonar(),
                push_transport=InMemoryPushTransport(),
            )
            resumed_fresh = pipe2.resume_run(run2)
            self.assertEqual([c.issue_number for c in resumed_fresh], [10, 20, 30])
            self.assertEqual(resumed_fresh[0].outcome, Outcome.REPRODUCED_AND_FIXED)
            self.assertEqual(resumed_fresh[1].outcome, Outcome.COULD_NOT_REPRODUCE)
            self.assertEqual(resumed_fresh[2].outcome, Outcome.REPRODUCED_AND_FIXED)

    def test_run_queue_fault_isolation_preserves_other_issues_and_writes_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_repo = root / "target_fork"
            runtime_dir = root / "runtime"
            _init_buggy_repo(target_repo)
            store = CheckpointStore(runtime_dir / "state.db")

            i1 = GitHubIssue(
                number=1,
                title="Exploding issue",
                body="```python\nfrom calc import divide\nassert divide(10, 2) == 5\n```",
            )
            i2 = GitHubIssue(
                number=2,
                title="Fixable issue",
                body="```python\nfrom calc import divide\nassert divide(10, 2) == 5\n```",
            )
            i3 = GitHubIssue(number=3, title="Prose only", body="no reproducer")

            class _QueueGH(_FakeGitHub):
                def __init__(self) -> None:
                    super().__init__(i1)

                def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None:  # noqa: ARG002
                    return None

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
            run_id = "run-fault-isolation"
            logger = RunLogger(cfg.logs_dir, run_id)
            pipe = IssuePipeline(
                config=cfg,
                store=store,
                logger=logger,
                github=_QueueGH(),
                tirion=_CrashingThenFixingTirion(),
                sonar=_PassingSonar(),
                push_transport=InMemoryPushTransport(),
            )
            orig_process = pipe.process_issue

            def _boom_on_issue_1(rid: str, issue: GitHubIssue):
                if issue.number == 1:
                    raise RuntimeError("Simulated per-issue push/runtime error")
                return orig_process(rid, issue)

            pipe.process_issue = _boom_on_issue_1  # type: ignore[method-assign]
            results = pipe.run_queue(run_id, [i1, i2, i3])
            self.assertEqual([c.issue_number for c in results], [1, 2, 3])
            self.assertEqual(results[0].stage, Stage.FAILED)
            self.assertEqual(results[0].failure_kind, "execution_failure")
            self.assertEqual(results[1].outcome, Outcome.REPRODUCED_AND_FIXED)
            self.assertEqual(results[2].outcome, Outcome.COULD_NOT_REPRODUCE)

            report_path = write_morning_report(
                store,
                run_id=run_id,
                target_repo="org/fork",
                output_path=cfg.report_path,
                log_path=logger.run_log_path,
            )
            report_text = report_path.read_text(encoding="utf-8")
            self.assertIn("**Execution failures:** 1", report_text)
            self.assertIn("**Reproduced and fixed:** 1", report_text)
            self.assertIn("**Couldn't reproduce:** 1", report_text)

            # Fatal sandbox error MUST abort rather than continuing blindly
            def _fatal_sandbox(rid: str, issue: GitHubIssue):
                raise SandboxIsolationError("sandbox broken")

            pipe.process_issue = _fatal_sandbox  # type: ignore[method-assign]
            with self.assertRaises(SandboxIsolationError):
                pipe.run_queue("run-fatal", [i2, i3])

    def test_terminal_failed_idempotency_explicit_retry_sequential_runs_and_started_logging(self) -> None:
        from noxx.stage_cli import execute_stage

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_repo = root / "target_fork"
            runtime_dir = root / "runtime"
            _init_buggy_repo(target_repo)
            store = CheckpointStore(runtime_dir / "state.db")

            i1 = GitHubIssue(
                number=51,
                title="Divide bug 1",
                body="```python\nfrom calc import divide\nassert divide(10, 2) == 5\n```",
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
            cfg_file = root / "noxx.toml"
            cfg_file.write_text("", encoding="utf-8")
            cfg.config_path = cfg_file

            # 1. Seed a terminal FAILED checkpoint in run-term and re-submit same run_id to run_queue.
            run_id = "run-term"
            store.start_run(run_id)
            store.initialize_queue(run_id, [i1])
            failed_cp = store.load_checkpoint(run_id, 51)
            assert failed_cp is not None
            failed_cp.stage = Stage.FAILED
            failed_cp.failure_kind = "execution_failure"
            failed_cp.error = "simulated terminal failure"
            store.save_checkpoint(failed_cp)

            tirion = _CrashingThenFixingTirion()
            gh = _FakeGitHub(i1)
            logger = RunLogger(cfg.logs_dir, run_id)
            pipe = IssuePipeline(
                config=cfg,
                store=store,
                logger=logger,
                github=gh,
                tirion=tirion,
                sonar=_PassingSonar(),
                push_transport=InMemoryPushTransport(),
            )

            res_repeat = pipe.run_queue(run_id, [i1])
            self.assertEqual(res_repeat[0].stage, Stage.FAILED)
            self.assertEqual(tirion.calls, [])
            with store._connect() as conn:
                run_row = conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            assert run_row is not None
            self.assertEqual(run_row["status"], "completed_with_failures")

            # Direct process_issue without retry_failed=True also leaves Stage.FAILED untouched.
            cp_direct = pipe.process_issue(run_id, i1)
            self.assertEqual(cp_direct.stage, Stage.FAILED)
            self.assertEqual(tirion.calls, [])

            # stage_cli.execute_stage refuses reprocessing terminal Stage.FAILED checkpoints.
            with self.assertRaises(RuntimeError):
                execute_stage(
                    stage="triage",
                    payload={"issueNumber": 51, "configPath": str(cfg_file), "runId": run_id},
                    github=gh,
                    tirion=tirion,
                    sonar=_PassingSonar(),
                )

            # Explicit retry_failed=True resumes cleanly and succeeds.
            cp_retried = pipe.process_issue(run_id, i1, retry_failed=True)
            self.assertEqual(cp_retried.stage, Stage.DONE)
            self.assertEqual(cp_retried.outcome, Outcome.REPRODUCED_AND_FIXED)

            # 2. Sequential run_id ("run-seq-2") on SAME runtime_dir/issue #51 does NOT fail with WorktreeStateError;
            #    it explicitly archives run-term's old worktree and completes cleanly while logging issue_started!
            run_seq_2 = "run-seq-2"
            logger2 = RunLogger(cfg.logs_dir, run_seq_2)
            pipe2 = IssuePipeline(
                config=cfg,
                store=store,
                logger=logger2,
                github=_FakeGitHub(i1),
                tirion=_CrashingThenFixingTirion(),
                sonar=_PassingSonar(),
                push_transport=InMemoryPushTransport(),
            )
            seq_results = pipe2.run_queue(run_seq_2, [i1])
            self.assertEqual(seq_results[0].stage, Stage.DONE)
            self.assertEqual(seq_results[0].outcome, Outcome.REPRODUCED_AND_FIXED)

            log_events = [
                __import__("json").loads(line)["event"]
                for line in logger2.run_log_path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertIn("issue_started", log_events)
            self.assertIn("worktree_archived", log_events)
            self.assertNotIn("issue_resumed", log_events)


if __name__ == "__main__":
    unittest.main()
