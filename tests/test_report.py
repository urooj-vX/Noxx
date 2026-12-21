from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from noxx.models import IssueCheckpoint, Outcome, Stage
from noxx.report import write_morning_report
from noxx.state import CheckpointStore


class MorningReportTests(unittest.TestCase):
    def test_renders_exact_outcomes_and_details(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = CheckpointStore(root / "state.db")
            run_id = "20261217T230000Z"
            store.start_run(run_id)

            store.save_checkpoint(
                IssueCheckpoint(
                    run_id=run_id,
                    issue_number=1,
                    issue_title="Crash on empty input",
                    issue_url="https://github.com/org/repo/issues/1",
                    stage=Stage.DONE,
                    outcome=Outcome.REPRODUCED_AND_FIXED,
                    draft_pr_url="https://github.com/org/fork/pull/10",
                    reproducer={"path": "/tmp/repro1.py", "sha256": "aabbccddeeff0011"},
                    repair_attempts=[{"attempt": 1}],
                    verification={"sonarqube_gate_passed": True, "failure_reasons": []},
                )
            )
            store.save_checkpoint(
                IssueCheckpoint(
                    run_id=run_id,
                    issue_number=2,
                    issue_title="Timeout on large file",
                    issue_url="https://github.com/org/repo/issues/2",
                    stage=Stage.DONE,
                    outcome=Outcome.REPRODUCED_ONLY,
                    repair_attempts=[
                        {"attempt": 1},
                        {"attempt": 2},
                        {
                            "attempt": 3,
                            "repair_outcome": "no_patch_applied",
                            "patch_applied": False,
                            "cli_outcome": "success",
                            "tirion_excerpt": "mutation lease blocked",
                        },
                    ],
                    verification={
                        "sonarqube_gate_passed": False,
                        "failure_reasons": ["SonarQube quality gate did not pass (ERROR)"],
                    },
                )
            )
            store.save_checkpoint(
                IssueCheckpoint(
                    run_id=run_id,
                    issue_number=3,
                    issue_title="Cannot repro flake",
                    issue_url="https://github.com/org/repo/issues/3",
                    stage=Stage.DONE,
                    outcome=Outcome.COULD_NOT_REPRODUCE,
                )
            )

            report_path = write_morning_report(
                store,
                run_id=run_id,
                target_repo="org/fork",
                output_path=root / "morning_report.md",
                log_path=root / "logs" / f"run-{run_id}.jsonl",
            )
            text = report_path.read_text(encoding="utf-8")

            self.assertIn("**Reproduced and fixed:** 1", text)
            self.assertIn("**Reproduced only:** 1", text)
            self.assertIn("**Couldn't reproduce:** 1", text)
            self.assertIn("https://github.com/org/fork/pull/10", text)
            self.assertIn("SonarQube quality gate did not pass (ERROR)", text)
            self.assertIn("repair_outcome=`no_patch_applied`", text)
            self.assertIn("patch_applied=`False`", text)
            self.assertIn("mutation lease blocked", text)

    def test_distinguishes_all_five_report_classifications(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = CheckpointStore(root / "state.db")
            run_id = "run-5-states"
            store.start_run(run_id)
            store.save_checkpoint(
                IssueCheckpoint(
                    run_id=run_id,
                    issue_number=1,
                    issue_title="Fixed issue",
                    issue_url="",
                    stage=Stage.DONE,
                    queue_position=0,
                    outcome=Outcome.REPRODUCED_AND_FIXED,
                    draft_pr_url="https://github.com/org/fork/pull/1",
                )
            )
            store.save_checkpoint(
                IssueCheckpoint(
                    run_id=run_id,
                    issue_number=2,
                    issue_title="Gate rejected",
                    issue_url="",
                    stage=Stage.DONE,
                    queue_position=1,
                    outcome=Outcome.REPRODUCED_ONLY,
                    failure_kind="verification_failure",
                    verification={"sonarqube_gate_passed": False, "failure_reasons": ["gate failed"]},
                )
            )
            store.save_checkpoint(
                IssueCheckpoint(
                    run_id=run_id,
                    issue_number=3,
                    issue_title="Inconclusive prose",
                    issue_url="",
                    stage=Stage.DONE,
                    queue_position=2,
                    outcome=Outcome.COULD_NOT_REPRODUCE,
                )
            )
            store.save_checkpoint(
                IssueCheckpoint(
                    run_id=run_id,
                    issue_number=4,
                    issue_title="Worktree dirty failure",
                    issue_url="",
                    stage=Stage.FAILED,
                    queue_position=3,
                    failure_kind="execution_failure",
                    error="Worktree is dirty",
                )
            )
            store.save_checkpoint(
                IssueCheckpoint(
                    run_id=run_id,
                    issue_number=5,
                    issue_title="Repro only no gate error",
                    issue_url="",
                    stage=Stage.DONE,
                    queue_position=4,
                    outcome=Outcome.REPRODUCED_ONLY,
                )
            )
            path = write_morning_report(
                store,
                run_id=run_id,
                target_repo="org/fork",
                output_path=root / "morning_report.md",
            )
            text = path.read_text(encoding="utf-8")
            self.assertIn("**Verification failures:** 1", text)
            self.assertIn("**Execution failures:** 1", text)
            self.assertIn("`verified fix`", text)
            self.assertIn("`verification failure`", text)
            self.assertIn("`couldn't reproduce`", text)
            self.assertIn("`execution failure`", text)
            self.assertIn("`reproduced only`", text)

    def test_cli_preserves_primary_exceptions_over_report_or_db_failures(self) -> None:
        _legacy = __import__('unittest.mock', fromlist=['patch']).patch.object(__import__('noxx.cli', fromlist=['cli']), "_LEGACY_HOST_PIPELINE_FOR_TESTS", True)  # Phase 8: explicit legacy-fixture opt-in
        _legacy.start()
        self.addCleanup(_legacy.stop)
        import io
        import sqlite3
        import sys
        from unittest.mock import patch

        from noxx import cli
        from noxx.sandbox import SandboxIsolationError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_repo = root / "target"
            target_repo.mkdir()
            runtime_dir = root / "rt"
            cfg_file = root / "noxx.toml"
            cfg_file.write_text(
                f'[github]\nfork_repo = "org/fork"\nissue_repo = "org/fork"\n'
                f'[paths]\ntarget_repo_dir = "{target_repo}"\nruntime_dir = "{runtime_dir}"\n',
                encoding="utf-8",
            )
            existing_report = runtime_dir / "morning_report.md"
            existing_report.parent.mkdir(parents=True, exist_ok=True)
            existing_report.write_text("KEEP EXISTING REPORT\n", encoding="utf-8")

            # 1. list_issues failure must NOT overwrite existing report
            class _FailingListGH:
                def list_issues(self, *, label: str, limit: int):  # noqa: ARG002
                    raise RuntimeError("gh api down")

            with patch("noxx.cli.GhCliClient", return_value=_FailingListGH()):
                with self.assertRaises(RuntimeError) as ctx:
                    cli.main(["run-queue", "--config", str(cfg_file), "--run-id", "r-list-fail"])
            self.assertIn("gh api down", str(ctx.exception))
            self.assertEqual(existing_report.read_text(encoding="utf-8"), "KEEP EXISTING REPORT\n")

            # 2. Primary SandboxIsolationError / sqlite3.Error must NOT be masked when write_morning_report raises
            class _FailingPipe:
                class github:
                    @staticmethod
                    def list_issues(*, label: str, limit: int):  # noqa: ARG002
                        return []

                @staticmethod
                def run_queue(run_id: str, issues: list):  # noqa: ARG002
                    raise SandboxIsolationError("primary sandbox abort")

                @staticmethod
                def resume_run(run_id: str):  # noqa: ARG002
                    raise sqlite3.OperationalError("primary sqlite disk full")

            err_buf = io.StringIO()
            old_stderr = sys.stderr
            sys.stderr = err_buf
            try:
                with (
                    patch("noxx.cli.GhCliClient", return_value=_FailingPipe.github),
                    patch("noxx.cli.IssuePipeline", return_value=_FailingPipe()),
                    patch("noxx.cli.write_morning_report", side_effect=OSError("secondary disk error")),
                ):
                    with self.assertRaises(SandboxIsolationError) as sb_ctx:
                        cli.main(["run-queue", "--config", str(cfg_file), "--run-id", "r-sb-fail"])
                    self.assertIn("primary sandbox abort", str(sb_ctx.exception))

                    store = CheckpointStore(runtime_dir / "state.db")
                    store.start_run("r-resume-fail")
                    with self.assertRaises(sqlite3.OperationalError) as db_ctx:
                        cli.main(["resume", "--config", str(cfg_file), "--run-id", "r-resume-fail"])
                    self.assertIn("primary sqlite disk full", str(db_ctx.exception))
            finally:
                sys.stderr = old_stderr
            self.assertIn("failed to write morning report after error", err_buf.getvalue())

            # 3. Secondary write failure on an otherwise succeeding run still raises
            class _OkPipe:
                class github:
                    @staticmethod
                    def list_issues(*, label: str, limit: int):  # noqa: ARG002
                        return []

                @staticmethod
                def run_queue(run_id: str, issues: list):  # noqa: ARG002
                    return []

            with (
                patch("noxx.cli.GhCliClient", return_value=_OkPipe.github),
                patch("noxx.cli.IssuePipeline", return_value=_OkPipe()),
                patch("noxx.cli.write_morning_report", side_effect=OSError("cannot write report")),
            ):
                with self.assertRaises(OSError):
                    cli.main(["run-queue", "--config", str(cfg_file), "--run-id", "r-report-err"])

    def test_manual_review_required_is_not_double_counted_as_incomplete(self) -> None:
        from noxx.report import render_morning_report

        run_id = "run-exclusive-counts"
        cps = [
            IssueCheckpoint(run_id=run_id, issue_number=1, issue_title="Fixed", issue_url="", stage=Stage.DONE, outcome=Outcome.REPRODUCED_AND_FIXED),
            IssueCheckpoint(run_id=run_id, issue_number=2, issue_title="Manual PR", issue_url="", stage=Stage.FAILED, failure_kind="manual_review_required", error="needs manual review"),
            IssueCheckpoint(run_id=run_id, issue_number=3, issue_title="Exec Err", issue_url="", stage=Stage.FAILED, failure_kind="execution_failure", error="boom"),
            IssueCheckpoint(run_id=run_id, issue_number=4, issue_title="Repro Only", issue_url="", stage=Stage.DONE, outcome=Outcome.REPRODUCED_ONLY),
            IssueCheckpoint(run_id=run_id, issue_number=5, issue_title="No Repro", issue_url="", stage=Stage.DONE, outcome=Outcome.COULD_NOT_REPRODUCE),
            IssueCheckpoint(run_id=run_id, issue_number=6, issue_title="Interrupted", issue_url="", stage=Stage.REPAIR),
        ]
        rep = render_morning_report(cps, run_id=run_id, target_repo="org/fork")
        self.assertIn("**Issues queued/processed:** 6", rep)
        self.assertIn("**Reproduced and fixed:** 1", rep)
        self.assertIn("**Reproduced only:** 1", rep)
        self.assertIn("**Couldn't reproduce:** 1", rep)
        self.assertIn("**Execution failures:** 1", rep)
        self.assertIn("**Manual review required:** 1", rep)
        self.assertIn("**Incomplete / interrupted:** 1", rep)

        # If zero checkpoints are incomplete/interrupted, header line must be omitted even when manual_review_required > 0
        rep_no_inc = render_morning_report(cps[:5], run_id=run_id, target_repo="org/fork")
        self.assertIn("**Manual review required:** 1", rep_no_inc)
        self.assertNotIn("Incomplete / interrupted", rep_no_inc)


if __name__ == "__main__":
    unittest.main()
