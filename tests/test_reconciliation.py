from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from noxx.config import (
    GitHubConfig,
    NoxxConfig,
    PathsConfig,
    SandboxConfig,
    SonarQubeConfig,
    TirionConfig,
    VerificationConfig,
)
from noxx.git_ops import (
    compute_worktree_diff_fingerprint,
    head_commit,
    prepare_issue_worktree,
)
from noxx.models import RepairAttemptRecord, ReproducerArtifact, SonarResult
from noxx.reproducer_guard import ReproducerGuard
from noxx.roles.repair import reconcile_attempt_with_sonar


class ReconciliationTests(unittest.TestCase):
    def _setup_fixture(
        self, root: Path
    ) -> tuple[NoxxConfig, Path, str, ReproducerGuard, ReproducerArtifact, str, RepairAttemptRecord, SonarResult]:
        target_repo = root / "target_repo"
        target_repo.mkdir(parents=True)
        (target_repo / "calc.py").write_text(
            "def discount(p: float, pct: float) -> float:\n    return p * (1 - pct / 1000.0)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-b", "main"], cwd=target_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=target_repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=target_repo, check=True)
        subprocess.run(["git", "add", "calc.py"], cwd=target_repo, check=True)
        subprocess.run(["git", "commit", "-m", "baseline"], cwd=target_repo, check=True, capture_output=True)

        rt = root / "rt"
        wt, _, base_sha = prepare_issue_worktree(target_repo, rt / "worktrees", issue_number=1, base_branch="main")
        (wt / "calc.py").write_text(
            "def discount(p: float, pct: float) -> float:\n    return p * (1 - pct / 100.0)\n",
            encoding="utf-8",
        )
        diff_fp = compute_worktree_diff_fingerprint(wt)

        guard = ReproducerGuard(rt / "reproducers")
        repro_path, repro_sha = guard.write_and_lock(
            1,
            "from calc import discount\ndef test_repro():\n    assert discount(100, 20) == 80.0\n",
            worktree_dir=wt,
        )
        repro = ReproducerArtifact(
            path=str(repro_path),
            sha256=repro_sha,
            baseline_commit=base_sha,
            baseline_failed=True,
            baseline_output="AssertionError",
        )
        attempt = RepairAttemptRecord(
            attempt=1,
            tirion_exit_code=0,
            tirion_outcome="success",
            tirion_session_id="sess_test",
            cli_outcome="success",
            repair_outcome="patch_failed_verification",
            patch_applied=True,
            reproducer_passed=True,
            existing_tests_passed=True,
            sonar_passed=False,
        )
        cfg = NoxxConfig(
            github=GitHubConfig(fork_repo="o/f", issue_repo="o/f"),
            paths=PathsConfig(target_repo_dir=target_repo, runtime_dir=rt),
            tirion=TirionConfig(max_repair_attempts=1),
            sandbox=SandboxConfig(require_os_sandbox=False),
            verification=VerificationConfig(),
            sonarqube=SonarQubeConfig(
                enabled=True,
                host_url="https://sonarqube.us",
                region="us",
                project_key="urooj-vX_noxx-sandbox-lab",
                organization="urooj-vx",
            ),
        )
        sonar_ok = SonarResult(
            executed=True,
            passed=True,
            status="OK",
            sonar_status="OK",
            details="All quality gate conditions passed.",
            analysis_id="analysis-uuid-123",
            ce_task_id="ce-task-123",
            project_key="urooj-vX_noxx-sandbox-lab",
            server_url="https://sonarqube.us",
        )
        return cfg, wt, base_sha, guard, repro, diff_fp, attempt, sonar_ok

    def test_1_all_mandatory_gates_and_provenance_passing_promotes_verified_fix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, wt, base_sha, guard, repro, diff_fp, attempt, sonar_ok = self._setup_fixture(Path(tmp))
            res = reconcile_attempt_with_sonar(
                attempt_record=attempt,
                reproducer=repro,
                worktree_dir=wt,
                sonar_result=sonar_ok,
                guard=guard,
                config=cfg,
                expected_baseline_commit=base_sha,
                expected_diff_fingerprint=diff_fp,
                expected_analysis_id="analysis-uuid-123",
                expected_ce_task_id="ce-task-123",
                scanned_diff_fingerprint=diff_fp,
            )
            self.assertTrue(res.reconciled)
            self.assertTrue(res.verified)
            self.assertEqual(res.attempt_record.repair_outcome, "verified_fix")
            self.assertTrue(res.attempt_record.sonar_passed)
            self.assertEqual(res.attempt_record.sonar_status, "OK")
            self.assertEqual(res.attempt_record.sonar_analysis_id, "analysis-uuid-123")
            self.assertEqual(res.attempt_record.sonar_ce_task_id, "ce-task-123")
            self.assertEqual(res.attempt_record.diff_fingerprint, diff_fp)
            self.assertEqual(res.verification.sonar_analysis_id, "analysis-uuid-123")
            self.assertTrue(res.verification.verified)

    def test_2_missing_sonarqube_evidence_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, wt, base_sha, guard, repro, diff_fp, attempt, _ = self._setup_fixture(Path(tmp))
            res = reconcile_attempt_with_sonar(
                attempt_record=attempt,
                reproducer=repro,
                worktree_dir=wt,
                sonar_result=None,
                guard=guard,
                config=cfg,
                expected_baseline_commit=base_sha,
                expected_diff_fingerprint=diff_fp,
                scanned_diff_fingerprint=diff_fp,
            )
            self.assertFalse(res.reconciled)
            self.assertFalse(res.verified)
            self.assertEqual(res.attempt_record.repair_outcome, "patch_failed_verification")
            self.assertFalse(res.attempt_record.sonar_passed)

    def test_3_quality_gate_failed_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, wt, base_sha, guard, repro, diff_fp, attempt, _ = self._setup_fixture(Path(tmp))
            failed_sonar = SonarResult(
                executed=True,
                passed=False,
                status="ERROR",
                sonar_status="ERROR",
                details="Coverage below threshold",
                analysis_id="analysis-uuid-123",
                ce_task_id="ce-task-123",
                project_key=cfg.sonarqube.project_key,
                server_url=cfg.sonarqube.host_url,
            )
            res = reconcile_attempt_with_sonar(
                attempt_record=attempt,
                reproducer=repro,
                worktree_dir=wt,
                sonar_result=failed_sonar,
                guard=guard,
                config=cfg,
                expected_baseline_commit=base_sha,
                expected_diff_fingerprint=diff_fp,
                expected_analysis_id="analysis-uuid-123",
                scanned_diff_fingerprint=diff_fp,
            )
            self.assertFalse(res.reconciled)
            self.assertFalse(res.verified)
            self.assertEqual(res.attempt_record.repair_outcome, "patch_failed_verification")

    def test_4_quality_gate_missing_or_malformed_status_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, wt, base_sha, guard, repro, diff_fp, attempt, _ = self._setup_fixture(Path(tmp))
            for bad_status in ("", "PENDING", "WARN", "API_ERROR", "UNKNOWN"):
                bad_sonar = SonarResult(
                    executed=True,
                    passed=True,  # even if inconsistently flagged passed=True
                    status=bad_status,
                    sonar_status=bad_status,
                    analysis_id="analysis-uuid-123",
                    ce_task_id="ce-task-123",
                    project_key=cfg.sonarqube.project_key,
                    server_url=cfg.sonarqube.host_url,
                )
                res = reconcile_attempt_with_sonar(
                    attempt_record=attempt,
                    reproducer=repro,
                    worktree_dir=wt,
                    sonar_result=bad_sonar,
                    guard=guard,
                    config=cfg,
                    expected_baseline_commit=base_sha,
                    expected_diff_fingerprint=diff_fp,
                    expected_analysis_id="analysis-uuid-123",
                    scanned_diff_fingerprint=diff_fp,
                )
                self.assertFalse(res.reconciled, msg=f"Status {bad_status!r} must fail closed")
                self.assertFalse(res.verified)

    def test_5_analysis_id_mismatch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, wt, base_sha, guard, repro, diff_fp, attempt, sonar_ok = self._setup_fixture(Path(tmp))
            res = reconcile_attempt_with_sonar(
                attempt_record=attempt,
                reproducer=repro,
                worktree_dir=wt,
                sonar_result=sonar_ok,
                guard=guard,
                config=cfg,
                expected_baseline_commit=base_sha,
                expected_diff_fingerprint=diff_fp,
                expected_analysis_id="different-analysis-id",
                scanned_diff_fingerprint=diff_fp,
            )
            self.assertFalse(res.reconciled)
            self.assertIn("analysis_id mismatch", " ".join(res.failure_reasons))

    def test_6_project_key_or_server_mismatch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, wt, base_sha, guard, repro, diff_fp, attempt, sonar_ok = self._setup_fixture(Path(tmp))
            wrong_proj = SonarResult(
                executed=True,
                passed=True,
                status="OK",
                sonar_status="OK",
                analysis_id="analysis-uuid-123",
                project_key="unrelated-proj",
                server_url="https://sonarqube.us",
            )
            res_p = reconcile_attempt_with_sonar(
                attempt_record=attempt,
                reproducer=repro,
                worktree_dir=wt,
                sonar_result=wrong_proj,
                guard=guard,
                config=cfg,
                expected_baseline_commit=base_sha,
                expected_diff_fingerprint=diff_fp,
                expected_analysis_id="analysis-uuid-123",
                scanned_diff_fingerprint=diff_fp,
            )
            self.assertFalse(res_p.reconciled)
            self.assertIn("project_key mismatch", " ".join(res_p.failure_reasons))

            wrong_srv = SonarResult(
                executed=True,
                passed=True,
                status="OK",
                sonar_status="OK",
                analysis_id="analysis-uuid-123",
                project_key=cfg.sonarqube.project_key,
                server_url="https://sonarcloud.io",
            )
            res_s = reconcile_attempt_with_sonar(
                attempt_record=attempt,
                reproducer=repro,
                worktree_dir=wt,
                sonar_result=wrong_srv,
                guard=guard,
                config=cfg,
                expected_baseline_commit=base_sha,
                expected_diff_fingerprint=diff_fp,
                expected_analysis_id="analysis-uuid-123",
                scanned_diff_fingerprint=diff_fp,
            )
            self.assertFalse(res_s.reconciled)
            self.assertIn("server_url mismatch", " ".join(res_s.failure_reasons))

    def test_7_baseline_sha_mismatch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, wt, base_sha, guard, repro, diff_fp, attempt, sonar_ok = self._setup_fixture(Path(tmp))
            self.assertEqual(head_commit(wt), base_sha)
            res = reconcile_attempt_with_sonar(
                attempt_record=attempt,
                reproducer=repro,
                worktree_dir=wt,
                sonar_result=sonar_ok,
                guard=guard,
                config=cfg,
                expected_baseline_commit="0000000000000000000000000000000000000000",
                expected_diff_fingerprint=diff_fp,
                expected_analysis_id="analysis-uuid-123",
                scanned_diff_fingerprint=diff_fp,
            )
            self.assertFalse(res.reconciled)
            self.assertIn("Worktree HEAD", " ".join(res.failure_reasons))

    def test_8_repaired_worktree_diff_fingerprint_and_scanned_correspondence_mismatch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, wt, base_sha, guard, repro, diff_fp, attempt, sonar_ok = self._setup_fixture(Path(tmp))
            # Missing scanned_diff_fingerprint fails closed even with OK SonarResult
            res_missing_corr = reconcile_attempt_with_sonar(
                attempt_record=attempt,
                reproducer=repro,
                worktree_dir=wt,
                sonar_result=sonar_ok,
                guard=guard,
                config=cfg,
                expected_baseline_commit=base_sha,
                expected_diff_fingerprint=diff_fp,
                expected_analysis_id="analysis-uuid-123",
                scanned_diff_fingerprint="",
            )
            self.assertFalse(res_missing_corr.reconciled)
            self.assertIn("scanned_diff_fingerprint", " ".join(res_missing_corr.failure_reasons))

            # Post-repair source drift detected via diff fingerprint
            (wt / "calc.py").write_text(
                "def discount(p: float, pct: float) -> float:\n    return p * (1 - pct / 50.0)\n",
                encoding="utf-8",
            )
            res_drift = reconcile_attempt_with_sonar(
                attempt_record=attempt,
                reproducer=repro,
                worktree_dir=wt,
                sonar_result=sonar_ok,
                guard=guard,
                config=cfg,
                expected_baseline_commit=base_sha,
                expected_diff_fingerprint=diff_fp,
                expected_analysis_id="analysis-uuid-123",
                scanned_diff_fingerprint=diff_fp,
            )
            self.assertFalse(res_drift.reconciled)
            self.assertIn("diff fingerprint mismatch", " ".join(res_drift.failure_reasons))

    def test_9_reproducer_hash_mismatch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, wt, base_sha, guard, repro, diff_fp, attempt, sonar_ok = self._setup_fixture(Path(tmp))
            repro_path = Path(repro.path)
            os.chmod(repro_path, stat.S_IRUSR | stat.S_IWUSR)
            repro_path.write_text("def test_repro():\n    assert True\n", encoding="utf-8")
            os.chmod(repro_path, stat.S_IRUSR)

            res = reconcile_attempt_with_sonar(
                attempt_record=attempt,
                reproducer=repro,
                worktree_dir=wt,
                sonar_result=sonar_ok,
                guard=guard,
                config=cfg,
                expected_baseline_commit=base_sha,
                expected_diff_fingerprint=diff_fp,
                expected_analysis_id="analysis-uuid-123",
                scanned_diff_fingerprint=diff_fp,
            )
            self.assertFalse(res.reconciled)
            self.assertFalse(res.verification.reproducer_hash_unchanged)
            self.assertIn("reproducer integrity failed", " ".join(res.failure_reasons).lower())


if __name__ == "__main__":
    unittest.main()
