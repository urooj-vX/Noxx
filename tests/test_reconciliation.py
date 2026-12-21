from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from noxx.git_ops import capture_worktree_snapshot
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
from noxx.roles.reproduce import capture_baseline_suite_evidence
from noxx.roles.verify import VerifyRole
from noxx.sandbox import SandboxRunner
from noxx.sonarqube import SonarQubeClient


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
        (target_repo / "test_calc.py").write_text(
            "import unittest\nfrom calc import discount\n\n"
            "class CalcTests(unittest.TestCase):\n"
            "    def test_zero_discount(self) -> None:\n"
            "        self.assertEqual(discount(100, 0), 100)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "calc.py", "test_calc.py"], cwd=target_repo, check=True)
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
            revision=base_sha,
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

    def test_10_verify_role_avoids_duplicate_sonar_scan_and_fails_closed_on_provenance_mismatch(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, wt, base_sha, guard, repro, diff_fp, attempt, sonar_ok = self._setup_fixture(Path(tmp))
            cfg.verification = VerificationConfig(
                existing_test_command=[sys.executable, "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"],
                reproducer_command=[
                    sys.executable,
                    "-c",
                    (
                        "import importlib.util, sys; "
                        "spec = importlib.util.spec_from_file_location('repro', sys.argv[1]); "
                        "mod = importlib.util.module_from_spec(spec); "
                        "spec.loader.exec_module(mod); "
                        "mod.test_repro()"
                    ),
                ],
            )
            # Real baseline suite inventory captured on the unpatched baseline checkout (production path).
            repro = ReproducerArtifact(
                **{
                    **repro.__dict__,
                    **capture_baseline_suite_evidence(
                        cfg.verification,
                        SandboxRunner(Path(tmp) / "sb-base", require_os_sandbox=False),
                        issue_number=1,
                        worktree_dir=cfg.paths.target_repo_dir,
                    ),
                }
            )
            provenanced_attempt = RepairAttemptRecord(
                **{
                    **attempt.__dict__,
                    "repair_outcome": "verified_fix",
                    "sonar_passed": True,
                    "sonar_status": "OK",
                    "sonar_analysis_id": "analysis-uuid-123",
                    "sonar_ce_task_id": "ce-task-123",
                    "sonar_project_key": cfg.sonarqube.project_key,
                    "sonar_server_url": cfg.sonarqube.host_url,
                    "baseline_commit": base_sha,
                    "diff_fingerprint": diff_fp,
                    "reproducer_sha256": repro.sha256,
                    # Phase 12.2.10: production repair attempts record that Sonar scanned an
                    # isolated export of exactly this snapshot; only such scans are reusable.
                    "sonar_scan_isolated": True,
                    "sonar_snapshot_digest": capture_worktree_snapshot(wt).content_digest,
                }
            )
            sb = SandboxRunner(Path(tmp) / "sb", require_os_sandbox=False)
            client = SonarQubeClient(cfg.sonarqube, sandbox=sb)

            check_calls = 0
            fetch_calls: list[tuple[str, str, str, str]] = []

            def _forbidden_rescan(**kwargs):  # noqa: ARG001
                nonlocal check_calls
                check_calls += 1
                return sonar_ok

            def _mock_fetch_by_id(
                *,
                analysis_id: str,
                ce_task_id: str = "",
                expected_project_key: str = "",
                expected_server_url: str = "",
            ) -> SonarResult:
                fetch_calls.append((analysis_id, ce_task_id, expected_project_key, expected_server_url))
                return sonar_ok

            client.check_quality_gate = _forbidden_rescan  # type: ignore[method-assign]
            client.fetch_quality_gate_by_analysis_id = _mock_fetch_by_id  # type: ignore[method-assign]

            v_role = VerifyRole(config=cfg, guard=guard, sandbox=sb, sonar=client)
            v_ok = v_role.run(
                repro,
                worktree_dir=wt,
                branch_name="noxx/issue-1",
                latest_attempt=provenanced_attempt,
            )
            self.assertTrue(v_ok.verified, msg=v_ok.failure_reasons)
            self.assertEqual(check_calls, 0)
            self.assertEqual(
                fetch_calls,
                [("analysis-uuid-123", "ce-task-123", cfg.sonarqube.project_key, cfg.sonarqube.host_url.rstrip("/"))],
            )

            # D-3: Mismatched attempt project_key / server_url fail closed without calling fetch_quality_gate_by_analysis_id
            bad_proj_attempt = RepairAttemptRecord(
                **{**provenanced_attempt.__dict__, "sonar_project_key": "other_org_proj"}
            )
            v_bad_proj = v_role.run(
                repro, worktree_dir=wt, branch_name="noxx/issue-1", latest_attempt=bad_proj_attempt
            )
            self.assertFalse(v_bad_proj.verified)
            self.assertFalse(v_bad_proj.sonarqube_gate_passed)
            self.assertEqual(v_bad_proj.sonar_status, "PROVENANCE_MISMATCH")

            bad_srv_attempt = RepairAttemptRecord(
                **{**provenanced_attempt.__dict__, "sonar_server_url": "https://sonarcloud.io"}
            )
            v_bad_srv = v_role.run(
                repro, worktree_dir=wt, branch_name="noxx/issue-1", latest_attempt=bad_srv_attempt
            )
            self.assertFalse(v_bad_srv.verified)
            self.assertFalse(v_bad_srv.sonarqube_gate_passed)
            self.assertEqual(v_bad_srv.sonar_status, "PROVENANCE_MISMATCH")
            self.assertEqual(len(fetch_calls), 1)

            # D-3: Mismatched project_key / server_url returned by fetch_quality_gate_by_analysis_id also fail closed
            def _mock_fetch_wrong_proj(**kwargs) -> SonarResult:  # noqa: ARG001
                return SonarResult(
                    executed=True,
                    passed=True,
                    status="OK",
                    sonar_status="OK",
                    analysis_id="analysis-uuid-123",
                    ce_task_id="ce-task-123",
                    project_key="other_org_proj",
                    server_url=cfg.sonarqube.host_url,
                )

            def _mock_fetch_wrong_srv(**kwargs) -> SonarResult:  # noqa: ARG001
                return SonarResult(
                    executed=True,
                    passed=True,
                    status="OK",
                    sonar_status="OK",
                    analysis_id="analysis-uuid-123",
                    ce_task_id="ce-task-123",
                    project_key=cfg.sonarqube.project_key,
                    server_url="https://sonarcloud.io",
                )

            client.fetch_quality_gate_by_analysis_id = _mock_fetch_wrong_proj  # type: ignore[method-assign]
            v_ret_proj = v_role.run(
                repro, worktree_dir=wt, branch_name="noxx/issue-1", latest_attempt=provenanced_attempt
            )
            self.assertFalse(v_ret_proj.verified)
            self.assertFalse(v_ret_proj.sonarqube_gate_passed)
            self.assertEqual(v_ret_proj.sonar_status, "PROVENANCE_MISMATCH")

            client.fetch_quality_gate_by_analysis_id = _mock_fetch_wrong_srv  # type: ignore[method-assign]
            v_ret_srv = v_role.run(
                repro, worktree_dir=wt, branch_name="noxx/issue-1", latest_attempt=provenanced_attempt
            )
            self.assertFalse(v_ret_srv.verified)
            self.assertFalse(v_ret_srv.sonarqube_gate_passed)
            self.assertEqual(v_ret_srv.sonar_status, "PROVENANCE_MISMATCH")

            # D-3: Missing/empty provenance project_key or server_url fails closed (never falls through)
            for empty_field in ("sonar_project_key", "sonar_server_url"):
                empty_prov_attempt = RepairAttemptRecord(
                    **{**provenanced_attempt.__dict__, empty_field: ""}
                )
                v_empty_prov = v_role.run(
                    repro, worktree_dir=wt, branch_name="noxx/issue-1", latest_attempt=empty_prov_attempt
                )
                self.assertFalse(v_empty_prov.verified, msg=f"Allowed empty {empty_field}")
                self.assertFalse(v_empty_prov.sonarqube_gate_passed)
                self.assertEqual(v_empty_prov.sonar_status, "PROVENANCE_MISMATCH")

            client.fetch_quality_gate_by_analysis_id = _mock_fetch_by_id  # type: ignore[method-assign]

            # Mismatched diff_fingerprint fails closed without trusting stale attempt
            bad_attempt = RepairAttemptRecord(
                **{**provenanced_attempt.__dict__, "diff_fingerprint": "wrong-fp"}
            )
            v_bad = v_role.run(
                repro, worktree_dir=wt, branch_name="noxx/issue-1", latest_attempt=bad_attempt
            )
            self.assertFalse(v_bad.verified)
            self.assertFalse(v_bad.sonarqube_gate_passed)
            self.assertIn("PROVENANCE_MISMATCH", v_bad.sonar_status)

            # Missing analysisId fails closed
            no_aid_attempt = RepairAttemptRecord(
                **{**provenanced_attempt.__dict__, "sonar_analysis_id": ""}
            )
            v_no_aid = v_role.run(
                repro, worktree_dir=wt, branch_name="noxx/issue-1", latest_attempt=no_aid_attempt
            )
            self.assertFalse(v_no_aid.verified)
            self.assertIn("PROVENANCE_MISMATCH", v_no_aid.sonar_status)

            # Mismatched baseline_commit fails closed
            bad_sha_attempt = RepairAttemptRecord(
                **{**provenanced_attempt.__dict__, "baseline_commit": "deadbeef" * 5}
            )
            v_bad_sha = v_role.run(
                repro, worktree_dir=wt, branch_name="noxx/issue-1", latest_attempt=bad_sha_attempt
            )
            self.assertFalse(v_bad_sha.verified)
            self.assertFalse(v_bad_sha.sonarqube_gate_passed)
            self.assertIn("PROVENANCE_MISMATCH", v_bad_sha.sonar_status)

            # Failure to read HEAD (VerifyRole reads it via the pre-execution snapshot) MUST fail closed
            from unittest.mock import patch

            # Phase 12.2.10: the snapshot is taken by the isolated-gate runner; when it cannot be
            # read, NOTHING runs (no tests, no Sonar, no provenance reuse) - stricter than the
            # previous "run Sonar, then report PROVENANCE_MISMATCH" behaviour.
            check_calls_before, fetch_calls_before = check_calls, len(fetch_calls)
            with patch("noxx.roles.isolated_gates.capture_worktree_snapshot", side_effect=RuntimeError("corrupt HEAD")):
                v_no_head = v_role.run(
                    repro,
                    worktree_dir=wt,
                    branch_name="noxx/issue-1",
                    latest_attempt=provenanced_attempt,
                )
            self.assertFalse(v_no_head.verified)
            self.assertFalse(v_no_head.sonarqube_gate_passed)
            self.assertNotEqual(v_no_head.sonar_status, "OK")
            self.assertEqual((check_calls, len(fetch_calls)), (check_calls_before, fetch_calls_before))
            self.assertTrue(any("Unable to snapshot worktree" in r for r in v_no_head.failure_reasons))


if __name__ == "__main__":
    unittest.main()
