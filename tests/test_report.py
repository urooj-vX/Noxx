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


if __name__ == "__main__":
    unittest.main()
