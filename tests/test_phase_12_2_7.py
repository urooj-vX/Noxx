"""Phase 12.2.7 adversarial tests: TOCTOU manifest, Sonar fail-closed, test inventory, and publication locks."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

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
from noxx.git_ops import (
    commit_and_push_branch,
    compute_worktree_diff_fingerprint,
    head_commit,
    list_changed_files,
    prepare_issue_worktree,
)
from noxx.logging_utils import RunLogger
from noxx.models import (
    GitHubIssue,
    IssueCheckpoint,
    Outcome,
    ReproducerArtifact,
    SonarResult,
    Stage,
    TriageResult,
    VerificationResult,
)
from noxx.pipeline import IssuePipeline
from noxx.publication import (
    PublicationIntegrityError,
    PublicationLockError,
    VerificationManifest,
    build_verification_manifest,
    revalidate_worktree_against_manifest,
    validate_commit_against_manifest,
)
from noxx.reproducer_guard import ReproducerGuard
from noxx.roles.reproduce import ReproduceRole
from noxx.roles.verify import (
    VerifyRole,
    assess_suite_comparability_with_evidence,
    evaluate_test_gates,
    parse_suite_execution_evidence,
)
from noxx.sandbox import SandboxResult, SandboxRunner
from noxx.sonarqube import SonarQubeClient
from noxx.state import CheckpointStore
from noxx.tirion_runner import TirionRunResult


class _FakeHttpResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _init_repo_with_bare_remote(root: Path) -> tuple[Path, Path]:
    repo = root / "target_repo"
    bare = root / "remote.git"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_math_ops.py").write_text(
        "import unittest\nfrom src.math_ops import add\n\n"
        "class MathTests(unittest.TestCase):\n"
        "    def test_add_positive(self) -> None:\n"
        "        self.assertEqual(add(2, 3), 5)\n"
        "    def test_add_zero(self) -> None:\n"
        "        self.assertEqual(add(5, 0), 5)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "baseline"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=repo, check=True)
    return repo, bare


class _RecordingGitHub:
    def __init__(self) -> None:
        self.created_prs: list[dict[str, str]] = []
        self.existing_pr: str | None = None

    def list_issues(self, *, label: str, limit: int) -> list[GitHubIssue]:  # noqa: ARG002
        return []

    def get_issue(self, issue_number: int) -> GitHubIssue:
        return GitHubIssue(number=issue_number, title="Issue", body="")

    def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None:  # noqa: ARG002
        return self.existing_pr

    def create_draft_pr(self, *, head_branch: str, base_branch: str, title: str, body: str) -> str:
        url = f"https://github.com/org/fork/pull/{100 + len(self.created_prs)}"
        self.created_prs.append({"head": head_branch, "base": base_branch, "title": title, "body": body, "url": url})
        self.existing_pr = url
        return url


class Phase1227PublicationIntegrityTests(unittest.TestCase):
    def _prepare_verified_fixture(
        self,
        root: Path,
        *,
        run_id: str = "",
    ) -> tuple[NoxxConfig, Path, Path, Path, ReproducerGuard, Path, str, VerificationManifest]:
        repo, bare = _init_repo_with_bare_remote(root)
        rt = root / "rt"
        cfg = NoxxConfig(
            github=GitHubConfig(fork_repo="org/fork", issue_repo="org/fork", base_branch="main"),
            paths=PathsConfig(target_repo_dir=repo, runtime_dir=rt),
            omega=OmegaConfig(enabled=False),
            tirion=TirionConfig(max_repair_attempts=1),
            sandbox=SandboxConfig(require_os_sandbox=False),
            verification=VerificationConfig(
                existing_test_command=[sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
                reproducer_command=[sys.executable, "-c", "import runpy, sys; runpy.run_path(sys.argv[1])"],
            ),
            sonarqube=SonarQubeConfig(enabled=True, host_url="https://sonarqube.us", project_key="proj"),
        )
        wt, _branch, base_sha = prepare_issue_worktree(
            repo,
            cfg.worktrees_dir,
            issue_number=1,
            base_branch="main",
            run_id=run_id,
        )
        (wt / "src" / "math_ops.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        guard = ReproducerGuard(cfg.reproducers_dir)
        repro_path, repro_sha = guard.write_and_lock(
            1, "from src.math_ops import add\nassert add(2, 3) == 5\n", worktree_dir=wt
        )
        manifest = build_verification_manifest(
            issue_number=1,
            repo="org/fork",
            baseline_commit=base_sha,
            verified_worktree_head=base_sha,
            reproducer_sha256=repro_sha,
            diff_fingerprint=compute_worktree_diff_fingerprint(wt),
            changed_files=list_changed_files(wt),
            relevant_test_fingerprint="1" * 64,
            full_suite_test_fingerprint="1" * 64,
            sonar_project_key="proj",
            sonar_server_url="https://sonarqube.us",
            sonar_ce_task_id="ce-1227",
            sonar_analysis_id="aid-1227",
            sonar_status="OK",
            sonar_revision=base_sha,
        )
        return cfg, repo, bare, wt, guard, repro_path, base_sha, manifest

    def test_toctou_scenarios_1_through_12_all_fail_closed(self) -> None:
        # 1. Mutate source file after verification
        with tempfile.TemporaryDirectory() as tmp:
            cfg, repo, bare, wt, guard, repro_path, base_sha, manifest = self._prepare_verified_fixture(Path(tmp))
            (wt / "src" / "math_ops.py").write_text("def add(a, b):\n    return 999\n", encoding="utf-8")
            ok, err = revalidate_worktree_against_manifest(manifest, worktree_dir=wt, guard=guard, reproducer_path=repro_path)
            self.assertFalse(ok)
            self.assertIn("fingerprint mismatch", err)

        # 2. Add unexpected untracked file after verification
        with tempfile.TemporaryDirectory() as tmp:
            cfg, repo, bare, wt, guard, repro_path, base_sha, manifest = self._prepare_verified_fixture(Path(tmp))
            (wt / "extra.py").write_text("x = 1\n", encoding="utf-8")
            ok, err = revalidate_worktree_against_manifest(manifest, worktree_dir=wt, guard=guard, reproducer_path=repro_path)
            self.assertFalse(ok)
            self.assertIn("Changed files mismatch", err)

        # 3. Modify reproducer after verification
        with tempfile.TemporaryDirectory() as tmp:
            cfg, repo, bare, wt, guard, repro_path, base_sha, manifest = self._prepare_verified_fixture(Path(tmp))
            repro_path.chmod(0o600)
            repro_path.write_text("assert True\n", encoding="utf-8")
            ok, err = revalidate_worktree_against_manifest(manifest, worktree_dir=wt, guard=guard, reproducer_path=repro_path)
            self.assertFalse(ok)
            self.assertIn("Reproducer integrity failed", err)

        # 4. Change baseline HEAD after verification
        with tempfile.TemporaryDirectory() as tmp:
            cfg, repo, bare, wt, guard, repro_path, base_sha, manifest = self._prepare_verified_fixture(Path(tmp))
            from noxx.git_ops import _resolve_workspace_git, _run_git

            gd, wtr = _resolve_workspace_git(wt)
            _run_git(["commit", "--allow-empty", "-m", "shift head"], cwd=wt, git_dir=gd, work_tree=wtr)
            ok, err = revalidate_worktree_against_manifest(manifest, worktree_dir=wt, guard=guard, reproducer_path=repro_path)
            self.assertFalse(ok)
            self.assertIn("HEAD changed", err)

        # 5. Tampered manifest hash rejected
        with tempfile.TemporaryDirectory() as tmp:
            cfg, repo, bare, wt, guard, repro_path, base_sha, manifest = self._prepare_verified_fixture(Path(tmp))
            tampered = VerificationManifest(**{**manifest.__dict__, "sonar_analysis_id": "aid-spoof"})
            ok, err = revalidate_worktree_against_manifest(tampered, worktree_dir=wt, guard=guard, reproducer_path=repro_path)
            self.assertFalse(ok)
            self.assertIn("manifest hash mismatch", err)

        # 6, 7, 11. Change file after commit / change local HEAD / different parent before push
        with tempfile.TemporaryDirectory() as tmp:
            cfg, repo, bare, wt, guard, repro_path, base_sha, manifest = self._prepare_verified_fixture(Path(tmp))
            commit_sha = commit_and_push_branch(
                wt,
                branch_name="noxx/issue-1",
                commit_message="fix add",
                target_repo_dir=repo,
                expected_baseline_commit=manifest.baseline_commit,
                expected_diff_fingerprint=manifest.diff_fingerprint,
                expected_changed_files=list(manifest.changed_files),
                confirm_remote_branch=True,
            )
            ok_c, err_c = validate_commit_against_manifest(manifest, worktree_dir=wt, commit_sha=commit_sha, guard=guard, reproducer_path=repro_path)
            self.assertTrue(ok_c, msg=err_c)

            # Mutate file after commit -> rejected
            (wt / "src" / "math_ops.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
            ok_dirty, err_dirty = validate_commit_against_manifest(manifest, worktree_dir=wt, commit_sha=commit_sha, guard=guard, reproducer_path=repro_path)
            self.assertFalse(ok_dirty)
            self.assertIn("uncommitted changes", err_dirty)

            # Restore and add a second commit (wrong parent & wrong HEAD)
            (wt / "src" / "math_ops.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            from noxx.git_ops import _resolve_workspace_git, _run_git

            gd, wtr = _resolve_workspace_git(wt)
            _run_git(["commit", "--allow-empty", "-m", "second"], cwd=wt, git_dir=gd, work_tree=wtr)
            new_head = head_commit(wt)
            ok_parent, err_parent = validate_commit_against_manifest(manifest, worktree_dir=wt, commit_sha=new_head, guard=guard, reproducer_path=repro_path)
            self.assertFalse(ok_parent)
            self.assertIn("parent mismatch", err_parent)

        # 8. Remote branch already exists at a different SHA -> refuses silent overwrite
        with tempfile.TemporaryDirectory() as tmp:
            cfg, repo, bare, wt, guard, repro_path, base_sha, manifest = self._prepare_verified_fixture(Path(tmp))
            subprocess.run(["git", "push", str(bare), f"{base_sha}:refs/heads/noxx/issue-1"], cwd=repo, check=True, capture_output=True)
            with self.assertRaises(RuntimeError) as r_err:
                commit_and_push_branch(
                    wt,
                    branch_name="noxx/issue-1",
                    commit_message="fix add",
                    target_repo_dir=repo,
                    expected_baseline_commit=manifest.baseline_commit,
                    expected_diff_fingerprint=manifest.diff_fingerprint,
                    expected_changed_files=list(manifest.changed_files),
                    confirm_remote_branch=True,
                    allow_overwrite_remote=False,
                )
            self.assertIn("refusing to overwrite", str(r_err.exception))

        # 9 & 10. Crash after verification & resume with mutated worktree -> invalidates verification, no PR created
        with tempfile.TemporaryDirectory() as tmp:
            cfg, repo, bare, wt, guard, repro_path, base_sha, manifest = self._prepare_verified_fixture(Path(tmp), run_id="r-resume-mut")
            store = CheckpointStore(cfg.state_db_path)
            issue = GitHubIssue(number=1, title="Fix add", body="")
            gh = _RecordingGitHub()
            pipe = IssuePipeline(
                config=cfg,
                store=store,
                logger=RunLogger(cfg.logs_dir, "r-resume-mut"),
                github=gh,
                tirion=object(),  # type: ignore[arg-type]
                sonar=object(),  # type: ignore[arg-type]
            )
            cp = IssueCheckpoint(
                run_id="r-resume-mut",
                issue_number=1,
                issue_title="Fix add",
                issue_url="",
                stage=Stage.VERIFY,
                branch_name="noxx/issue-1",
                worktree_path=str(wt),
                baseline_commit=base_sha,
                triage={"actionable": True, "summary": "Fix add"},
                reproducer={"path": str(repro_path), "sha256": manifest.reproducer_sha256, "baseline_commit": base_sha, "baseline_failed": True},
                verification={
                    "baseline_reproducer_failed": True,
                    "reproducer_hash_unchanged": True,
                    "post_patch_reproducer_passed": True,
                    "existing_tests_passed": True,
                    "sonarqube_gate_passed": True,
                    "verified": True,
                    "diff_fingerprint": manifest.diff_fingerprint,
                    "sonar_status": "OK",
                    "sonar_analysis_id": "aid-1227",
                    "sonar_ce_task_id": "ce-1227",
                },
                verification_manifest=manifest.to_dict(),
            )
            store.save_checkpoint(cp)
            # Mutate same file (same file count, different diff!)
            (wt / "src" / "math_ops.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
            with self.assertRaises(PublicationIntegrityError):
                pipe.process_issue("r-resume-mut", issue)
            reloaded = store.load_checkpoint("r-resume-mut", 1)
            assert reloaded is not None
            self.assertEqual(reloaded.stage, Stage.FAILED)
            self.assertEqual(reloaded.failure_kind, "verification_invalidated")
            self.assertIsNone(reloaded.verification)
            self.assertIsNone(reloaded.verification_manifest)
            self.assertEqual(len(gh.created_prs), 0)

    def test_sonar_removes_project_level_fallback_and_enforces_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            # Scanner exits 0 without writing report-task.txt
            no_meta_scanner = root / "no-meta.py"
            no_meta_scanner.write_text(
                f"#!{sys.executable}\nimport sys\n"
                "if '--version' in sys.argv:\n"
                "    print('INFO SonarScanner CLI 8.5.0.16571')\n"
                "    sys.exit(0)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            no_meta_scanner.chmod(0o755)
            cfg = SonarQubeConfig(
                enabled=True,
                host_url="https://sonarqube.us",
                region="us",
                project_key="proj",
                scanner_binary=str(no_meta_scanner),
            )
            os.environ["SONAR_TOKEN"] = "sqp_tok"
            try:
                with patch("urllib.request.urlopen", return_value=_FakeHttpResponse({"projectStatus": {"status": "OK"}})):
                    res_no_meta = SonarQubeClient(cfg, sandbox=sb).check_quality_gate(worktree_dir=root, branch_name="main")
            finally:
                os.environ.pop("SONAR_TOKEN", None)
            self.assertFalse(res_no_meta.passed)
            self.assertEqual(res_no_meta.status, "MISSING_REPORT_TASK")

            # Scanner writes report-task.txt without ceTaskId
            no_ce_scanner = root / "no-ce.py"
            no_ce_scanner.write_text(
                f"#!{sys.executable}\nimport pathlib, sys\n"
                "if '--version' in sys.argv:\n"
                "    print('INFO SonarScanner CLI 8.5.0.16571')\n"
                "    sys.exit(0)\n"
                "for a in sys.argv[1:]:\n"
                "    if a.startswith('-Dsonar.scanner.metadataFilePath='):\n"
                "        p = pathlib.Path(a.split('=', 1)[1])\n"
                "        p.parent.mkdir(parents=True, exist_ok=True)\n"
                "        p.write_text('projectKey=proj\\nserverUrl=https://sonarqube.us\\n', encoding='utf-8')\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            no_ce_scanner.chmod(0o755)
            cfg.scanner_binary = str(no_ce_scanner)
            os.environ["SONAR_TOKEN"] = "sqp_tok"
            try:
                res_no_ce = SonarQubeClient(cfg, sandbox=sb).check_quality_gate(worktree_dir=root, branch_name="main")
            finally:
                os.environ.pop("SONAR_TOKEN", None)
            self.assertFalse(res_no_ce.passed)
            self.assertEqual(res_no_ce.status, "MISSING_CE_TASK_ID")

            # Abbreviated revision in CE task fails closed
            client = SonarQubeClient(cfg, sandbox=sb)
            with patch(
                "urllib.request.urlopen",
                return_value=_FakeHttpResponse(
                    {"task": {"id": "ce-1", "status": "SUCCESS", "analysisId": "aid-1", "componentKey": "proj", "revision": "deadbeef"}}
                ),
            ):
                res_abbr = client.fetch_quality_gate_by_analysis_id(
                    analysis_id="aid-1",
                    ce_task_id="ce-1",
                    expected_project_key="proj",
                    expected_server_url="https://sonarqube.us",
                    token="sqp_tok",
                )
            self.assertFalse(res_abbr.passed)
            self.assertEqual(res_abbr.status, "REVISION_INVALID")

            # VerifyRole rejects empty revision, abbreviated revision, and project-level OK with empty analysisId/ceTaskId
            repo, _ = _init_repo_with_bare_remote(root)
            guard = ReproducerGuard(root / "repro")
            repro_file, repro_sha = guard.write_and_lock(1, "assert True\n", worktree_dir=repo)
            repro = ReproducerArtifact(path=str(repro_file), sha256=repro_sha, baseline_commit=head_commit(repo), baseline_failed=True)
            vcfg = VerificationConfig(
                existing_test_command=[sys.executable, "-c", "print('ok')"],
                reproducer_command=[sys.executable, "-c", "import runpy, sys; runpy.run_path(sys.argv[1])"],
            )
            ncfg = NoxxConfig(
                paths=PathsConfig(target_repo_dir=repo, runtime_dir=root / "rt"),
                sandbox=SandboxConfig(require_os_sandbox=False),
                verification=vcfg,
                sonarqube=cfg,
            )
            for bad_res in (
                SonarResult(executed=True, passed=True, status="OK", sonar_status="OK"),
                SonarResult(executed=True, passed=True, status="OK", sonar_status="OK", analysis_id="aid-1", ce_task_id="ce-1", project_key="proj", server_url="https://sonarqube.us", revision=""),
                SonarResult(executed=True, passed=True, status="OK", sonar_status="OK", analysis_id="aid-1", ce_task_id="ce-1", project_key="proj", server_url="https://sonarqube.us", revision="1234567"),
                SonarResult(executed=True, passed=True, status="OK", sonar_status="OK", analysis_id="aid-1", ce_task_id="ce-1", project_key="proj", server_url="https://sonarqube.us", revision="f" * 40),
            ):
                class _Stub:
                    def check_quality_gate(self, *, worktree_dir: Path, branch_name: str, _r=bad_res):  # noqa: ARG002
                        return _r

                vres = VerifyRole(config=ncfg, guard=guard, sandbox=sb, sonar=_Stub()).run(
                    repro, worktree_dir=repo, branch_name="noxx/issue-1"
                )
                self.assertFalse(vres.verified)
                self.assertFalse(vres.sonarqube_gate_passed)

    def test_test_inventory_unscoped_deletion_runner_version_and_pytest_spaces_unicode(self) -> None:
        # Parametrized pytest IDs with spaces, punctuation, Unicode, and nested brackets
        pytest_out = (
            "collected 3 items\n"
            "tests/test_i18n.py::test_label[case with spaces] PASSED [ 33%]\n"
            "tests/test_i18n.py::test_label[café: (a, [b])] PASSED [ 66%]\n"
            "tests/test_i18n.py::test_label[日本語 test] SKIPPED (not supported) [100%]\n"
            "=== 2 passed, 1 skipped in 0.12s ===\n"
        )
        ev = parse_suite_execution_evidence(pytest_out, returncode=0, command=["pytest", "-v"])
        self.assertTrue(ev.inventory_reliable)
        self.assertEqual(ev.tests_executed, 3)
        self.assertEqual(ev.tests_skipped, 1)
        self.assertEqual(
            ev.executed_test_ids,
            [
                "tests/test_i18n.py::test_label[case with spaces]",
                "tests/test_i18n.py::test_label[café: (a, [b])]",
                "tests/test_i18n.py::test_label[日本語 test]",
            ],
        )

        # Duplicate / ambiguous test IDs invalidate inventory
        dup_out = (
            "collected 2 items\n"
            "tests/test_a.py::test_same PASSED\n"
            "tests/test_a.py::test_same PASSED\n"
            "=== 2 passed in 0.05s ===\n"
        )
        ev_dup = parse_suite_execution_evidence(dup_out, returncode=0, command=["pytest", "-v"])
        self.assertTrue(ev_dup.duplicate_test_ids)
        self.assertFalse(ev_dup.inventory_reliable)

        # Unscoped baseline deletion & runner version mismatch fail closed
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = _init_repo_with_bare_remote(root)
            cfg = NoxxConfig(
                paths=PathsConfig(target_repo_dir=repo, runtime_dir=root / "rt"),
                sandbox=SandboxConfig(require_os_sandbox=False),
                verification=VerificationConfig(
                    existing_test_command=[sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
                    reproducer_command=[
                        sys.executable,
                        "-c",
                        (
                            "import importlib.util, pathlib, sys; "
                            "p = pathlib.Path(sys.argv[1]); "
                            "spec = importlib.util.spec_from_file_location('noxx_repro', p); "
                            "mod = importlib.util.module_from_spec(spec); "
                            "spec.loader.exec_module(mod); "
                            "[fn() for k, fn in vars(mod).items() if k.startswith('test_') and callable(fn)]"
                        ),
                    ],
                ),
            )
            guard = ReproducerGuard(cfg.reproducers_dir)
            sb = SandboxRunner(cfg.sandbox_home_dir, require_os_sandbox=False)
            issue = GitHubIssue(
                number=1,
                title="add bug",
                body="```python\nfrom src.math_ops import add\nassert add(2, 3) == 5\n```",
            )
            repro = ReproduceRole(guard=guard, sandbox=sb, verification_config=cfg.verification).run(
                issue,
                TriageResult(actionable=True, summary="add bug", suspected_files=["src/math_ops.py"]),
                worktree_dir=repo,
                baseline_commit=head_commit(repo),
            )
            assert repro is not None and repro.baseline_full_suite_executed
            self.assertEqual(repro.baseline_tests_executed, 2)

            # Fix math_ops.py AND delete test_add_zero -> unscoped gate MUST catch deletion!
            (repo / "src" / "math_ops.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            (repo / "tests" / "test_math_ops.py").write_text(
                "import unittest\nfrom src.math_ops import add\n"
                "class MathTests(unittest.TestCase):\n"
                "    def test_add_positive(self):\n        self.assertEqual(add(2, 3), 5)\n",
                encoding="utf-8",
            )
            ev_del = evaluate_test_gates(cfg, sb, issue_number=1, worktree_dir=repo, reproducer=repro)
            self.assertFalse(ev_del["existing_tests_passed"])
            self.assertTrue(len(ev_del["removed_tests"]) > 0)

            # Restore test_add_zero, change runner version -> MUST fail closed
            (repo / "tests" / "test_math_ops.py").write_text(
                "import unittest\nfrom src.math_ops import add\n"
                "class MathTests(unittest.TestCase):\n"
                "    def test_add_positive(self):\n        self.assertEqual(add(2, 3), 5)\n"
                "    def test_add_zero(self):\n        self.assertEqual(add(5, 0), 5)\n",
                encoding="utf-8",
            )
            repro.baseline_runner_identity = "python-3.11.0"
            ev_ver = evaluate_test_gates(cfg, sb, issue_number=1, worktree_dir=repo, reproducer=repro)
            self.assertFalse(ev_ver["existing_tests_passed"])
            self.assertIn("runner/version changed", " ".join(ev_ver["failure_reasons"]))

    def test_publication_lock_prevents_concurrent_same_issue_allows_different_and_recovers_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = CheckpointStore(Path(tmp) / "state.db")

            # Active lock prevents second worker on same issue; different issue allowed
            self.assertTrue(store.acquire_publication_lock(1, run_id="r1", worker_id="w1", ttl_seconds=60.0))
            self.assertFalse(store.acquire_publication_lock(1, run_id="r2", worker_id="w2", ttl_seconds=60.0))
            self.assertTrue(store.acquire_publication_lock(2, run_id="r2", worker_id="w2", ttl_seconds=60.0))

            # Active unexpired lock cannot be stolen even by context manager
            with self.assertRaises(PublicationLockError):
                with store.publication_lock(1, run_id="r3", worker_id="w3", ttl_seconds=60.0):
                    pass

            # Releasing by wrong owner does nothing
            store.release_publication_lock(1, run_id="r2", worker_id="w2")
            self.assertIsNotNone(store.get_publication_lock(1))

            # Release by owner frees lock cleanly (including on exception)
            store.release_publication_lock(1, run_id="r1", worker_id="w1")
            self.assertIsNone(store.get_publication_lock(1))

            try:
                with store.publication_lock(1, run_id="r4", worker_id="w4", ttl_seconds=60.0):
                    raise RuntimeError("boom")
            except RuntimeError:
                pass
            self.assertIsNone(store.get_publication_lock(1))

            # Conservative stale lock recovery: expired AND dead PID can be reclaimed
            past = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat(timespec="seconds")
            with store._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO publication_locks (issue_number, run_id, worker_id, pid, acquired_at, heartbeat_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (9, "r-dead", "w-dead", 999999, past, past, past),
                )
            self.assertTrue(store.acquire_publication_lock(9, run_id="r-new", worker_id="w-new", ttl_seconds=60.0))


if __name__ == "__main__":
    unittest.main()
