"""Phase 12.2.8 publication-integrity remediation tests.

Every scenario runs against real local Git repositories (worktree + local bare remote) and a real
SQLite checkpoint store. Only the network edge (ls-remote / non-force push) is substituted, by
`InMemoryPushTransport`, which cannot fabricate commits. No GitHub, Sonar, Omega or Tirion
process is contacted.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from dataclasses import asdict, dataclass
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
    GitPushTransport,
    capture_worktree_snapshot,
    commit_and_push_branch,
    commit_verified_changes,
    compute_committed_diff_fingerprint,
    compute_worktree_diff_fingerprint,
    describe_snapshot_difference,
    head_commit,
    prepare_issue_worktree,
    push_and_confirm,
    worktree_entry_record,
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
from noxx.omega_runtime import OmegaExecutionError, OmegaTerminalIssueError
from noxx.pipeline import IssuePipeline
from noxx.publication import (
    VerificationManifest,
    load_validated_manifest,
    validate_manifest_integrity,
)
from noxx.publication_errors import (
    PublicationIntegrityError,
    PublicationLockError,
    PublicationTransientError,
    RemoteStateConflictError,
)
from noxx.publisher import (
    PublicationRequest,
    build_manifest_from_verification,
    publish_verified_change,
)
from noxx.reproducer_guard import ReproducerGuard
from noxx.roles.reproduce import capture_baseline_suite_evidence
from noxx.roles.verify import (
    VerifyRole,
    _detect_runner_identity,
    evaluate_test_gates,
    inventory_test_command,
    parse_suite_execution_evidence,
)
from noxx.sandbox import SandboxRunner
from noxx.state import CheckpointStore, _process_start_identity

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _publication_fakes import InMemoryPushTransport  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXED_SRC = "MUTATE = ''\n\ndef add(a: int, b: int) -> int:\n    return a + b\n"
BRANCH = "noxx/issue-1"

# The suite contains a test that mutates the worktree only when the *patch* asks it to
# (`MUTATE` in src/math_ops.py), so a malicious patch can tamper during verification.
_TEST_SRC = textwrap.dedent(
    """\
    import unittest
    from pathlib import Path

    from src import math_ops


    class MathTests(unittest.TestCase):
        def test_add_positive(self) -> None:
            self.assertEqual(math_ops.add(2, 3), 5)

        def test_add_zero(self) -> None:
            self.assertEqual(math_ops.add(5, 0), 5)

        def test_side_effects(self) -> None:
            mode = getattr(math_ops, "MUTATE", "")
            root = Path(__file__).resolve().parent.parent
            if mode == "untracked":
                (root / "tests" / "generated_by_test.txt").write_text("x", encoding="utf-8")
            elif mode == "ignored":
                (root / "tests" / "run.log").write_text("x", encoding="utf-8")
            elif mode == "source":
                src = root / "src" / "math_ops.py"
                src.write_text(src.read_text(encoding="utf-8") + "# tampered\\n", encoding="utf-8")
            elif mode == "chmod":
                src = root / "src" / "math_ops.py"
                src.chmod(0o755)
    """
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _init_repo_with_bare_remote(root: Path) -> tuple[Path, Path]:
    repo = root / "target_repo"
    bare = root / "remote.git"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "math_ops.py").write_text(
        "MUTATE = ''\n\ndef add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8"
    )
    (repo / "tests" / "test_math_ops.py").write_text(_TEST_SRC, encoding="utf-8")
    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "baseline")
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    _git(repo, "remote", "add", "origin", str(bare))
    return repo, bare


class _OkSonar:
    """Sonar double that reports an OK gate for the *baseline* revision Sonar actually scans."""

    def __init__(self, revision: str) -> None:
        self.revision = revision
        self.calls = 0

    def check_quality_gate(self, *, worktree_dir: Path, branch_name: str) -> SonarResult:  # noqa: ARG002
        self.calls += 1
        return SonarResult(
            executed=True,
            passed=True,
            status="OK",
            sonar_status="OK",
            details="Quality Gate OK",
            analysis_id="aid-1228",
            ce_task_id="ce-1228",
            project_key="proj",
            server_url="https://sonarqube.us",
            revision=self.revision,
        )


class _RecordingGitHub:
    def __init__(self) -> None:
        self.created_prs: list[dict[str, str]] = []
        self.pr_lookups = 0

    def list_issues(self, *, label: str, limit: int) -> list[GitHubIssue]:  # noqa: ARG002
        return []

    def get_issue(self, issue_number: int) -> GitHubIssue:
        return GitHubIssue(number=issue_number, title="Fix add", body="")

    def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None:  # noqa: ARG002
        self.pr_lookups += 1
        return None

    def find_prs_for_issue(self, *, issue_number: int, base_branch: str) -> list[Any]:  # noqa: ARG002
        self.pr_lookups += 1
        return []

    def create_draft_pr(self, *, head_branch: str, base_branch: str, title: str, body: str) -> str:
        url = f"https://github.com/org/fork/pull/{100 + len(self.created_prs)}"
        self.created_prs.append({"head": head_branch, "base": base_branch, "title": title, "body": body, "url": url})
        return url


@dataclass
class _Fixture:
    root: Path
    cfg: NoxxConfig
    repo: Path
    bare: Path
    wt: Path
    base_sha: str
    guard: ReproducerGuard
    repro: ReproducerArtifact
    verify_res: VerificationResult
    store: CheckpointStore
    run_id: str
    issue: GitHubIssue
    cp: IssueCheckpoint | None = None
    manifest: VerificationManifest | None = None


def _config(root: Path, repo: Path) -> NoxxConfig:
    return NoxxConfig(
        github=GitHubConfig(fork_repo="org/fork", issue_repo="org/fork", base_branch="main"),
        paths=PathsConfig(target_repo_dir=repo, runtime_dir=root / "rt"),
        omega=OmegaConfig(enabled=False),
        tirion=TirionConfig(max_repair_attempts=1),
        sandbox=SandboxConfig(require_os_sandbox=False),
        verification=VerificationConfig(
            # Deliberately quiet: Noxx must normalize it to a verbose inventory itself.
            existing_test_command=[sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"],
            reproducer_command=[sys.executable, "-c", "import runpy, sys; runpy.run_path(sys.argv[1])"],
        ),
        sonarqube=SonarQubeConfig(enabled=True, host_url="https://sonarqube.us", project_key="proj"),
    )


def _build_fixture(root: Path, *, patch_src: str = FIXED_SRC, run_id: str = "r-1228", extra: Any = None) -> _Fixture:
    """Run the *production* reproduce-baseline capture and VerifyRole against a real worktree."""
    repo, bare = _init_repo_with_bare_remote(root)
    cfg = _config(root, repo)
    wt, branch, base_sha = prepare_issue_worktree(
        repo, cfg.worktrees_dir, issue_number=1, base_branch="main", run_id=run_id
    )
    guard = ReproducerGuard(cfg.reproducers_dir)
    repro_path, repro_sha = guard.write_and_lock(
        1, "from src.math_ops import add\nassert add(2, 3) == 5\n", worktree_dir=wt
    )
    baseline_fields = capture_baseline_suite_evidence(
        cfg.verification,
        SandboxRunner(root / "sb-base", require_os_sandbox=False),
        issue_number=1,
        worktree_dir=wt,
    )
    repro = ReproducerArtifact(
        path=str(repro_path),
        sha256=repro_sha,
        baseline_commit=base_sha,
        baseline_failed=True,
        baseline_output="AssertionError",
        **baseline_fields,
    )
    (wt / "src" / "math_ops.py").write_text(patch_src, encoding="utf-8")
    if extra is not None:
        extra(wt)
    verify_res = VerifyRole(
        config=cfg,
        guard=guard,
        sandbox=SandboxRunner(root / "sb", require_os_sandbox=False),
        sonar=_OkSonar(base_sha),
    ).run(repro, worktree_dir=wt, branch_name=branch)
    store = CheckpointStore(cfg.state_db_path)
    store.start_run(run_id)
    return _Fixture(
        root=root,
        cfg=cfg,
        repo=repo,
        bare=bare,
        wt=wt,
        base_sha=base_sha,
        guard=guard,
        repro=repro,
        verify_res=verify_res,
        store=store,
        run_id=run_id,
        issue=GitHubIssue(number=1, title="Fix add", body=""),
    )


def _bind_manifest(fx: _Fixture) -> _Fixture:
    """Exactly what pipeline/stage_cli do after a verified result: build, bind and persist the manifest."""
    assert fx.verify_res.verified, fx.verify_res.failure_reasons
    manifest = build_manifest_from_verification(
        issue_number=1,
        repo=fx.cfg.github.fork_repo,
        baseline_commit=fx.base_sha,
        reproducer_sha256=fx.repro.sha256,
        verify_res=fx.verify_res,
        sonarqube_config=fx.cfg.sonarqube,
    )
    fx.verify_res.verification_manifest_hash = manifest.manifest_sha256
    cp = IssueCheckpoint(
        run_id=fx.run_id,
        issue_number=1,
        issue_title=fx.issue.title,
        issue_url="",
        stage=Stage.VERIFY,
        branch_name=BRANCH,
        baseline_commit=fx.base_sha,
        worktree_path=str(fx.wt),
        triage=asdict(TriageResult(actionable=True, summary="bug", reason="ok")),
        reproducer=asdict(fx.repro),
        verification=asdict(fx.verify_res),
        verification_manifest=manifest.to_dict(),
    )
    fx.store.save_checkpoint(cp)
    fx.cp, fx.manifest = cp, manifest
    return fx


def _request(fx: _Fixture, gh: Any, transport: Any, *, worker: str = "w-1", wait: float = 0.5) -> PublicationRequest:
    cp = fx.store.load_checkpoint(fx.run_id, 1)
    assert cp is not None
    fx.cp = cp
    return PublicationRequest(
        store=fx.store,
        run_id=fx.run_id,
        issue=fx.issue,
        cp=cp,
        worktree_dir=fx.wt,
        guard=fx.guard,
        github=gh,
        config=fx.cfg,
        logger=RunLogger(fx.cfg.logs_dir, fx.run_id),
        worker_id=worker,
        transport=transport,
        lock_wait_seconds=wait,
    )


def _hold_foreign_lock(store: CheckpointStore, *, issue_number: int = 1, expired: bool = False, pid_start: str | None = None) -> None:
    """Insert a lock row owned by a *live* process (this test process) under a foreign worker id."""
    now = datetime.now(timezone.utc)
    exp = now - timedelta(seconds=30) if expired else now + timedelta(seconds=120)
    import socket

    with store._connect() as conn:  # noqa: SLF001 - adversarial state seeding
        conn.execute(
            """
            INSERT OR REPLACE INTO publication_locks (
                issue_number, run_id, worker_id, pid, acquired_at, heartbeat_at, expires_at,
                hostname, pid_start, lease_token
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                issue_number,
                "r-foreign",
                "w-foreign",
                os.getpid(),
                now.isoformat(),
                (now - timedelta(seconds=30)).isoformat() if expired else now.isoformat(),
                exp.isoformat(),
                socket.gethostname(),
                _process_start_identity(os.getpid()) if pid_start is None else pid_start,
                "foreign-token",
            ),
        )


class VerificationSnapshotTests(unittest.TestCase):
    def test_genuine_fix_verifies_with_quiet_command_normalized_to_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_fixture(Path(tmp))
            self.assertTrue(fx.verify_res.verified, msg=fx.verify_res.failure_reasons)
            self.assertEqual(fx.verify_res.changed_files, ["src/math_ops.py"])
            self.assertRegex(fx.verify_res.full_suite_test_fingerprint, r"^[0-9a-f]{64}$")
            self.assertEqual(fx.verify_res.post_patch_commit, fx.base_sha)
            self.assertIn("-v", fx.repro.baseline_full_suite_command)
            self.assertNotIn("-q", fx.repro.baseline_full_suite_command)
            self.assertTrue(fx.repro.baseline_inventory_reliable)
            self.assertEqual(len(fx.repro.baseline_executed_tests), 3)

    def test_mutation_during_test_execution_is_rejected(self) -> None:
        # Phase 12.2.10: tests now run in an isolated gating export, so the mutation is detected
        # in that export (with a precise per-path reason) and never reaches the original worktree.
        cases = {
            # New files outside the documented test-output allowlist fail (untracked or ignored).
            "untracked": "unexpected new file: tests/generated_by_test.txt",
            "ignored": "unexpected new file: tests/run.log",
            "source": "source entry mutated: src/math_ops.py",
            "chmod": "source entry mutated: src/math_ops.py",
        }
        for mode, needle in cases.items():
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                patch_src = FIXED_SRC.replace("MUTATE = ''", f"MUTATE = {mode!r}")
                fx = _build_fixture(Path(tmp), patch_src=patch_src)
                self.assertFalse(fx.verify_res.verified)
                joined = " ".join(fx.verify_res.failure_reasons)
                self.assertIn("Worktree mutated during verification", joined)
                self.assertIn(needle, joined)
                # The original (published) worktree was never touched by the tests.
                self.assertEqual((fx.wt / "src" / "math_ops.py").read_text(encoding="utf-8"), patch_src)
                self.assertFalse(os.stat(fx.wt / "src" / "math_ops.py").st_mode & 0o100)
                self.assertFalse((fx.wt / "tests" / "generated_by_test.txt").exists())
                self.assertFalse((fx.wt / "tests" / "run.log").exists())

    def test_preexisting_ignored_artifact_is_excluded_from_gates(self) -> None:
        """Phase 12.2.10 (N5) intentionally replaces "pre-existing artifacts fail verification".

        Pre-existing ignored artifacts are never published, and are now also never exported into
        the isolated gating/Sonar exports, so they cannot influence the evidence. They are recorded
        as excluded instead of making every real checkout with e.g. `*.log` files unverifiable.
        """

        def _plant(wt: Path) -> None:
            # Ignored by the baseline `.gitignore`. If it reached the test run it would break it.
            (wt / "src" / "planted.log").write_text("import os\n", encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_fixture(Path(tmp), extra=_plant)
            self.assertTrue(fx.verify_res.verified, fx.verify_res.failure_reasons)
            self.assertIn("src/planted.log", fx.verify_res.excluded_preexisting_artifacts)
            self.assertNotIn("src/planted.log", fx.verify_res.changed_files)

    def test_runner_cache_directories_are_not_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_fixture(Path(tmp))
            (fx.wt / "src" / "__pycache__").mkdir(exist_ok=True)
            (fx.wt / "src" / "__pycache__" / "x.pyc").write_bytes(b"\0")
            self.assertEqual(capture_worktree_snapshot(fx.wt).artifact_records, ())

    def test_symlink_is_fingerprinted_as_link_and_never_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_fixture(Path(tmp))
            secret = Path(tmp) / "outside_secret.txt"
            secret.write_text("TOP SECRET", encoding="utf-8")
            os.symlink(str(secret), fx.wt / "src" / "link")
            rec_before = worktree_entry_record(fx.wt.resolve(), "src/link")
            self.assertTrue(rec_before.startswith("ENTRY:src/link:120000:"), rec_before)
            secret.write_text("CHANGED SECRET", encoding="utf-8")
            self.assertEqual(rec_before, worktree_entry_record(fx.wt.resolve(), "src/link"))
            # Committed side agrees with worktree side for the link (mode 120000, target string).
            wt_fp = compute_worktree_diff_fingerprint(fx.wt)
            sha = commit_verified_changes(
                fx.wt,
                commit_message="fix: link",
                target_repo_dir=fx.repo,
                expected_baseline_commit=fx.base_sha,
                expected_diff_fingerprint=wt_fp,
                expected_changed_files=["src/link", "src/math_ops.py"],
            )
            self.assertEqual(compute_committed_diff_fingerprint(fx.wt, commit=sha, expected_parent=fx.base_sha), wt_fp)

    def test_symlinked_parent_directory_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_fixture(Path(tmp))
            outside = Path(tmp) / "outside"
            outside.mkdir()
            os.symlink(str(outside), fx.wt / "escape")
            with self.assertRaises(PublicationIntegrityError):
                worktree_entry_record(fx.wt.resolve(), "escape/file.py")
            with self.assertRaises(PublicationIntegrityError):
                worktree_entry_record(fx.wt.resolve(), "../x.py")

    def test_file_mode_change_alters_fingerprint_and_blocks_publication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            before = capture_worktree_snapshot(fx.wt)
            (fx.wt / "src" / "math_ops.py").chmod(0o755)
            after = capture_worktree_snapshot(fx.wt)
            self.assertNotEqual(before.diff_fingerprint, after.diff_fingerprint)
            self.assertIn("source changes mutated", describe_snapshot_difference(before, after))
            gh, transport = _RecordingGitHub(), InMemoryPushTransport()
            with self.assertRaises(PublicationIntegrityError):
                publish_verified_change(_request(fx, gh, transport))
            self.assertEqual(gh.created_prs, [])
            self.assertEqual(transport.pushes, [])
            self.assertEqual(head_commit(fx.wt), fx.base_sha)


class TestIntegrityTests(unittest.TestCase):
    def test_inventory_normalization(self) -> None:
        py = sys.executable
        self.assertEqual(
            inventory_test_command([py, "-m", "unittest", "discover", "-s", "tests", "-q"]),
            [py, "-m", "unittest", "discover", "-v", "-s", "tests"],
        )
        self.assertEqual(inventory_test_command([py, "-m", "unittest", "-q", "tests.test_x"]), [py, "-m", "unittest", "-v", "tests.test_x"])
        self.assertEqual(inventory_test_command(["pytest", "-q", "tests"]), ["pytest", "-v", "tests"])
        self.assertEqual(inventory_test_command([py, "-m", "pytest", "--quiet"]), [py, "-m", "pytest", "-v"])
        self.assertEqual(inventory_test_command(["make", "test"]), ["make", "test"])

    def test_pytest_ids_with_spaces_brackets_and_xdist(self) -> None:
        out = textwrap.dedent(
            """\
            platform darwin -- Python 3.12.0, pytest-8.3.2, pluggy-1.5.0
            collected 4 items

            tests/my dir/test_a.py::test_param[case one-x::y] PASSED          [ 25%]
            tests/test_b.py::TestK::test_m[a[1]] FAILED                        [ 50%]
            [gw0] [ 75%] SKIPPED tests/test_c.py::test_s[with space]
            [gw1] [100%] PASSED tests/test_c.py::test_t
            FAILED tests/test_b.py::TestK::test_m[a[1]] - AssertionError: boom
            ===== 1 failed, 2 passed, 1 skipped in 0.10s =====
            """
        )
        ev = parse_suite_execution_evidence(out, returncode=1, command=["pytest", "-v"])
        self.assertEqual(ev.runner, "pytest")
        self.assertTrue(ev.runner_version.startswith("pytest-8.3.2/"))
        self.assertIn("tests/my dir/test_a.py::test_param[case one-x::y]", ev.executed_test_ids)
        self.assertIn("tests/test_b.py::TestK::test_m[a[1]]", ev.failed_test_ids)
        self.assertIn("tests/test_c.py::test_s[with space]", ev.skipped_test_ids)
        self.assertIn("tests/test_c.py::test_t", ev.passed_test_ids)
        # The short-summary `FAILED x - msg` line must not create a second, phantom identity.
        self.assertEqual(len(ev.executed_test_ids), len(set(ev.executed_test_ids)))

    def test_runner_identity_distinguishes_interpreters_and_versions(self) -> None:
        a = _detect_runner_identity([sys.executable, "-m", "unittest"], "")
        self.assertEqual(a[0], "unittest")
        self.assertIn(os.path.realpath(sys.executable), a[1])
        b = _detect_runner_identity(["/bin/sh", "-m", "unittest"], "")
        self.assertNotEqual(a[1], b[1])
        p1 = _detect_runner_identity(["pytest"], "pytest-8.0.0")
        p2 = _detect_runner_identity(["pytest"], "pytest-8.1.0")
        self.assertNotEqual(p1[1], p2[1])

    def _gate(self, fx: _Fixture, repro: ReproducerArtifact) -> dict[str, Any]:
        return evaluate_test_gates(
            fx.cfg,
            SandboxRunner(fx.root / "sb-gate", require_os_sandbox=False),
            issue_number=None,
            worktree_dir=fx.wt,
            reproducer=repro,
        )

    def test_quiet_one_for_one_test_replacement_is_detected_in_unscoped_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_fixture(Path(tmp))
            tf = fx.wt / "tests" / "test_math_ops.py"
            tf.write_text(tf.read_text(encoding="utf-8").replace("def test_add_zero", "def test_add_renamed"), encoding="utf-8")
            res = self._gate(fx, fx.repro)
            # Quiet config, same test count (3 -> 3), suite still green: only the inventory catches it.
            self.assertEqual(res["post_patch_tests_executed"], res["baseline_tests_executed"])
            self.assertFalse(res["existing_tests_passed"])
            self.assertEqual(len(res["removed_tests"]), 1)
            self.assertIn("test_add_zero", res["removed_tests"][0])
            self.assertTrue(any("removed or omitted" in r for r in res["failure_reasons"]), res["failure_reasons"])

    def test_runner_drift_and_missing_baseline_inventory_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_fixture(Path(tmp))
            drifted = ReproducerArtifact(**{**fx.repro.__dict__, "baseline_runner_identity": "unittest/other-python@1:1"})
            res_d = self._gate(fx, drifted)
            self.assertFalse(res_d["existing_tests_passed"])
            self.assertTrue(any("runner/version changed" in r for r in res_d["failure_reasons"]), res_d["failure_reasons"])
            no_inv = ReproducerArtifact(
                **{**fx.repro.__dict__, "baseline_inventory_reliable": False, "baseline_executed_tests": []}
            )
            self.assertFalse(self._gate(fx, no_inv).get("existing_tests_passed", True))
            no_count = ReproducerArtifact(**{**fx.repro.__dict__, "baseline_tests_executed": None})
            self.assertFalse(self._gate(fx, no_count).get("existing_tests_passed", True))
            self.assertTrue(self._gate(fx, fx.repro).get("existing_tests_passed", False))

    def test_unknown_runner_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_fixture(Path(tmp))
            fx.cfg.verification = VerificationConfig(
                existing_test_command=[sys.executable, "-c", "print('all good')"],
                reproducer_command=fx.cfg.verification.reproducer_command,
            )
            self.assertFalse(self._gate(fx, fx.repro).get("existing_tests_passed", True))


class ManifestProvenanceTests(unittest.TestCase):
    def test_manifest_field_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            m = fx.manifest
            assert m is not None
            ok, err = validate_manifest_integrity(m)
            self.assertTrue(ok, err)
            bad_fields = {
                "full_suite_test_fingerprint": "not-a-hash",
                "changed_files": ["../etc/passwd"],
                "verified_at": "2026-01-01 00:00:00",
                "sonar_analysis_id": "aid with spaces",
                "repo": "no-slash",
                "issue_number": 0,
            }
            for field_name, value in bad_fields.items():
                with self.subTest(field=field_name):
                    data = {**m.to_dict(), field_name: value}
                    from noxx.publication import _manifest_body, canonical_sha256

                    forged = VerificationManifest.from_dict(data)
                    # Re-seal the forgery so only the field validation (not the hash) can catch it.
                    forged = VerificationManifest.from_dict(
                        {**data, "manifest_sha256": canonical_sha256(_manifest_body(forged))}
                    )
                    ok_f, err_f = validate_manifest_integrity(forged)
                    self.assertFalse(ok_f, msg=f"{field_name} accepted")

    def test_verification_manifest_hash_binding_and_tamper_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            assert fx.cp is not None and fx.manifest is not None
            common = {
                "reproducer": fx.cp.reproducer,
                "baseline_commit": fx.base_sha,
                "expected_issue_number": 1,
                "expected_repo": "org/fork",
                "expected_sonar_project": "proj",
                "expected_sonar_server": "https://sonarqube.us",
            }
            load_validated_manifest(fx.cp.verification_manifest, verification=fx.cp.verification, **common)
            cases = {
                "verification_hash": ({**fx.cp.verification, "verification_manifest_hash": "0" * 64}, fx.cp.verification_manifest),
                "verification_diff": ({**fx.cp.verification, "diff_fingerprint": "1" * 64}, fx.cp.verification_manifest),
                "verification_full_suite": ({**fx.cp.verification, "full_suite_test_fingerprint": "2" * 64}, fx.cp.verification_manifest),
                "manifest_unsealed_edit": (fx.cp.verification, {**fx.cp.verification_manifest, "sonar_analysis_id": "aid-spoof"}),
                "manifest_old_schema": (fx.cp.verification, {**fx.cp.verification_manifest, "schema_version": "1.0"}),
                "manifest_missing": (fx.cp.verification, None),
            }
            for name, (verification, raw) in cases.items():
                with self.subTest(case=name), self.assertRaises(PublicationIntegrityError):
                    load_validated_manifest(raw, verification=verification, **common)
            with self.assertRaises(PublicationIntegrityError):
                load_validated_manifest(
                    fx.cp.verification_manifest,
                    verification=fx.cp.verification,
                    **{**common, "expected_repo": "evil/fork"},
                )

    def test_pr_body_is_derived_from_validated_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            assert fx.manifest is not None
            # Mutable verification evidence that disagrees cosmetically is NOT what the PR shows:
            # the publisher refuses because verification must agree with the manifest.
            cp = fx.store.load_checkpoint(fx.run_id, 1)
            assert cp is not None
            gh = _RecordingGitHub()
            url = publish_verified_change(_request(fx, gh, InMemoryPushTransport()))
            body = gh.created_prs[0]["body"]
            self.assertEqual(url, gh.created_prs[0]["url"])
            self.assertIn(f"Verification_manifest: `{fx.manifest.manifest_sha256}`", body)
            self.assertIn(fx.manifest.diff_fingerprint, body)
            self.assertIn(fx.manifest.sonar_analysis_id, body)
            self.assertIn(fx.manifest.reproducer_sha256, body)
            journal = fx.store.get_journal(fx.run_id, 1, "create_draft_pr")
            assert journal is not None
            self.assertEqual(journal["manifest_sha256"], fx.manifest.manifest_sha256)


class CrashRecoveryTests(unittest.TestCase):
    def test_crash_after_commit_resumes_without_recommit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            transport = InMemoryPushTransport(fail_push_times=1)
            with self.assertRaises(PublicationTransientError):
                publish_verified_change(_request(fx, _RecordingGitHub(), transport))
            commit_j = fx.store.get_journal(fx.run_id, 1, "commit_created")
            fail_j = fx.store.get_journal(fx.run_id, 1, "publication_failed_needs_reconciliation")
            assert commit_j is not None and fail_j is not None
            self.assertEqual(fail_j["commit_sha"], commit_j["commit_sha"])
            self.assertEqual(fail_j["attempts"], 1)
            committed = head_commit(fx.wt)

            gh = _RecordingGitHub()
            publish_verified_change(_request(fx, gh, transport, worker="w-2"))
            self.assertEqual(head_commit(fx.wt), committed)  # no second commit
            self.assertEqual(transport.branches[BRANCH], committed)
            self.assertEqual(len(gh.created_prs), 1)
            self.assertIn(committed, gh.created_prs[0]["body"])

    def test_crash_between_commit_and_journal_is_reconciled_from_validated_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            # Simulate a crash after `git commit` but before the commit_created journal was written.
            with patch.object(CheckpointStore, "record_journal", side_effect=RuntimeError("crash")):
                with self.assertRaises(RuntimeError):
                    publish_verified_change(_request(fx, _RecordingGitHub(), InMemoryPushTransport()))
            self.assertIsNone(fx.store.get_journal(fx.run_id, 1, "commit_created"))
            committed = head_commit(fx.wt)
            self.assertNotEqual(committed, fx.base_sha)
            gh, transport = _RecordingGitHub(), InMemoryPushTransport()
            publish_verified_change(_request(fx, gh, transport))
            commit_j = fx.store.get_journal(fx.run_id, 1, "commit_created")
            assert commit_j is not None
            self.assertTrue(commit_j["recovered"])
            self.assertEqual(commit_j["commit_sha"], committed)
            self.assertEqual(transport.pushes, [(BRANCH, committed)])

    def test_crash_after_push_does_not_repush(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            transport = InMemoryPushTransport()

            class _CrashingGitHub(_RecordingGitHub):
                def create_draft_pr(self, **kwargs: str) -> str:  # noqa: ARG002
                    raise ConnectionError("crash before PR")

            with self.assertRaises(ConnectionError):
                publish_verified_change(_request(fx, _CrashingGitHub(), transport))
            self.assertIsNotNone(fx.store.get_journal(fx.run_id, 1, "push_confirmed"))
            self.assertEqual(len(transport.pushes), 1)
            gh = _RecordingGitHub()
            publish_verified_change(_request(fx, gh, transport))
            self.assertEqual(len(transport.pushes), 1)  # no blind repush
            self.assertEqual(len(gh.created_prs), 1)

    def test_remote_vanished_after_confirmed_push_is_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            transport = InMemoryPushTransport()

            class _CrashingGitHub(_RecordingGitHub):
                def create_draft_pr(self, **kwargs: str) -> str:  # noqa: ARG002
                    raise ConnectionError("crash before PR")

            with self.assertRaises(ConnectionError):
                publish_verified_change(_request(fx, _CrashingGitHub(), transport))
            transport.branches.clear()
            with self.assertRaises(RemoteStateConflictError):
                publish_verified_change(_request(fx, _RecordingGitHub(), transport))
            self.assertEqual(len(transport.pushes), 1)

    def test_tampered_commit_or_reset_worktree_on_resume_is_rejected(self) -> None:
        def _prime() -> tuple[_Fixture, InMemoryPushTransport, tempfile.TemporaryDirectory[str]]:
            td = tempfile.TemporaryDirectory()
            fx = _bind_manifest(_build_fixture(Path(td.name)))
            transport = InMemoryPushTransport(fail_push_times=1)
            with self.assertRaises(PublicationTransientError):
                publish_verified_change(_request(fx, _RecordingGitHub(), transport))
            return fx, transport, td

        mutations = {
            "amended_commit": lambda fx: (
                (fx.wt / "src" / "math_ops.py").write_text(FIXED_SRC + "# evil\n", encoding="utf-8"),
                _git(fx.wt, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "-a", "--amend", "--no-edit"),
            ),
            "extra_commit": lambda fx: _git(
                fx.wt, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "x"
            ),
            "reset_to_baseline": lambda fx: _git(fx.wt, "reset", "-q", "--hard", fx.base_sha),
            "dirty_after_commit": lambda fx: (fx.wt / "src" / "math_ops.py").write_text("x = 1\n", encoding="utf-8"),
            "reproducer_replaced": lambda fx: (
                Path(fx.repro.path).chmod(0o600),
                Path(fx.repro.path).write_text("assert True\n", encoding="utf-8"),
            ),
        }
        for name, mutate in mutations.items():
            with self.subTest(mutation=name):
                fx, transport, td = _prime()
                try:
                    mutate(fx)
                    gh = _RecordingGitHub()
                    with self.assertRaises(PublicationIntegrityError):
                        publish_verified_change(_request(fx, gh, transport))
                    self.assertEqual(gh.created_prs, [])
                    self.assertEqual(transport.pushes, [])
                finally:
                    td.cleanup()

    def test_journal_bound_to_other_manifest_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            fx.store.record_journal(
                fx.run_id,
                1,
                "commit_created",
                {"commit_sha": "a" * 40, "branch_name": BRANCH, "manifest_sha256": "f" * 64},
            )
            with self.assertRaises(PublicationIntegrityError):
                publish_verified_change(_request(fx, _RecordingGitHub(), InMemoryPushTransport()))


class PushTransportIntegrityTests(unittest.TestCase):
    def test_remote_conflicts_and_lies_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            cases = {
                "foreign_remote_sha": InMemoryPushTransport(initial={BRANCH: "e" * 40}),
                "lie_after_push": InMemoryPushTransport(lie_sha_after_push="d" * 40),
                "non_hex_remote": InMemoryPushTransport(initial={BRANCH: "fake-sha"}),
                "short_sha_remote": InMemoryPushTransport(initial={BRANCH: "abc1234"}),
            }
            for name, transport in cases.items():
                with self.subTest(case=name):
                    with self.assertRaises(PublicationIntegrityError):
                        publish_verified_change(_request(fx, _RecordingGitHub(), transport))
                    self.assertIsNone(fx.store.get_journal(fx.run_id, 1, "create_draft_pr"))

    def test_push_and_confirm_rejects_bad_inputs(self) -> None:
        t = InMemoryPushTransport()
        for bad in ("deadbeef", "g" * 40, "A" * 39):
            with self.subTest(sha=bad), self.assertRaises(PublicationIntegrityError):
                push_and_confirm(t, Path("."), branch_name=BRANCH, commit_sha=bad)
        for bad_branch in ("-f", "a..b", "refs/heads/x y", "+main"):
            with self.subTest(branch=bad_branch), self.assertRaises(PublicationIntegrityError):
                push_and_confirm(t, Path("."), branch_name=bad_branch, commit_sha="a" * 40)
        self.assertEqual(t.pushes, [])

    def test_real_git_transport_round_trip_against_bare_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            gh = _RecordingGitHub()
            publish_verified_change(_request(fx, gh, GitPushTransport(target_repo_dir=fx.repo)))
            remote_sha = _git(fx.bare, "rev-parse", f"refs/heads/{BRANCH}")
            self.assertEqual(remote_sha, head_commit(fx.wt))
            self.assertIn(remote_sha, gh.created_prs[0]["body"])

    def test_old_hooks_are_gone(self) -> None:
        from noxx import stage_cli

        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_fixture(Path(tmp))
            with self.assertRaises(TypeError):
                IssuePipeline(  # type: ignore[call-arg]
                    config=fx.cfg,
                    store=fx.store,
                    logger=RunLogger(fx.cfg.logs_dir, "x"),
                    github=_RecordingGitHub(),
                    tirion=object(),  # type: ignore[arg-type]
                    sonar=object(),  # type: ignore[arg-type]
                    push_branch_fn=lambda *a: "a" * 40,
                )
            with self.assertRaises(TypeError):
                stage_cli.execute_stage(stage="verify", payload={}, push_branch=lambda *a: "a" * 40)  # type: ignore[call-arg]
            with self.assertRaises((ValueError, PublicationIntegrityError)):
                commit_and_push_branch(
                    fx.wt, branch_name=BRANCH, commit_message="x", target_repo_dir=fx.repo, allow_overwrite_remote=True
                )


_LOCK_CHILD = textwrap.dedent(
    """\
    import sys, time
    sys.path.insert(0, {src!r})
    from pathlib import Path
    from noxx.state import CheckpointStore
    store = CheckpointStore(Path({db!r}))
    worker = sys.argv[1]
    mode = sys.argv[2]
    log = Path({log!r})
    if mode == "hold_forever":
        with store.publication_lock(1, run_id="r", worker_id=worker, ttl_seconds=0.6):
            print("held", flush=True)
            time.sleep(600)
    else:
        with store.publication_lock(1, run_id="r", worker_id=worker, ttl_seconds=0.6, wait_seconds=60):
            with log.open("a") as fh:
                fh.write(f"enter {{worker}}\\n")
            time.sleep(1.5)  # longer than the TTL: only the heartbeat keeps the lease alive
            with log.open("a") as fh:
                fh.write(f"exit {{worker}}\\n")
    """
)


class PublicationLockTests(unittest.TestCase):
    def _child_script(self, root: Path, db: Path) -> Path:
        script = root / "lock_child.py"
        script.write_text(
            _LOCK_CHILD.format(src=str(REPO_ROOT / "src"), db=str(db), log=str(root / "lock.log")),
            encoding="utf-8",
        )
        return script

    def test_real_multi_process_mutual_exclusion_with_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "state.db"
            CheckpointStore(db)
            script = self._child_script(root, db)
            procs = [
                subprocess.Popen([sys.executable, str(script), f"w{i}", "contend"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                for i in range(3)
            ]
            for p in procs:
                _out, err = p.communicate(timeout=90)
                self.assertEqual(p.returncode, 0, msg=err.decode())
            lines = (root / "lock.log").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 6)
            for i in range(0, 6, 2):
                kind_a, who_a = lines[i].split()
                kind_b, who_b = lines[i + 1].split()
                self.assertEqual((kind_a, kind_b), ("enter", "exit"), msg=lines)
                self.assertEqual(who_a, who_b, msg=lines)
            self.assertIsNone(CheckpointStore(db).get_publication_lock(1))

    def test_sigkilled_holder_is_recovered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "state.db"
            store = CheckpointStore(db)
            script = self._child_script(root, db)
            p = subprocess.Popen([sys.executable, str(script), "w-dead", "hold_forever"], stdout=subprocess.PIPE)
            try:
                assert p.stdout is not None
                self.assertEqual(p.stdout.readline().strip(), b"held")
                with self.assertRaises(PublicationLockError):
                    with store.publication_lock(1, run_id="r2", worker_id="w-live", wait_seconds=0.3):
                        pass
                os.kill(p.pid, signal.SIGKILL)
                p.wait(timeout=10)
            finally:
                if p.poll() is None:
                    p.kill()
            with store.publication_lock(1, run_id="r2", worker_id="w-live", wait_seconds=10) as lease:
                lease.ensure_held()

    def test_pid_reuse_is_detected_and_live_owner_is_respected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = CheckpointStore(Path(tmp) / "state.db")
            # Expired row whose PID is alive (this process) but whose start identity is different:
            # the PID was reused, so the lock is recoverable.
            _hold_foreign_lock(store, expired=True, pid_start="Mon Jan  1 00:00:00 2001")
            self.assertTrue(store.acquire_publication_lock(1, run_id="r", worker_id="w"))
            # Expired row whose PID is alive with the *matching* identity: the owner may be busy;
            # recovery is refused (conservative).
            _hold_foreign_lock(store, expired=True)
            self.assertFalse(store.acquire_publication_lock(1, run_id="r", worker_id="w"))

    def test_heartbeat_renews_and_stolen_lease_blocks_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = CheckpointStore(Path(tmp) / "state.db")
            with store.publication_lock(1, run_id="r", worker_id="w", ttl_seconds=0.6) as lease:
                first = store.get_publication_lock(1)
                time.sleep(1.2)
                second = store.get_publication_lock(1)
                assert first is not None and second is not None
                self.assertGreater(second["expires_at"], first["expires_at"])
                lease.ensure_held()
                with store._connect() as conn:  # noqa: SLF001 - simulate another worker stealing
                    conn.execute("UPDATE publication_locks SET lease_token = 'stolen' WHERE issue_number = 1")
                with self.assertRaises(PublicationLockError):
                    lease.ensure_held()
            # The token-checked release must not delete the thief's row.
            self.assertIsNotNone(store.get_publication_lock(1))

    def test_contended_publication_is_resumable_and_has_no_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            _hold_foreign_lock(fx.store)
            gh, transport = _RecordingGitHub(), InMemoryPushTransport()
            with self.assertRaises(PublicationLockError):
                publish_verified_change(_request(fx, gh, transport, wait=0.2))
            self.assertEqual(gh.pr_lookups, 0)
            self.assertEqual(head_commit(fx.wt), fx.base_sha)
            self.assertEqual(transport.pushes, [])


class StageCliAndQueueTests(unittest.TestCase):
    def _write_cfg(self, fx: _Fixture) -> Path:
        cfg_path = fx.root / "noxx.toml"
        cfg_path.write_text(
            f'[github]\nfork_repo = "org/fork"\nissue_repo = "org/fork"\nbase_branch = "main"\n'
            f'[paths]\ntarget_repo_dir = "{fx.repo}"\nruntime_dir = "{fx.root / "rt"}"\n'
            f"[sandbox]\nrequire_os_sandbox = false\n"
            f'[sonarqube]\nenabled = true\nhost_url = "https://sonarqube.us"\nproject_key = "proj"\n',
            encoding="utf-8",
        )
        return cfg_path

    def _stage(self, fx: _Fixture, stage: str, gh: Any, **kw: Any) -> Any:
        from noxx import stage_cli

        return stage_cli.execute_stage(
            stage=stage,
            payload={"issueNumber": 1, "configPath": str(self._write_cfg(fx)), "runId": fx.run_id},
            github=gh,
            tirion=object(),
            sonar=_OkSonar(fx.base_sha),
            **kw,
        )

    def test_stage_cli_publishes_through_shared_publisher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            gh, transport = _RecordingGitHub(), InMemoryPushTransport()
            out = self._stage(fx, "verify", gh, push_transport=transport)
            self.assertEqual(out["outcome"], Outcome.REPRODUCED_AND_FIXED.value)
            self.assertEqual(len(gh.created_prs), 1)
            self.assertEqual(transport.branches[BRANCH], head_commit(fx.wt))

    def test_stage_cli_integrity_failure_invalidates_verification_and_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            gh = _RecordingGitHub()
            with self.assertRaises(OmegaTerminalIssueError):
                self._stage(fx, "verify", gh, push_transport=InMemoryPushTransport(lie_sha_after_push="d" * 40))
            cp = fx.store.load_checkpoint(fx.run_id, 1)
            assert cp is not None
            self.assertEqual(cp.failure_kind, "verification_invalidated")
            self.assertEqual(cp.stage, Stage.FAILED)
            self.assertIsNone(cp.verification)
            self.assertIsNone(cp.verification_manifest)
            self.assertEqual(gh.created_prs, [])

    def test_stage_cli_lock_contention_is_resumable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _bind_manifest(_build_fixture(Path(tmp)))
            _hold_foreign_lock(fx.store)
            with self.assertRaises(PublicationLockError):
                self._stage(fx, "verify", _RecordingGitHub(), push_transport=InMemoryPushTransport(), publication_lock_wait_seconds=0.2)
            cp = fx.store.load_checkpoint(fx.run_id, 1)
            assert cp is not None
            self.assertEqual(cp.failure_kind, "publication_lock_contention")
            self.assertNotEqual(cp.stage, Stage.FAILED)
            self.assertIsNotNone(cp.verification_manifest)

    def test_stage_cli_preflight_runs_under_the_publication_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _build_fixture(Path(tmp), run_id="r-pre")
            _hold_foreign_lock(fx.store)
            gh = _RecordingGitHub()
            with self.assertRaises(PublicationLockError):
                self._stage(fx, "triage", gh, publication_lock_wait_seconds=0.2)
            self.assertEqual(gh.pr_lookups, 0)

    def test_queue_classification_preserves_precise_kinds(self) -> None:
        cases = [
            ("integrity", PublicationIntegrityError("x"), "", "verification_invalidated", False),
            ("conflict", RemoteStateConflictError("x"), "", "verification_invalidated", False),
            ("lock", PublicationLockError("x"), "", "publication_lock_contention", True),
            ("transient", PublicationTransientError("x"), "", "publication_pending_reconciliation", True),
            ("omega_terminal", OmegaTerminalIssueError("x"), "verification_invalidated", "verification_invalidated", False),
            ("omega_exec_lock", OmegaExecutionError("x"), "publication_lock_contention", "publication_lock_contention", True),
            ("omega_exec_pending", OmegaExecutionError("x"), "publication_pending_reconciliation", "publication_pending_reconciliation", True),
        ]
        for name, exc, seeded_kind, expected_kind, resumable in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo, _bare = _init_repo_with_bare_remote(root)
                cfg = _config(root, repo)
                store = CheckpointStore(cfg.state_db_path)
                pipe = IssuePipeline(
                    config=cfg,
                    store=store,
                    logger=RunLogger(cfg.logs_dir, f"r-{name}"),
                    github=_RecordingGitHub(),
                    tirion=object(),  # type: ignore[arg-type]
                    sonar=object(),  # type: ignore[arg-type]
                )
                issue = GitHubIssue(number=1, title="Fix add", body="")

                def _raise(run_id: str, issue: GitHubIssue, _exc: Exception = exc, _kind: str = seeded_kind) -> Any:
                    if _kind:
                        cp = store.load_checkpoint(run_id, issue.number)
                        assert cp is not None
                        cp.failure_kind = _kind
                        store.save_checkpoint(cp)
                    raise _exc

                with patch.object(IssuePipeline, "process_issue", side_effect=_raise):
                    results = pipe.run_queue(f"r-{name}", [issue])
                self.assertEqual(results[0].failure_kind, expected_kind)
                incomplete = [c.issue_number for c in store.list_incomplete_issues(f"r-{name}")]
                self.assertEqual(1 in incomplete, resumable, msg=f"{name}: stage={results[0].stage}")


class OmegaTypedErrorTests(unittest.TestCase):
    def test_sandbox_error_from_omega_client_propagates_typed_not_nameerror(self) -> None:
        from noxx.git_ops import WorktreeStateError
        from noxx.omega_runtime import OmegaDurableOrchestrator
        from noxx.sandbox import SandboxIsolationError

        for exc_type in (SandboxIsolationError, WorktreeStateError):
            with self.subTest(exc=exc_type.__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                store = CheckpointStore(root / "state.db")
                store.start_run("r-omega")
                cp = IssueCheckpoint(run_id="r-omega", issue_number=1, issue_title="t", issue_url="")
                store.save_checkpoint(cp)

                class _Runs:
                    def wait(self, *a: Any, **k: Any) -> Any:  # noqa: ARG002
                        raise exc_type("boom")

                class _Client:
                    runs = _Runs()

                orch = OmegaDurableOrchestrator(
                    OmegaConfig(enabled=False), store, RunLogger(root / "logs", "r-omega")
                )
                with patch.object(OmegaDurableOrchestrator, "_get_client", return_value=_Client()), patch.object(
                    OmegaDurableOrchestrator, "ensure_issue_thread", return_value="thread-1"
                ), patch.object(OmegaDurableOrchestrator, "_resolve_entry_id", return_value="entry-1"):
                    with self.assertRaises(exc_type):
                        orch.run_omega_workflow(cp, str(root / "noxx.toml"), max_attempts=1, backoff_seconds=0)
                self.assertIn("boom", cp.error)


if __name__ == "__main__":
    unittest.main()
