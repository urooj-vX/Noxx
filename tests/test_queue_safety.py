from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from noxx import cli
from noxx.config import (
    GitHubConfig,
    NoxxConfig,
    OmegaConfig,
    PathsConfig,
    SandboxConfig,
    SonarQubeConfig,
    TirionConfig,
    VerificationConfig,
    load_config,
)
from noxx.logging_utils import RunLogger
from noxx.models import (
    ExistingPullRequest,
    GitHubIssue,
    IssueCheckpoint,
    Outcome,
    SonarResult,
    Stage,
)
from noxx.pipeline import IssuePipeline
from noxx.report import build_draft_pr_body, render_morning_report
from noxx.roles.verify import VerifyRole
from noxx.reproducer_guard import ReproducerGuard
from noxx.sandbox import SandboxRunner
from noxx.state import CheckpointStore
from noxx.tirion_runner import TirionRunResult

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _publication_fakes import InMemoryPushTransport  # noqa: E402

REPRO_RUNNER_CMD = [
    sys.executable,
    "-c",
    (
        "import importlib.util, pathlib, sys, unittest; "
        "p = pathlib.Path(sys.argv[1]); "
        "spec = importlib.util.spec_from_file_location('noxx_repro', p); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "suite = unittest.defaultTestLoader.loadTestsFromModule(mod); "
        "sys.exit(0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1) "
        "if suite.countTestCases() > 0 else "
        "([fn() for k, fn in vars(mod).items() if k.startswith('test_') and callable(fn)] or sys.exit(2))"
    ),
]


def _init_two_module_repo(repo_dir: Path) -> None:
    """Create an isolated repo matching noxx-sandbox-lab (unmerged calculator bug + tax bug)."""
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "src" / "calculator.py").write_text(
        "def calculate_discount(price: float, percentage: float) -> float:\n"
        "    return price - price * (percentage / 1000.0)\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_calculator.py").write_text(
        "import unittest\n"
        "from src.calculator import calculate_discount\n\n"
        "class CalculatorTests(unittest.TestCase):\n"
        "    def test_normal_discount(self) -> None:\n"
        "        self.assertAlmostEqual(calculate_discount(100, 20), 80.0)\n"
        "    def test_full_discount(self) -> None:\n"
        "        self.assertAlmostEqual(calculate_discount(100, 100), 0.0)\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "tax.py").write_text(
        "def calculate_total_with_tax(subtotal: float, tax_rate: float) -> float:\n"
        "    return round(subtotal + (tax_rate / 100.0), 2)\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_tax.py").write_text(
        "import unittest\n"
        "from src.tax import calculate_total_with_tax\n\n"
        "class TaxTests(unittest.TestCase):\n"
        "    def test_standard_tax(self) -> None:\n"
        "        self.assertAlmostEqual(calculate_total_with_tax(200.0, 10.0), 220.0)\n"
        "    def test_zero_tax(self) -> None:\n"
        "        self.assertAlmostEqual(calculate_total_with_tax(100.0, 0.0), 100.0)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=repo_dir, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "baseline"], cwd=repo_dir, check=True, capture_output=True)


def _seed_verified_pr_provenance(
    store: CheckpointStore,
    *,
    issue: GitHubIssue,
    pr: ExistingPullRequest,
    run_id: str = "run-prior-verified",
    repo: str = "org/fork",
    baseline_sha: str = "b" * 40,
    repro_sha: str = "c" * 64,
    diff_fp: str = "d" * 64,
    analysis_id: str = "73d3a37b-fcea-4b89-8479-6e7cbf6c8541",
    ce_task_id: str = "ce-task-verified-1",
    project_key: str = "proj-key",
    server_url: str = "https://sonarqube.us",
    commit_sha: str | None = None,
    include_journal: bool = True,
    include_manifest: bool = True,
    journal_manifest_sha: str | None = None,
) -> None:
    """Persist matching durable checkpoint + immutable manifest + journal provenance for a genuine verified PR."""
    from noxx.publication import build_verification_manifest

    store.start_run(run_id)
    published_sha = (commit_sha or pr.head_sha).lower()
    manifest = build_verification_manifest(
        issue_number=issue.number,
        repo=repo,
        baseline_commit=baseline_sha,
        verified_worktree_head=baseline_sha,
        reproducer_sha256=repro_sha,
        diff_fingerprint=diff_fp,
        changed_files=["src/tax.py"],
        relevant_test_fingerprint="e" * 64,
        full_suite_test_fingerprint="f" * 64,
        sonar_project_key=project_key,
        sonar_server_url=server_url,
        sonar_ce_task_id=ce_task_id,
        sonar_analysis_id=analysis_id,
        sonar_status="OK",
        sonar_revision=baseline_sha,
    )
    cp = IssueCheckpoint(
        run_id=run_id,
        issue_number=issue.number,
        issue_title=issue.title,
        issue_url=issue.url,
        stage=Stage.DONE,
        outcome=Outcome.REPRODUCED_AND_FIXED,
        branch_name=pr.head_branch,
        baseline_commit=baseline_sha,
        draft_pr_url=pr.url,
        reproducer={"path": f"/tmp/repro_{issue.number}.py", "sha256": repro_sha, "baseline_failed": True},
        repair_attempts=[
            {
                "attempt": 1,
                "patch_applied": True,
                "reproducer_passed": True,
                "existing_tests_passed": True,
                "sonar_passed": True,
                "sonar_status": "OK",
                "sonar_analysis_id": analysis_id,
                "sonar_ce_task_id": ce_task_id,
                "sonar_project_key": project_key,
                "sonar_server_url": server_url.rstrip("/"),
                "baseline_commit": baseline_sha,
                "diff_fingerprint": diff_fp,
                "reproducer_sha256": repro_sha,
            }
        ],
        verification={
            "verified": True,
            "sonarqube_gate_passed": True,
            "sonar_status": "OK",
            "sonar_analysis_id": analysis_id,
            "sonar_ce_task_id": ce_task_id,
            "sonar_project_key": project_key,
            "sonar_server_url": server_url.rstrip("/"),
            "sonar_revision": baseline_sha,
            "diff_fingerprint": diff_fp,
            "changed_files": ["src/tax.py"],
            "relevant_test_fingerprint": "e" * 64,
            "full_suite_test_fingerprint": "f" * 64,
            "verification_manifest_hash": manifest.manifest_sha256,
        },
        verification_manifest=manifest.to_dict() if include_manifest else None,
    )
    store.save_checkpoint(cp)
    if include_journal:
        store.record_journal(
            run_id,
            issue.number,
            "create_draft_pr",
            {
                "issue_number": issue.number,
                "repo": repo,
                "head_branch": pr.head_branch,
                "base_branch": pr.base_branch,
                "draft_pr_url": pr.url,
                "pr_number": pr.number,
                "commit_sha": published_sha,
                "baseline_commit": baseline_sha,
                "reproducer_sha256": repro_sha,
                "diff_fingerprint": diff_fp,
                "sonar_analysis_id": analysis_id,
                "sonar_ce_task_id": ce_task_id,
                "sonar_project_key": project_key,
                "sonar_server_url": server_url.rstrip("/"),
                "sonar_status": "OK",
                "manifest_sha256": journal_manifest_sha or manifest.manifest_sha256,
            },
        )


def _verified_pr_body(
    issue_number: int,
    *,
    commit_sha: str = "a" * 40,
    baseline_sha: str = "b" * 40,
    repro_sha: str = "c" * 64,
    diff_fp: str = "d" * 64,
    analysis_id: str = "73d3a37b-fcea-4b89-8479-6e7cbf6c8541",
    ce_task_id: str = "ce-task-verified-1",
    project_key: str = "proj-key",
    server_url: str = "https://sonarqube.us",
) -> str:
    return (
        f"Automated Night Shift draft PR for #{issue_number}.\n\n"
        "### Verification Gates\n"
        "- Baseline reproducer failed: `True`\n"
        f"- Reproducer hash unchanged (`{repro_sha}`): `True`\n"
        "- Post-patch reproducer passed: `True`\n"
        "- Existing tests passed: `True`\n"
        "- SonarQube quality gate passed: `True` "
        f"(OK: Quality Gate passed, analysisId=`{analysis_id}`, ceTaskId=`{ce_task_id}`, "
        f"projectKey=`{project_key}`, serverUrl=`{server_url}`)\n\n"
        f"Commit: `{commit_sha}`\n"
        f"Baseline: `{baseline_sha}`\n"
        f"Diff_fingerprint: `{diff_fp}`\n"
    )


class _ConfigurableGitHub:
    def __init__(
        self,
        *,
        issues: list[GitHubIssue],
        prs: list[ExistingPullRequest] | None = None,
        pr_lookup_error: Exception | None = None,
    ) -> None:
        self.issues = {i.number: i for i in issues}
        self._issue_list = list(issues)
        self.prs = list(prs or [])
        self.pr_lookup_error = pr_lookup_error
        self.created_prs: list[dict[str, str]] = []

    def list_issues(self, *, label: str, limit: int) -> list[GitHubIssue]:  # noqa: ARG002
        return self._issue_list[:limit]

    def get_issue(self, issue_number: int) -> GitHubIssue:
        return self.issues[issue_number]

    def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None:
        for pr in self.prs:
            if (
                pr.state.upper() == "OPEN"
                and pr.head_branch == head_branch
                and pr.base_branch == base_branch
            ):
                return pr.url
        return None

    def find_prs_for_issue(
        self,
        *,
        issue_number: int,  # noqa: ARG002
        base_branch: str,  # noqa: ARG002
    ) -> list[ExistingPullRequest]:
        if self.pr_lookup_error is not None:
            raise self.pr_lookup_error
        return list(self.prs)

    def create_draft_pr(self, *, head_branch: str, base_branch: str, title: str, body: str) -> str:
        url = f"https://github.com/org/fork/pull/{10 + len(self.created_prs)}"
        self.created_prs.append(
            {"head": head_branch, "base": base_branch, "title": title, "body": body, "url": url}
        )
        self.prs.append(
            ExistingPullRequest(
                number=10 + len(self.created_prs),
                url=url,
                title=title,
                body=body,
                state="OPEN",
                is_draft=True,
                head_branch=head_branch,
                base_branch=base_branch,
            )
        )
        return url


class _RecordingTaxTirion:
    def __init__(self, *, actually_fix: bool = True) -> None:
        self.called_prompts: list[str] = []
        self.actually_fix = actually_fix

    def run_repair(self, *, worktree_dir: Path, prompt: str, attempt: int) -> TirionRunResult:  # noqa: ARG002
        self.called_prompts.append(prompt)
        if self.actually_fix:
            (worktree_dir / "src" / "tax.py").write_text(
                "def calculate_total_with_tax(subtotal: float, tax_rate: float) -> float:\n"
                "    return round(subtotal * (1.0 + tax_rate / 100.0), 2)\n",
                encoding="utf-8",
            )
            return TirionRunResult(exit_code=0, outcome="success", final_text="fixed tax")
        return TirionRunResult(exit_code=0, outcome="success", final_text="no changes made")


class _OkSonar:
    def __init__(self, *, revision: str = "b" * 40) -> None:
        self.lookup_calls: list[tuple[str, str, str, str]] = []
        self._revision = revision
        self._last_check_revision: dict[str, str] = {}

    def check_quality_gate(self, *, worktree_dir: Path, branch_name: str) -> SonarResult:  # noqa: ARG002
        from noxx.git_ops import head_commit

        try:
            rev = head_commit(worktree_dir)
        except Exception:  # noqa: BLE001
            rev = self._revision
        self._last_check_revision["aid-tax-1234"] = rev
        return SonarResult(
            executed=True,
            passed=True,
            status="OK",
            sonar_status="OK",
            details="Quality Gate OK",
            analysis_id="aid-tax-1234",
            ce_task_id="ce-tax-1234",
            project_key="proj-key",
            server_url="https://sonarqube.us",
            revision=rev,
        )

    def fetch_quality_gate_by_analysis_id(
        self,
        *,
        analysis_id: str,
        ce_task_id: str = "",
        expected_project_key: str = "",
        expected_server_url: str = "",
    ) -> SonarResult:
        self.lookup_calls.append(
            (analysis_id, ce_task_id, expected_project_key, expected_server_url)
        )
        if expected_project_key and expected_project_key != "proj-key":
            return SonarResult(
                executed=False,
                passed=False,
                status="PROJECT_MISMATCH",
                details="Project mismatch",
                analysis_id=analysis_id,
                project_key=expected_project_key,
                server_url="https://sonarqube.us",
            )
        if expected_server_url and expected_server_url.rstrip("/") != "https://sonarqube.us":
            return SonarResult(
                executed=False,
                passed=False,
                status="SERVER_MISMATCH",
                details="Server mismatch",
                analysis_id=analysis_id,
                project_key="proj-key",
                server_url=expected_server_url,
            )
        if analysis_id not in ("73d3a37b-fcea-4b89-8479-6e7cbf6c8541", "aid-tax-1234"):
            return SonarResult(
                executed=True,
                passed=False,
                status="ANALYSIS_NOT_FOUND",
                details="Unrecognized analysisId",
                analysis_id=analysis_id,
                project_key="proj-key",
                server_url="https://sonarqube.us",
            )
        return SonarResult(
            executed=True,
            passed=True,
            status="OK",
            sonar_status="OK",
            details="Quality Gate OK",
            analysis_id=analysis_id,
            ce_task_id=ce_task_id or ("ce-tax-1234" if analysis_id == "aid-tax-1234" else "ce-task-verified-1"),
            project_key="proj-key",
            server_url="https://sonarqube.us",
            revision=self._last_check_revision.get(analysis_id, self._revision),
        )


class QueueSafetyRemediationTests(unittest.TestCase):
    def _issue_1(self) -> GitHubIssue:
        return GitHubIssue(
            number=1,
            title="Fix incorrect discount percentage calculation",
            body="```python\nfrom src.calculator import calculate_discount\nassert calculate_discount(100, 20) == 80.0\n```",
            url="https://github.com/org/fork/issues/1",
            labels=("bug",),
        )

    def _issue_3(self) -> GitHubIssue:
        return GitHubIssue(
            number=3,
            title="Fix flat tax calculation in calculate_total_with_tax",
            body=(
                "```python\nimport unittest\nfrom src.tax import calculate_total_with_tax\n"
                "class ReproTax(unittest.TestCase):\n"
                "    def test_tax(self):\n"
                "        self.assertAlmostEqual(calculate_total_with_tax(200.0, 10.0), 220.0)\n```"
            ),
            url="https://github.com/org/fork/issues/3",
            labels=("bug",),
        )

    def _build_cfg(self, tmp_root: Path, repo_dir: Path, *, max_issues: int = 2, expected_queue_size: int | None = None) -> NoxxConfig:
        return NoxxConfig(
            github=GitHubConfig(
                fork_repo="org/fork",
                issue_repo="org/fork",
                base_branch="main",
                max_issues=max_issues,
                expected_queue_size=expected_queue_size,
            ),
            paths=PathsConfig(target_repo_dir=repo_dir, runtime_dir=tmp_root / "rt"),
            omega=OmegaConfig(enabled=False),
            tirion=TirionConfig(max_repair_attempts=1),
            sandbox=SandboxConfig(require_os_sandbox=False),
            verification=VerificationConfig(
                existing_test_command=[sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
                reproducer_command=REPRO_RUNNER_CMD,
                issue_test_commands={3: [sys.executable, "-m", "unittest", "tests.test_tax", "-v"]},
            ),
            sonarqube=SonarQubeConfig(enabled=True, host_url="https://sonarqube.us", project_key="proj-key"),
        )

    def test_pr_deduplication_preserves_verified_draft_and_blocks_ambiguous_or_api_errors(self) -> None:
        i1 = self._issue_1()
        verified_pr2 = ExistingPullRequest(
            number=2,
            url="https://github.com/org/fork/pull/2",
            title="[Noxx Draft] Fix #1: Fix incorrect discount percentage calculation",
            body=_verified_pr_body(1),
            state="OPEN",
            is_draft=True,
            head_branch="noxx/issue-1-verified-fix",
            base_branch="main",
            head_sha="a" * 40,
        )

        # 1. Existing verified draft PR #2 with matching durable checkpoint + journal -> preserved cleanly
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "target"
            _init_two_module_repo(repo)
            cfg = self._build_cfg(root, repo, max_issues=1)
            gh = _ConfigurableGitHub(issues=[i1], prs=[verified_pr2])
            tir = _RecordingTaxTirion()
            store = CheckpointStore(cfg.state_db_path)
            _seed_verified_pr_provenance(store, issue=i1, pr=verified_pr2)
            logger = RunLogger(cfg.logs_dir, "run-verified-pr")
            pipe = IssuePipeline(config=cfg, store=store, logger=logger, github=gh, tirion=tir, sonar=_OkSonar())
            cp = pipe.process_issue("run-verified-pr", i1)
            self.assertEqual(cp.stage, Stage.DONE)
            self.assertEqual(cp.outcome, Outcome.REPRODUCED_AND_FIXED)
            self.assertEqual(cp.failure_kind, "existing_verified_pr")
            self.assertEqual(cp.draft_pr_url, "https://github.com/org/fork/pull/2")
            self.assertEqual(cp.branch_name, "noxx/issue-1-verified-fix")
            self.assertEqual(len(tir.called_prompts), 0)
            self.assertEqual(len(gh.created_prs), 0)

        # 2. Unverified PR, non-draft PR, mismatched head/base branch, duplicate open PRs -> manual review required (no Tirion/PR)
        ambiguous_cases = [
            (
                "unverified_body",
                [ExistingPullRequest(number=21, url="https://g/21", title="Fix #1", body="Tests passed", state="OPEN", is_draft=True, head_branch="noxx/issue-1", base_branch="main", head_sha="a" * 40)],
            ),
            (
                "non_draft_pr",
                [ExistingPullRequest(number=22, url="https://g/22", title="Fix #1", body=_verified_pr_body(1), state="OPEN", is_draft=False, head_branch="noxx/issue-1", base_branch="main", head_sha="a" * 40)],
            ),
            (
                "mismatched_head_branch",
                [ExistingPullRequest(number=23, url="https://g/23", title="Fix #1", body=_verified_pr_body(1), state="OPEN", is_draft=True, head_branch="feature/manual-1", base_branch="main", head_sha="a" * 40)],
            ),
            (
                "mismatched_base_branch",
                [ExistingPullRequest(number=24, url="https://g/24", title="Fix #1", body=_verified_pr_body(1), state="OPEN", is_draft=True, head_branch="noxx/issue-1", base_branch="release", head_sha="a" * 40)],
            ),
            (
                "duplicate_open_prs",
                [verified_pr2, ExistingPullRequest(number=25, url="https://g/25", title="Another #1", body="", state="OPEN", is_draft=True, head_branch="noxx/issue-1", base_branch="main", head_sha="a" * 40)],
            ),
            (
                "short_prefix_hash_rejected",
                [ExistingPullRequest(number=26, url="https://g/26", title="Fix #1", body=_verified_pr_body(1, repro_sha="819f28decf23"), state="OPEN", is_draft=True, head_branch="noxx/issue-1", base_branch="main", head_sha="a" * 40)],
            ),
            (
                "stale_head_sha_rejected",
                [ExistingPullRequest(number=27, url="https://g/27", title="Fix #1", body=_verified_pr_body(1, commit_sha="e" * 40), state="OPEN", is_draft=True, head_branch="noxx/issue-1", base_branch="main", head_sha="a" * 40)],
            ),
            (
                "incorrect_analysis_id_rejected_by_sonar",
                [ExistingPullRequest(number=28, url="https://g/28", title="Fix #1", body=_verified_pr_body(1, analysis_id="fabricated-aid-999"), state="OPEN", is_draft=True, head_branch="noxx/issue-1", base_branch="main", head_sha="a" * 40)],
            ),
            (
                "wrong_project_key_rejected_before_sonar",
                [ExistingPullRequest(number=29, url="https://g/29", title="Fix #1", body=_verified_pr_body(1, project_key="other/proj"), state="OPEN", is_draft=True, head_branch="noxx/issue-1", base_branch="main", head_sha="a" * 40)],
            ),
            (
                "wrong_server_url_rejected_before_sonar",
                [ExistingPullRequest(number=30, url="https://g/30", title="Fix #1", body=_verified_pr_body(1, server_url="https://sonarcloud.io"), state="OPEN", is_draft=True, head_branch="noxx/issue-1", base_branch="main", head_sha="a" * 40)],
            ),
            (
                "contradictory_gate_status",
                [ExistingPullRequest(number=31, url="https://g/31", title="Fix #1", body=_verified_pr_body(1).replace("Quality Gate passed", "Quality Gate FAILED"), state="OPEN", is_draft=True, head_branch="noxx/issue-1", base_branch="main", head_sha="a" * 40)],
            ),
            (
                "missing_diff_fingerprint",
                [ExistingPullRequest(number=32, url="https://g/32", title="Fix #1", body="\n".join(ln for ln in _verified_pr_body(1).splitlines() if "Diff_fingerprint" not in ln), state="OPEN", is_draft=True, head_branch="noxx/issue-1", base_branch="main", head_sha="a" * 40)],
            ),
        ]
        for label, prs in ambiguous_cases:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = root / "target"
                _init_two_module_repo(repo)
                cfg = self._build_cfg(root, repo, max_issues=1)
                gh = _ConfigurableGitHub(issues=[i1], prs=prs)
                tir = _RecordingTaxTirion()
                store = CheckpointStore(cfg.state_db_path)
                pipe = IssuePipeline(
                    config=cfg,
                    store=store,
                    logger=RunLogger(cfg.logs_dir, f"r-{label}"),
                    github=gh,
                    tirion=tir,
                    sonar=_OkSonar(),
                )
                cp = pipe.run_queue(f"r-{label}", [i1])[0]
                self.assertEqual(cp.stage, Stage.FAILED, msg=label)
                self.assertEqual(cp.failure_kind, "manual_review_required", msg=label)
                self.assertEqual(len(tir.called_prompts), 0, msg=label)
                self.assertEqual(len(gh.created_prs), 0, msg=label)
                rep = render_morning_report([cp], run_id=f"r-{label}", target_repo="org/fork")
                self.assertIn("manual review required", rep, msg=label)

        # 3. Closed PR must NOT count as an existing verified active PR
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "target"
            _init_two_module_repo(repo)
            cfg = self._build_cfg(root, repo, max_issues=1)
            closed_pr = ExistingPullRequest(
                number=99,
                url="https://github.com/org/fork/pull/99",
                title="[Noxx Draft] Fix #1",
                body=_verified_pr_body(1),
                state="CLOSED",
                is_draft=True,
                head_branch="noxx/issue-1-verified-fix",
                base_branch="main",
            )
            gh = _ConfigurableGitHub(issues=[i1], prs=[closed_pr])
            tir = _RecordingTaxTirion(actually_fix=False)
            store = CheckpointStore(cfg.state_db_path)
            pipe = IssuePipeline(
                config=cfg,
                store=store,
                logger=RunLogger(cfg.logs_dir, "r-closed"),
                github=gh,
                tirion=tir,
                sonar=_OkSonar(),
            )
            cp = pipe.process_issue("r-closed", i1)
            self.assertNotEqual(cp.failure_kind, "existing_verified_pr")
            self.assertEqual(len(tir.called_prompts), 1)
            self.assertEqual(cp.outcome, Outcome.REPRODUCED_ONLY)

        # 4. GitHub API error / permission denied during PR lookup fails closed without calling Tirion
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "target"
            _init_two_module_repo(repo)
            cfg = self._build_cfg(root, repo, max_issues=1)
            gh = _ConfigurableGitHub(issues=[i1], pr_lookup_error=RuntimeError("gh pr list HTTP 403 Forbidden"))
            tir = _RecordingTaxTirion()
            store = CheckpointStore(cfg.state_db_path)
            pipe = IssuePipeline(
                config=cfg,
                store=store,
                logger=RunLogger(cfg.logs_dir, "r-gh-err"),
                github=gh,
                tirion=tir,
                sonar=_OkSonar(),
            )
            res = pipe.run_queue("r-gh-err", [i1])
            self.assertEqual(res[0].stage, Stage.FAILED)
            self.assertEqual(res[0].failure_kind, "execution_failure")
            self.assertIn("403", res[0].error)
            self.assertEqual(len(tir.called_prompts), 0)

    def test_issue_scoped_verification_and_two_issue_queue_preserve_pr2_and_publish_issue3(self) -> None:
        i1 = self._issue_1()
        i3 = self._issue_3()
        verified_pr2 = ExistingPullRequest(
            number=2,
            url="https://github.com/org/fork/pull/2",
            title="[Noxx Draft] Fix #1: Fix incorrect discount percentage calculation",
            body=_verified_pr_body(1),
            state="OPEN",
            is_draft=True,
            head_branch="noxx/issue-1-verified-fix",
            base_branch="main",
            head_sha="a" * 40,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "target"
            _init_two_module_repo(repo)
            cfg = self._build_cfg(root, repo, max_issues=2, expected_queue_size=2)
            gh = _ConfigurableGitHub(issues=[i1, i3], prs=[verified_pr2])
            tir = _RecordingTaxTirion(actually_fix=True)
            store = CheckpointStore(cfg.state_db_path)
            _seed_verified_pr_provenance(store, issue=i1, pr=verified_pr2)
            logger = RunLogger(cfg.logs_dir, "run-two-issues")
            pipe = IssuePipeline(
                config=cfg,
                store=store,
                logger=logger,
                github=gh,
                tirion=tir,
                sonar=_OkSonar(),
                push_transport=InMemoryPushTransport(),
            )
            results = pipe.run_queue("run-two-issues", [i1, i3])
            self.assertEqual(len(results), 2)

            # Issue #1 preserved PR #2 with zero Tirion calls
            cp1 = results[0]
            self.assertEqual(cp1.issue_number, 1)
            self.assertEqual(cp1.outcome, Outcome.REPRODUCED_AND_FIXED)
            self.assertEqual(cp1.failure_kind, "existing_verified_pr")
            self.assertEqual(cp1.draft_pr_url, "https://github.com/org/fork/pull/2")

            # Issue #3 repaired src/tax.py, passed relevant tests.test_tax, preserved diagnostic full-suite evidence, published PR
            cp3 = results[1]
            self.assertEqual(cp3.issue_number, 3)
            self.assertEqual(cp3.outcome, Outcome.REPRODUCED_AND_FIXED)
            self.assertEqual(cp3.branch_name, "noxx/issue-3")
            self.assertEqual(len(tir.called_prompts), 1)
            self.assertEqual(len(gh.created_prs), 1)
            self.assertEqual(gh.created_prs[0]["head"], "noxx/issue-3")
            self.assertIn("issue_scoped (#3)", gh.created_prs[0]["body"])
            self.assertIn("Diagnostic full-suite result: passed=`False`", gh.created_prs[0]["body"])
            self.assertIn("test_full_discount", cp3.verification["diagnostic_full_suite_summary"])

            # Resume run-two-issues does not repeat completed #1 or #3 and creates zero duplicate PRs
            resumed = pipe.resume_run("run-two-issues")
            self.assertEqual(resumed, [])
            self.assertEqual(len(tir.called_prompts), 1)
            self.assertEqual(len(gh.created_prs), 1)

            # Unscoped verification on #99 cannot ignore unrelated calculator baseline failures
            guard = ReproducerGuard(cfg.reproducers_dir)
            repro_file, repro_sha = guard.write_and_lock(
                99, "def test_repro():\n    assert True\n", worktree_dir=repo
            )
            v_role = VerifyRole(config=cfg, guard=guard, sandbox=SandboxRunner(cfg.sandbox_home_dir, require_os_sandbox=False), sonar=_OkSonar())
            from noxx.models import ReproducerArtifact

            v_unscoped = v_role.run(
                ReproducerArtifact(path=str(repro_file), sha256=repro_sha, baseline_commit=subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip(), baseline_failed=True),
                worktree_dir=repo,
                branch_name="noxx/issue-99",
                issue_number=99,
            )
            self.assertFalse(v_unscoped.verified)
            self.assertFalse(v_unscoped.existing_tests_passed)
            self.assertEqual(v_unscoped.test_scope, "full_suite")

            # Relevant tests failing on #3 ALWAYS fail verification even when baseline full suite recorded
            v_scoped_fail = v_role.run(
                ReproducerArtifact(
                    path=str(repro_file),
                    sha256=repro_sha,
                    baseline_commit=subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip(),
                    baseline_failed=True,
                    baseline_full_suite_executed=True,
                    baseline_full_suite_exit_code=1,
                    baseline_failing_tests=[
                        "test_full_discount (tests.test_calculator.CalculatorTests.test_full_discount)",
                        "test_normal_discount (tests.test_calculator.CalculatorTests.test_normal_discount)",
                    ],
                    baseline_full_suite_comparable=True,
                ),
                worktree_dir=repo,
                branch_name="noxx/issue-3",
                issue_number=3,
            )
            self.assertFalse(v_scoped_fail.verified)
            self.assertFalse(v_scoped_fail.existing_tests_passed)
            self.assertFalse(v_scoped_fail.relevant_tests_passed)
            self.assertEqual(v_scoped_fail.test_scope, "issue_scoped (#3)")

            # Missing/unexecuted baseline on scoped issue #3 FAILS CLOSED even if tests.test_tax passes
            v_no_base = v_role.run(
                ReproducerArtifact(
                    path=str(repro_file),
                    sha256=repro_sha,
                    baseline_commit=subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip(),
                    baseline_failed=True,
                    baseline_full_suite_executed=False,
                    baseline_full_suite_comparable=False,
                ),
                worktree_dir=repo,
                branch_name="noxx/issue-3",
                issue_number=3,
            )
            self.assertFalse(v_no_base.verified)
            self.assertFalse(v_no_base.existing_tests_passed)
            self.assertFalse(v_no_base.baseline_full_suite_comparable)

    def test_config_and_cli_fail_closed_on_queue_truncation_or_count_mismatch(self) -> None:
        _legacy = patch.object(__import__('noxx.cli', fromlist=['cli']), "_LEGACY_HOST_PIPELINE_FOR_TESTS", True)  # Phase 8: explicit legacy-fixture opt-in
        _legacy.start()
        self.addCleanup(_legacy.stop)
        # Deterministic queue configuration (the two-issue live-queue shape: max_issues = expected_queue_size = 2,
        # an issue-scoped test command for #3). Written per test so it never depends on a local noxx.toml.
        with tempfile.TemporaryDirectory() as tmp0:
            queue_toml = Path(tmp0) / "noxx.toml"
            queue_toml.write_text(
                '[github]\nfork_repo = "org/fork"\nissue_repo = "org/fork"\nmax_issues = 2\nexpected_queue_size = 2\n'
                f'[paths]\ntarget_repo_dir = "{Path(tmp0) / "target"}"\nruntime_dir = "{Path(tmp0) / "rt"}"\n'
                '[sandbox]\nrequire_os_sandbox = false\n'
                '[verification.issue_test_commands]\n3 = ["python3", "-m", "unittest", "tests.test_tax"]\n',
                encoding="utf-8",
            )
            live_cfg = load_config(queue_toml)
        self.assertEqual(live_cfg.github.max_issues, 2)
        self.assertEqual(live_cfg.github.expected_queue_size, 2)
        self.assertIn(3, live_cfg.verification.issue_test_commands)
        self.assertIn("tests.test_tax", live_cfg.verification.issue_test_commands[3])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "target"
            _init_two_module_repo(repo)
            cfg_path = root / "noxx.toml"
            cfg_path.write_text(
                f'[github]\nfork_repo = "org/fork"\nissue_repo = "org/fork"\nmax_issues = 2\nexpected_queue_size = 2\n'
                f'[paths]\ntarget_repo_dir = "{repo}"\nruntime_dir = "{root / "rt"}"\n'
                f'[sandbox]\nrequire_os_sandbox = false\n',
                encoding="utf-8",
            )
            three_issues = [
                GitHubIssue(number=1, title="A", body=""),
                GitHubIssue(number=2, title="B", body=""),
                GitHubIssue(number=3, title="C", body=""),
            ]
            one_issue = [GitHubIssue(number=1, title="A", body="")]

            with patch("noxx.cli.GhCliClient", return_value=_ConfigurableGitHub(issues=three_issues)):
                with self.assertRaises(RuntimeError) as ctx_trunc:
                    cli.main(["run-queue", "--config", str(cfg_path), "--run-id", "r-trunc"])
                self.assertIn("silent queue truncation", str(ctx_trunc.exception))

            with patch("noxx.cli.GhCliClient", return_value=_ConfigurableGitHub(issues=one_issue)):
                with self.assertRaises(RuntimeError) as ctx_short:
                    cli.main(["run-queue", "--config", str(cfg_path), "--run-id", "r-short"])
                self.assertIn("Expected exactly 2", str(ctx_short.exception))

            # Duplicate PR prevention via find_any_open_pr_for_issue even when checkpoint branch is noxx/issue-1
            cfg_ok = load_config(cfg_path)
            pr2 = ExistingPullRequest(
                number=2,
                url="https://github.com/org/fork/pull/2",
                title="[Noxx Draft] Fix #1",
                body=_verified_pr_body(1),
                state="OPEN",
                is_draft=True,
                head_branch="noxx/issue-1-verified-fix",
                base_branch="main",
            )
            gh = _ConfigurableGitHub(issues=[self._issue_1()], prs=[pr2])
            store = CheckpointStore(cfg_ok.state_db_path)
            pipe = IssuePipeline(
                config=cfg_ok,
                store=store,
                logger=RunLogger(cfg_ok.logs_dir, "r-dup-guard"),
                github=gh,
                tirion=_RecordingTaxTirion(),
                sonar=_OkSonar(),
            )
            cp = IssueCheckpoint(
                run_id="r-dup-guard",
                issue_number=1,
                issue_title="Fix #1",
                issue_url="",
                branch_name="noxx/issue-1",
            )
            from noxx.models import VerificationResult

            v_ok = VerificationResult(
                baseline_reproducer_failed=True,
                reproducer_hash_unchanged=True,
                post_patch_reproducer_passed=True,
                existing_tests_passed=True,
                sonarqube_gate_passed=True,
                verified=True,
                sonar_details="OK",
            )
            # Phase 12.2.10 (N3): an open PR on another branch, with no verification manifest, push
            # journal or matching head SHA, is no longer *adopted* as this run's publication; it
            # still prevents a duplicate PR (fail closed) and requires manual review.
            from noxx.publication_errors import ManualReviewRequiredError, PublicationIntegrityError

            with self.assertRaises((ManualReviewRequiredError, PublicationIntegrityError)):
                pipe._create_draft_pr_idempotent("r-dup-guard", self._issue_1(), cp, repo, v_ok)
            self.assertEqual(len(gh.created_prs), 0)

            # Invalid & trivial no-op issue_test_commands rejected fail-closed
            for bad_toml in (
                '[verification.issue_test_commands]\n3 = []\n',
                '[verification.issue_test_commands]\n"abc" = ["pytest"]\n',
                '[verification.issue_test_commands]\n0 = ["pytest"]\n',
                '[verification.issue_test_commands]\n3 = "pytest -q"\n',
                '[verification.issue_test_commands]\n3 = ["pytest", "   "]\n',
                '[verification.issue_test_commands]\n3 = ["true"]\n',
                '[verification.issue_test_commands]\n3 = ["/bin/sh", "-c", "exit 0"]\n',
                '[verification.issue_test_commands]\n3 = ["python3", "-c", "pass"]\n',
                '[verification.issue_test_commands]\n3 = ["python3", "-m", "http.server"]\n',
                '[verification.issue_test_commands]\n3 = ["pytest", "/tmp/reproducers/repro_issue_3.py"]\n',
            ):
                bad_cfg = root / "bad.toml"
                bad_cfg.write_text(bad_toml, encoding="utf-8")
                with self.assertRaises(ValueError, msg=bad_toml):
                    load_config(bad_cfg)

    def test_adversarial_edge_cases_issue_matching_empty_outputs_and_gate_isolation(self) -> None:
        from noxx.github_client import evaluate_existing_issue_prs
        from noxx.models import ReproducerArtifact
        from noxx.sandbox import SandboxResult

        # 1. #11 PR must never cross-match issue #1; MERGED PR does not count as open active PR
        gh_num_boundary = _ConfigurableGitHub(
            issues=[self._issue_1()],
            prs=[
                ExistingPullRequest(
                    number=11,
                    url="https://g/11",
                    title="Fix #11",
                    body=_verified_pr_body(11),
                    state="OPEN",
                    is_draft=True,
                    head_branch="noxx/issue-11",
                    base_branch="main",
                ),
                ExistingPullRequest(
                    number=12,
                    url="https://g/12",
                    title="Fix #1",
                    body=_verified_pr_body(1),
                    state="MERGED",
                    is_draft=False,
                    head_branch="noxx/issue-1-verified-fix",
                    base_branch="main",
                ),
            ],
        )
        decision = evaluate_existing_issue_prs(gh_num_boundary, issue_number=1, base_branch="main")
        self.assertEqual(decision.status, "none")

        # 2. Scoped test pass CANNOT bypass failing reproducer or failing Sonar gate; empty relevant output fails closed
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "target"
            _init_two_module_repo(repo)
            cfg = self._build_cfg(root, repo, max_issues=2)
            guard = ReproducerGuard(cfg.reproducers_dir)
            repro_file, repro_sha = guard.write_and_lock(
                3, "def test_repro():\n    assert False\n", worktree_dir=repo
            )
            repro = ReproducerArtifact(
                path=str(repro_file),
                sha256=repro_sha,
                baseline_commit=subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip(),
                baseline_failed=True,
                baseline_full_suite_executed=True,
                baseline_full_suite_exit_code=1,
                baseline_failing_tests=["test_normal_discount"],
                baseline_full_suite_comparable=True,
            )

            class _FakeVerifySandbox:
                def __init__(self, *, rel_rc: int, rel_out: str, diag_rc: int, diag_out: str) -> None:
                    self.rel_rc = rel_rc
                    self.rel_out = rel_out
                    self.diag_rc = diag_rc
                    self.diag_out = diag_out
                    self.calls: list[list[str]] = []

                def run(self, command, *, cwd, **kwargs):  # noqa: ARG002
                    cmd_list = list(command)
                    self.calls.append(cmd_list)
                    joined = " ".join(cmd_list)
                    if "noxx_repro" in joined:
                        return SandboxResult(command=cmd_list, returncode=0, stdout="", stderr="")
                    if "tests.test_tax" in joined:
                        return SandboxResult(command=cmd_list, returncode=self.rel_rc, stdout=self.rel_out, stderr="")
                    return SandboxResult(command=cmd_list, returncode=self.diag_rc, stdout=self.diag_out, stderr="")

            # Empty output exit=1 on relevant command ALWAYS fails closed even if diag suite passes
            sb_empty_rel = _FakeVerifySandbox(rel_rc=1, rel_out="", diag_rc=0, diag_out="OK")
            v_empty = VerifyRole(config=cfg, guard=guard, sandbox=sb_empty_rel, sonar=_OkSonar())  # type: ignore[arg-type]
            res_empty = v_empty.run(repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3)
            self.assertFalse(res_empty.verified)
            self.assertFalse(res_empty.existing_tests_passed)
            self.assertFalse(res_empty.relevant_tests_passed)

            # Relevant command reporting Ran 0 tests fails closed
            sb_zero_rel = _FakeVerifySandbox(rel_rc=0, rel_out="Ran 0 tests in 0.000s\n\nOK", diag_rc=0, diag_out="OK")
            v_zero = VerifyRole(config=cfg, guard=guard, sandbox=sb_zero_rel, sonar=_OkSonar())  # type: ignore[arg-type]
            res_zero = v_zero.run(repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3)
            self.assertFalse(res_zero.verified)
            self.assertFalse(res_zero.relevant_tests_passed)

            # Empty crash on diagnostic suite FAILS CLOSED and NEVER reports "0 non-scoped failure(s)"
            sb_empty_diag = _FakeVerifySandbox(rel_rc=0, rel_out="Ran 2 tests\nOK", diag_rc=1, diag_out="")
            v_diag_crash = VerifyRole(config=cfg, guard=guard, sandbox=sb_empty_diag, sonar=_OkSonar())  # type: ignore[arg-type]
            res_diag_crash = v_diag_crash.run(repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3)
            self.assertFalse(res_diag_crash.verified)
            self.assertFalse(res_diag_crash.existing_tests_passed)
            self.assertTrue(res_diag_crash.diagnostic_full_suite_executed)
            self.assertFalse(res_diag_crash.diagnostic_full_suite_passed)
            self.assertNotIn("0 non-scoped", res_diag_crash.diagnostic_full_suite_summary)
            self.assertIn("crashed or failed without parsed test failures", res_diag_crash.diagnostic_full_suite_summary)

            # Failing Sonar gate with passing scoped tests STILL fails verification
            class _FailSonar:
                def check_quality_gate(self, *, worktree_dir: Path, branch_name: str) -> SonarResult:  # noqa: ARG002
                    return SonarResult(executed=True, passed=False, status="ERROR", details="Quality Gate FAILED")

            sb_pass = _FakeVerifySandbox(rel_rc=0, rel_out="Ran 2 tests\nOK", diag_rc=1, diag_out="FAIL: test_normal_discount")
            v_sonar_fail = VerifyRole(config=cfg, guard=guard, sandbox=sb_pass, sonar=_FailSonar())  # type: ignore[arg-type]
            res_sonar_fail = v_sonar_fail.run(repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3)
            self.assertFalse(res_sonar_fail.verified)
            self.assertFalse(res_sonar_fail.sonarqube_gate_passed)

            # Repair that fixes src/tax.py (tests.test_tax passes) BUT breaks unrelated test_zero_discount FAILS verification
            sb_regression = _FakeVerifySandbox(
                rel_rc=0,
                rel_out="Ran 2 tests\nOK",
                diag_rc=1,
                diag_out="FAIL: test_normal_discount\nFAIL: test_zero_discount",
            )
            v_reg = VerifyRole(config=cfg, guard=guard, sandbox=sb_regression, sonar=_OkSonar())  # type: ignore[arg-type]
            res_reg = v_reg.run(repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3)
            self.assertFalse(res_reg.verified)
            self.assertFalse(res_reg.existing_tests_passed)
            self.assertTrue(res_reg.relevant_tests_passed)
            self.assertEqual(res_reg.unchanged_baseline_failures, ["test_normal_discount"])
            self.assertEqual(res_reg.newly_introduced_failures, ["test_zero_discount"])

            # Real failing reproducer with passing scoped tests & OK Sonar STILL fails verification
            v_repro_fail = VerifyRole(
                config=cfg,
                guard=guard,
                sandbox=SandboxRunner(cfg.sandbox_home_dir, require_os_sandbox=False),
                sonar=_OkSonar(),
            )
            res_repro_fail = v_repro_fail.run(repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3)
            self.assertFalse(res_repro_fail.verified)
            self.assertFalse(res_repro_fail.post_patch_reproducer_passed)

        # 3. Atomic SQLite queue initialization rolls back BOTH run record and checkpoints on fault
        with tempfile.TemporaryDirectory() as tmp:
            store = CheckpointStore(Path(tmp) / "state.db")
            with patch("noxx.state.issue_to_dict", side_effect=[{"number": 1}, RuntimeError("boom")]):
                with self.assertRaises(RuntimeError):
                    store.start_run_and_initialize_queue("run-atomic", [self._issue_1(), self._issue_3()])
            self.assertIsNone(store.latest_run_id())
            self.assertEqual(store.list_checkpoints("run-atomic"), [])

    def test_duplicate_rejection_atomic_run_pagination_ordering_and_stage_cli_preflight(self) -> None:
        _legacy = patch.object(__import__('noxx.cli', fromlist=['cli']), "_LEGACY_HOST_PIPELINE_FOR_TESTS", True)  # Phase 8: explicit legacy-fixture opt-in
        _legacy.start()
        self.addCleanup(_legacy.stop)
        from noxx import stage_cli
        from noxx.github_client import GhCliClient

        i1 = self._issue_1()
        i3 = self._issue_3()

        # 1. Duplicate issue IDs rejected in direct run_queue, CLI run-queue, and corrupted resume_run before side effects
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "target"
            _init_two_module_repo(repo)
            cfg_path = root / "noxx.toml"
            cfg_path.write_text(
                f'[github]\nfork_repo = "org/fork"\nissue_repo = "org/fork"\nmax_issues = 3\n'
                f'[paths]\ntarget_repo_dir = "{repo}"\nruntime_dir = "{root / "rt"}"\n'
                f'[sandbox]\nrequire_os_sandbox = false\n',
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            store = CheckpointStore(cfg.state_db_path)
            pipe = IssuePipeline(
                config=cfg,
                store=store,
                logger=RunLogger(cfg.logs_dir, "r-dup-direct"),
                github=_ConfigurableGitHub(issues=[i1, i3]),
                tirion=_RecordingTaxTirion(),
                sonar=_OkSonar(),
            )
            with self.assertRaises(ValueError):
                pipe.run_queue("r-dup-direct", [i1, i1, i3])
            self.assertIsNone(store.latest_run_id())
            self.assertEqual(store.list_checkpoints("r-dup-direct"), [])

            # CLI duplicate submission rejected fail-closed
            with patch("noxx.cli.GhCliClient", return_value=_ConfigurableGitHub(issues=[i1, i1])):
                with self.assertRaises(ValueError):
                    cli.main(["run-queue", "--config", str(cfg_path), "--run-id", "r-dup-cli"])
            self.assertIsNone(store.latest_run_id())

            # Resumed queue detects duplicate incomplete issue IDs
            with patch.object(store, "list_incomplete_issues", return_value=[
                IssueCheckpoint(run_id="r-res", issue_number=1, issue_title="A", issue_url=""),
                IssueCheckpoint(run_id="r-res", issue_number=1, issue_title="A", issue_url=""),
            ]):
                with self.assertRaises(ValueError):
                    pipe.resume_run("r-res")

        # 2. GitHub PR pagination (>100 PRs), bounded truncation error, and deterministic issue ordering
        import json

        gh_cli = GhCliClient(issue_repo="org/repo", fork_repo="org/repo")
        page1 = [
            {
                "number": n,
                "html_url": f"https://g/{n}",
                "title": f"Unrelated #{n}",
                "body": "",
                "state": "closed",
                "draft": False,
                "head": {"ref": f"other-{n}", "sha": "f" * 40},
                "base": {"ref": "main"},
            }
            for n in range(1, 101)
        ]
        page2 = [
            {
                "number": 150,
                "html_url": "https://github.com/org/repo/pull/150",
                "title": "Fix #1",
                "body": _verified_pr_body(1),
                "state": "open",
                "draft": True,
                "head": {"ref": "noxx/issue-1-verified-fix", "sha": "a" * 40},
                "base": {"ref": "main"},
            }
        ]
        with patch.object(gh_cli, "_run_gh", side_effect=[json.dumps(page1), json.dumps(page2)]):
            prs = gh_cli.find_prs_for_issue(issue_number=1, base_branch="main")
        self.assertEqual([p.number for p in prs], [1, 150])

        full_page = [dict(page1[0], number=k) for k in range(1, 101)]
        with patch.object(gh_cli, "_run_gh", return_value=json.dumps(full_page)):
            with self.assertRaises(RuntimeError) as trunc_err:
                gh_cli.find_prs_for_issue(issue_number=1, base_branch="main")
            self.assertIn("refusing silent truncation", str(trunc_err.exception))

        # list_issues skips PRs and sorts ascending deterministically across unsorted pages
        unsorted_items = [
            {"number": 9, "title": "PR item", "pull_request": {"url": "..."}},
            {"number": 3, "title": "Third", "body": "", "html_url": "https://g/i/3", "labels": [{"name": "bug"}]},
            {"number": 1, "title": "First", "body": "", "html_url": "https://g/i/1", "labels": [{"name": "bug"}]},
        ]
        with patch.object(gh_cli, "_run_gh", return_value=json.dumps(unsorted_items)):
            listed_a = gh_cli.list_issues(label="bug", limit=5)
        with patch.object(gh_cli, "_run_gh", return_value=json.dumps(unsorted_items)):
            listed_b = gh_cli.list_issues(label="bug", limit=5)
        self.assertEqual([x.number for x in listed_a], [1, 3])
        self.assertEqual(listed_a, listed_b)

        # 3. stage_cli evaluates existing PR BEFORE creating/cloning worktree
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "target"
            _init_two_module_repo(repo)
            rt = root / "rt"
            cfg_path = root / "noxx.toml"
            cfg_path.write_text(
                f'[github]\nfork_repo = "org/fork"\nissue_repo = "org/fork"\n'
                f'[paths]\ntarget_repo_dir = "{repo}"\nruntime_dir = "{rt}"\n'
                f'[sandbox]\nrequire_os_sandbox = false\n'
                f'[sonarqube]\nenabled = true\nhost_url = "https://sonarqube.us"\nproject_key = "proj-key"\n',
                encoding="utf-8",
            )
            verified_pr2 = ExistingPullRequest(
                number=2,
                url="https://github.com/org/fork/pull/2",
                title="[Noxx Draft] Fix #1",
                body=_verified_pr_body(1),
                state="OPEN",
                is_draft=True,
                head_branch="noxx/issue-1-verified-fix",
                base_branch="main",
                head_sha="a" * 40,
            )
            gh = _ConfigurableGitHub(issues=[i1], prs=[verified_pr2])
            _seed_verified_pr_provenance(CheckpointStore(rt / "state.db"), issue=i1, pr=verified_pr2)
            out = stage_cli.execute_stage(
                stage="triage",
                payload={"issueNumber": 1, "configPath": str(cfg_path), "runId": "r-stage-preflight"},
                github=gh,
                tirion=_RecordingTaxTirion(),
                sonar=_OkSonar(),
            )
            self.assertTrue(out["existing_verified_pr"])
            self.assertFalse((rt / "worktrees" / "issue-1").exists())

            # Persisted checkpoint mismatch on analysisId forces manual_review_required
            store_p = CheckpointStore(rt / "state.db")
            store_p.save_checkpoint(
                IssueCheckpoint(
                    run_id="r-old",
                    issue_number=1,
                    issue_title="Fix #1",
                    issue_url="",
                    baseline_commit="b" * 40,
                    verification={"sonar_analysis_id": "different-stored-aid", "diff_fingerprint": "d" * 64},
                )
            )
            from noxx.github_client import evaluate_existing_issue_prs

            cfg_loaded = load_config(cfg_path)
            dec_mismatch = evaluate_existing_issue_prs(
                gh,
                issue_number=1,
                base_branch="main",
                sonar=_OkSonar(),
                sonarqube_config=cfg_loaded.sonarqube,
                store=store_p,
            )
            self.assertEqual(dec_mismatch.status, "manual_review_required")
            self.assertIn("contradicts persisted", dec_mismatch.reason)


class Phase1225AdversarialTests(unittest.TestCase):
    """Comprehensive Phase 12.2.5 adversarial tests for PR provenance, test integrity, and Low fixes."""

    @staticmethod
    def _build_cfg(tmp_root: Path, repo_dir: Path, *, max_issues: int = 2) -> NoxxConfig:
        return NoxxConfig(
            github=GitHubConfig(
                fork_repo="org/fork",
                issue_repo="org/fork",
                base_branch="main",
                max_issues=max_issues,
            ),
            paths=PathsConfig(target_repo_dir=repo_dir, runtime_dir=tmp_root / "rt"),
            omega=OmegaConfig(enabled=False),
            tirion=TirionConfig(max_repair_attempts=1),
            sandbox=SandboxConfig(require_os_sandbox=False),
            verification=VerificationConfig(
                existing_test_command=[sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
                reproducer_command=REPRO_RUNNER_CMD,
                issue_test_commands={3: [sys.executable, "-m", "unittest", "tests.test_tax", "-v"]},
            ),
            sonarqube=SonarQubeConfig(enabled=True, host_url="https://sonarqube.us", project_key="proj-key"),
        )

    @staticmethod
    def _issue_1() -> GitHubIssue:
        return GitHubIssue(
            number=1,
            title="Fix incorrect discount percentage calculation",
            body="```python\nfrom src.calculator import calculate_discount\nassert calculate_discount(100, 20) == 80.0\n```",
            url="https://github.com/org/fork/issues/1",
            labels=("bug",),
        )

    @staticmethod
    def _issue_3() -> GitHubIssue:
        return GitHubIssue(
            number=3,
            title="Fix flat tax calculation in calculate_total_with_tax",
            body=(
                "```python\nimport unittest\nfrom src.tax import calculate_total_with_tax\n"
                "class ReproTax(unittest.TestCase):\n"
                "    def test_tax(self):\n"
                "        self.assertAlmostEqual(calculate_total_with_tax(200.0, 10.0), 220.0)\n```"
            ),
            url="https://github.com/org/fork/issues/3",
            labels=("bug",),
        )

    def test_pr_provenance_rejects_all_10_replay_and_substitution_vectors_and_preserves_genuine(self) -> None:
        from noxx.github_client import evaluate_existing_issue_prs

        i1 = self._issue_1()
        genuine_pr = ExistingPullRequest(
            number=2,
            url="https://github.com/org/fork/pull/2",
            title="[Noxx Draft] Fix #1",
            body=_verified_pr_body(1),
            state="OPEN",
            is_draft=True,
            head_branch="noxx/issue-1-verified-fix",
            base_branch="main",
            head_sha="a" * 40,
        )

        # Positive control: genuine matching checkpoint + durable journal + Sonar OK -> verified_existing_pr
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "target"
            _init_two_module_repo(repo)
            cfg = self._build_cfg(root, repo, max_issues=1)
            store = CheckpointStore(cfg.state_db_path)
            _seed_verified_pr_provenance(store, issue=i1, pr=genuine_pr)
            gh = _ConfigurableGitHub(issues=[i1], prs=[genuine_pr])
            dec = evaluate_existing_issue_prs(
                gh,
                issue_number=1,
                base_branch="main",
                expected_fork_repo="org/fork",
                sonar=_OkSonar(),
                sonarqube_config=cfg.sonarqube,
                store=store,
            )
            self.assertEqual(dec.status, "verified_existing_pr")

        # 1. PR with complete-looking body metadata + live OK Sonar BUT no local checkpoint -> manual_review_required
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "target"
            _init_two_module_repo(repo)
            cfg = self._build_cfg(root, repo, max_issues=1)
            store = CheckpointStore(cfg.state_db_path)
            dec1 = evaluate_existing_issue_prs(
                _ConfigurableGitHub(issues=[i1], prs=[genuine_pr]),
                issue_number=1,
                base_branch="main",
                expected_fork_repo="org/fork",
                sonar=_OkSonar(),
                sonarqube_config=cfg.sonarqube,
                store=store,
            )
            self.assertEqual(dec1.status, "manual_review_required")
            self.assertIn("No durable local checkpoint provenance", dec1.reason)

        # Helper to run adversarial mutated scenarios with fresh seeded stores
        def _run_case(
            *,
            pr: ExistingPullRequest = genuine_pr,
            seed: bool = True,
            seed_commit: str | None = None,
            include_journal: bool = True,
            sonar_obj: object | None = None,
            expected_repo: str = "org/fork",
            extra_cp: IssueCheckpoint | None = None,
        ) -> str:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo = root / "target"
                _init_two_module_repo(repo)
                cfg = self._build_cfg(root, repo, max_issues=1)
                store = CheckpointStore(cfg.state_db_path)
                if seed:
                    _seed_verified_pr_provenance(
                        store,
                        issue=i1,
                        pr=genuine_pr,
                        commit_sha=seed_commit,
                        include_journal=include_journal,
                    )
                if extra_cp is not None:
                    store.save_checkpoint(extra_cp)
                dec_case = evaluate_existing_issue_prs(
                    _ConfigurableGitHub(issues=[i1], prs=[pr]),
                    issue_number=1,
                    base_branch="main",
                    expected_fork_repo=expected_repo,
                    sonar=sonar_obj or _OkSonar(),
                    sonarqube_config=cfg.sonarqube,
                    store=store,
                )
                return dec_case.status

        # 2. PR with valid-looking provenance + local checkpoint BUT wrong GitHub head SHA
        pr_wrong_head = ExistingPullRequest(**{**genuine_pr.__dict__, "head_sha": "f" * 40})
        self.assertEqual(_run_case(pr=pr_wrong_head), "manual_review_required")

        # 3. PR whose head was changed after initial verification AND body Commit: rewritten to new head SHA
        pr_head_changed = ExistingPullRequest(
            **{
                **genuine_pr.__dict__,
                "head_sha": "9" * 40,
                "body": _verified_pr_body(1, commit_sha="9" * 40),
            }
        )
        self.assertEqual(_run_case(pr=pr_head_changed), "manual_review_required")

        # 4. PR with a replayed analysisId from another commit (via Sonar revision metadata mismatch AND via persisted mismatch)
        class _WrongRevisionSonar(_OkSonar):
            def fetch_quality_gate_by_analysis_id(self, **kwargs):
                res = super().fetch_quality_gate_by_analysis_id(**kwargs)
                return SonarResult(**{**res.__dict__, "revision": "1" * 40})

        self.assertEqual(_run_case(sonar_obj=_WrongRevisionSonar()), "manual_review_required")
        pr_replay_aid = ExistingPullRequest(
            **{**genuine_pr.__dict__, "body": _verified_pr_body(1, analysis_id="aid-tax-1234", ce_task_id="ce-tax-1234")}
        )
        self.assertEqual(_run_case(pr=pr_replay_aid), "manual_review_required")

        # 5. PR with correct project but wrong Sonar server (both body and Sonar return)
        pr_wrong_srv = ExistingPullRequest(
            **{**genuine_pr.__dict__, "body": _verified_pr_body(1, server_url="https://sonarcloud.io")}
        )
        self.assertEqual(_run_case(pr=pr_wrong_srv), "manual_review_required")

        # 6. PR with correct Quality Gate OK but wrong project (body / CE componentKey)
        pr_wrong_proj = ExistingPullRequest(
            **{**genuine_pr.__dict__, "body": _verified_pr_body(1, project_key="evil/proj")}
        )
        self.assertEqual(_run_case(pr=pr_wrong_proj), "manual_review_required")

        # 7. PR with missing or mismatched CE task evidence
        body_no_ce = "\n".join(ln.replace(", ceTaskId=`ce-task-verified-1`", "") for ln in genuine_pr.body.splitlines())
        self.assertEqual(
            _run_case(pr=ExistingPullRequest(**{**genuine_pr.__dict__, "body": body_no_ce})),
            "manual_review_required",
        )
        pr_bad_ce = ExistingPullRequest(
            **{**genuine_pr.__dict__, "body": _verified_pr_body(1, ce_task_id="ce-wrong-999")}
        )
        self.assertEqual(_run_case(pr=pr_bad_ce), "manual_review_required")

        # 8. PR with missing side-effect journal record (checkpoint present, create_draft_pr journal absent)
        self.assertEqual(_run_case(include_journal=False), "manual_review_required")

        # 9. PR with journal commit_sha differing from GitHub head_sha
        self.assertEqual(_run_case(seed_commit="e" * 40), "manual_review_required")

        # 10. PR with duplicate / contradictory provenance fields (in PR body AND conflicting store checkpoints)
        pr_dup_body = ExistingPullRequest(
            **{**genuine_pr.__dict__, "body": genuine_pr.body + f"\nCommit: `{'8' * 40}`\n"}
        )
        self.assertEqual(_run_case(pr=pr_dup_body), "manual_review_required")
        conflicting_cp = IssueCheckpoint(
            run_id="run-conflict",
            issue_number=1,
            issue_title="Conflict",
            issue_url="",
            stage=Stage.DONE,
            outcome=Outcome.REPRODUCED_AND_FIXED,
            draft_pr_url="https://github.com/org/fork/pull/99",
            verification={"sonar_analysis_id": "73d3a37b-fcea-4b89-8479-6e7cbf6c8541"},
        )
        self.assertEqual(_run_case(extra_cp=conflicting_cp), "manual_review_required")

        # Also reject wrong fork repository identity
        self.assertEqual(_run_case(expected_repo="other/repo"), "manual_review_required")

    def test_pipeline_publication_round_trip_satisfies_strict_pr_preflight(self) -> None:
        from noxx.github_client import evaluate_existing_issue_prs

        i3 = self._issue_3()
        # GitHub's PR head is whatever commit actually reached the remote branch (never a fabricated SHA).
        rt_transport = InMemoryPushTransport()

        class _RoundTripGitHub(_ConfigurableGitHub):
            def create_draft_pr(self, *, head_branch: str, base_branch: str, title: str, body: str) -> str:
                url = f"https://github.com/org/fork/pull/{10 + len(self.created_prs)}"
                self.created_prs.append(
                    {"head": head_branch, "base": base_branch, "title": title, "body": body, "url": url}
                )
                self.prs.append(
                    ExistingPullRequest(
                        number=10 + len(self.created_prs) - 1,
                        url=url,
                        title=title,
                        body=body,
                        state="OPEN",
                        is_draft=True,
                        head_branch=head_branch,
                        base_branch=base_branch,
                        head_sha=rt_transport.branches[head_branch],
                    )
                )
                return url

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "target"
            _init_two_module_repo(repo)
            cfg = self._build_cfg(root, repo, max_issues=1)
            gh = _RoundTripGitHub(issues=[i3])
            tir = _RecordingTaxTirion(actually_fix=True)
            store = CheckpointStore(cfg.state_db_path)
            _ok_sonar = _OkSonar()
            pipe = IssuePipeline(
                config=cfg,
                store=store,
                logger=RunLogger(cfg.logs_dir, "run-rt-pub"),
                github=gh,
                tirion=tir,
                sonar=_ok_sonar,
                push_transport=rt_transport,
            )
            cp = pipe.run_queue("run-rt-pub", [i3])[0]
            self.assertEqual(cp.outcome, Outcome.REPRODUCED_AND_FIXED)
            dec = evaluate_existing_issue_prs(
                gh,
                issue_number=3,
                base_branch="main",
                expected_fork_repo="org/fork",
                sonar=_ok_sonar,
                sonarqube_config=cfg.sonarqube,
                store=store,
            )
            self.assertEqual(dec.status, "verified_existing_pr", msg=dec.reason)

    def test_test_integrity_detects_deletion_skip_swap_collection_errors_and_regressions(self) -> None:
        from noxx.roles.reproduce import ReproduceRole
        from noxx.roles.verify import assess_suite_comparability_with_evidence
        from noxx.sandbox import SandboxResult

        i3 = self._issue_3()

        def _make_baseline_repro(tmp_root: Path, repo_dir: Path) -> tuple[NoxxConfig, ReproducerGuard, SandboxRunner, Any]:
            _init_two_module_repo(repo_dir)
            cfg = self._build_cfg(tmp_root, repo_dir, max_issues=1)
            guard = ReproducerGuard(cfg.reproducers_dir)
            sb = SandboxRunner(cfg.sandbox_home_dir, require_os_sandbox=False)
            baseline_sha = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
            ).stdout.strip()
            triage = TriageRoleTestsHelper.actionable_triage(i3)
            repro = ReproduceRole(
                guard=guard,
                sandbox=sb,
                verification_config=cfg.verification,
            ).run(i3, triage, worktree_dir=repo_dir, baseline_commit=baseline_sha)
            assert repro is not None and repro.baseline_failed
            return cfg, guard, sb, repro

        # 1. Unrelated previously passing test is deleted -> fails verification
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, guard, sb, repro = _make_baseline_repro(root, root / "repo")
            repo = root / "repo"
            (repo / "src" / "tax.py").write_text(
                "def calculate_total_with_tax(subtotal: float, tax_rate: float) -> float:\n"
                "    return round(subtotal * (1.0 + tax_rate / 100.0), 2)\n",
                encoding="utf-8",
            )
            # Delete test_calculator.py entirely
            (repo / "tests" / "test_calculator.py").unlink()
            res_del = VerifyRole(config=cfg, guard=guard, sandbox=sb, sonar=_OkSonar()).run(
                repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3
            )
            self.assertFalse(res_del.verified)
            self.assertFalse(res_del.existing_tests_passed)
            self.assertTrue(len(res_del.removed_tests) > 0)

        # 2. Unrelated previously passing test is newly skipped -> fails verification
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, guard, sb, repro = _make_baseline_repro(root, root / "repo")
            repo = root / "repo"
            (repo / "src" / "tax.py").write_text(
                "def calculate_total_with_tax(subtotal: float, tax_rate: float) -> float:\n"
                "    return round(subtotal * (1.0 + tax_rate / 100.0), 2)\n",
                encoding="utf-8",
            )
            (repo / "tests" / "test_calculator.py").write_text(
                "import unittest\nfrom src.calculator import calculate_discount\n\n"
                "class CalculatorTests(unittest.TestCase):\n"
                "    @unittest.skip('temporarily disabled')\n"
                "    def test_normal_discount(self) -> None:\n"
                "        self.assertAlmostEqual(calculate_discount(100, 20), 80.0)\n"
                "    def test_full_discount(self) -> None:\n"
                "        self.assertAlmostEqual(calculate_discount(100, 100), 0.0)\n",
                encoding="utf-8",
            )
            res_skip = VerifyRole(config=cfg, guard=guard, sandbox=sb, sonar=_OkSonar()).run(
                repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3
            )
            self.assertFalse(res_skip.verified)
            self.assertFalse(res_skip.existing_tests_passed)
            self.assertTrue(len(res_skip.newly_skipped_tests) > 0)

        # 3 & 4. Test discovery decreases AND 1-for-1 replacement preserving count=4 -> both fail verification
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, guard, sb, repro = _make_baseline_repro(root, root / "repo")
            repo = root / "repo"
            (repo / "src" / "tax.py").write_text(
                "def calculate_total_with_tax(subtotal: float, tax_rate: float) -> float:\n"
                "    return round(subtotal * (1.0 + tax_rate / 100.0), 2)\n",
                encoding="utf-8",
            )
            # Replace test_calculator.py with two unrelated dummy tests (count remains 4 total!)
            (repo / "tests" / "test_calculator.py").write_text(
                "import unittest\n\n"
                "class CalculatorTests(unittest.TestCase):\n"
                "    def test_dummy_alpha(self) -> None:\n"
                "        self.assertTrue(True)\n"
                "    def test_dummy_beta(self) -> None:\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            res_swap = VerifyRole(config=cfg, guard=guard, sandbox=sb, sonar=_OkSonar()).run(
                repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3
            )
            self.assertFalse(res_swap.verified)
            self.assertFalse(res_swap.existing_tests_passed)
            self.assertEqual(res_swap.baseline_tests_executed, 4)
            self.assertEqual(res_swap.post_patch_tests_executed, 4)
            self.assertEqual(len(res_swap.removed_tests), 2)

            # Decreased discovery (remove 1 test method, count 4 -> 3)
            (repo / "tests" / "test_calculator.py").write_text(
                "import unittest\nfrom src.calculator import calculate_discount\n\n"
                "class CalculatorTests(unittest.TestCase):\n"
                "    def test_normal_discount(self) -> None:\n"
                "        self.assertAlmostEqual(calculate_discount(100, 20), 80.0)\n",
                encoding="utf-8",
            )
            res_drop = VerifyRole(config=cfg, guard=guard, sandbox=sb, sonar=_OkSonar()).run(
                repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3
            )
            self.assertFalse(res_drop.verified)
            self.assertFalse(res_drop.existing_tests_passed)
            self.assertEqual(res_drop.post_patch_tests_executed, 3)

        # 5. Collection error fails verification
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, guard, sb, repro = _make_baseline_repro(root, root / "repo")
            repo = root / "repo"
            (repo / "src" / "tax.py").write_text(
                "def calculate_total_with_tax(subtotal: float, tax_rate: float) -> float:\n"
                "    return round(subtotal * (1.0 + tax_rate / 100.0), 2)\n",
                encoding="utf-8",
            )
            (repo / "tests" / "test_broken_import.py").write_text(
                "import nonexistent_module_xyz\n", encoding="utf-8"
            )
            res_col = VerifyRole(config=cfg, guard=guard, sandbox=sb, sonar=_OkSonar()).run(
                repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3
            )
            self.assertFalse(res_col.verified)
            self.assertFalse(res_col.existing_tests_passed)

        # 6 & 7. Zero tests & partial crash fail comparability directly
        ok_z, _, err_z, _ = assess_suite_comparability_with_evidence(
            SandboxResult(command=["pytest", "-v"], returncode=5, stdout="collected 0 items\n=== no tests ran ===", stderr=""),
            command=["pytest", "-v"],
        )
        self.assertFalse(ok_z)
        self.assertIn("zero tests", err_z.lower())

        ok_partial_cnt, _, err_partial_cnt, _ = assess_suite_comparability_with_evidence(
            SandboxResult(
                command=["unittest", "-v"],
                returncode=0,
                stdout="test_a (m.C.test_a) ... ok\nRan 2 tests in 0.01s\n\nOK",
                stderr="",
            ),
            command=["unittest", "-v"],
            require_inventory=True,
        )
        self.assertFalse(ok_partial_cnt)
        self.assertIn("incomplete execution", err_partial_cnt.lower())

        ok_partial_crash, _, err_partial_crash, _ = assess_suite_comparability_with_evidence(
            SandboxResult(
                command=["unittest", "-v"],
                returncode=1,
                stdout="test_a (m.C.test_a) ... ok\n",
                stderr="",
            ),
            command=["unittest", "-v"],
            require_inventory=True,
        )
        self.assertFalse(ok_partial_crash)
        self.assertIn("crashed or failed", err_partial_crash.lower())

        # Also reject non-verbose runner lacking per-test inventory when inventory is required
        ok_no_inv, _, err_no_inv, _ = assess_suite_comparability_with_evidence(
            SandboxResult(
                command=[sys.executable, "-m", "unittest", "discover", "-q"],
                returncode=0,
                stdout="Ran 4 tests in 0.01s\n\nOK",
                stderr="",
            ),
            command=[sys.executable, "-m", "unittest", "discover", "-q"],
            require_inventory=True,
        )
        self.assertFalse(ok_no_inv)
        self.assertIn("per-test inventory", err_no_inv.lower())

        # 8. Baseline and post-patch commands differ -> fails verification
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg, guard, sb, repro = _make_baseline_repro(root, root / "repo")
            repo = root / "repo"
            (repo / "src" / "tax.py").write_text(
                "def calculate_total_with_tax(subtotal: float, tax_rate: float) -> float:\n"
                "    return round(subtotal * (1.0 + tax_rate / 100.0), 2)\n",
                encoding="utf-8",
            )
            cfg_changed = NoxxConfig(**{**cfg.__dict__})
            cfg_changed.verification = VerificationConfig(
                existing_test_command=[sys.executable, "-m", "unittest", "tests.test_tax", "-v"],
                reproducer_command=REPRO_RUNNER_CMD,
                issue_test_commands={3: [sys.executable, "-m", "unittest", "tests.test_tax", "-v"]},
            )
            # Force full_suite_diag_cmd to differ while full_suite_diag_cmd != relevant_cmd
            repro.baseline_full_suite_command = [sys.executable, "-m", "unittest", "discover", "-s", "other", "-v"]
            res_cmd = VerifyRole(config=cfg, guard=guard, sandbox=sb, sonar=_OkSonar()).run(
                repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3
            )
            self.assertFalse(res_cmd.verified)
            self.assertFalse(res_cmd.existing_tests_passed)

        # 9 & 10. Unchanged baseline failures PASS, while fixing target issue #3 + regressing another passing test FAILS
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            _init_two_module_repo(repo)
            # Add a previously passing calculator test alongside the two baseline failing ones
            (repo / "tests" / "test_calculator.py").write_text(
                "import unittest\nfrom src.calculator import calculate_discount\n\n"
                "class CalculatorTests(unittest.TestCase):\n"
                "    def test_normal_discount(self) -> None:\n"
                "        self.assertAlmostEqual(calculate_discount(100, 20), 80.0)\n"
                "    def test_full_discount(self) -> None:\n"
                "        self.assertAlmostEqual(calculate_discount(100, 100), 0.0)\n"
                "    def test_zero_discount_passes_on_baseline(self) -> None:\n"
                "        self.assertAlmostEqual(calculate_discount(100, 0), 100.0)\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "add zero discount test"], cwd=repo, check=True, capture_output=True)
            cfg = self._build_cfg(root, repo, max_issues=1)
            guard = ReproducerGuard(cfg.reproducers_dir)
            sb = SandboxRunner(cfg.sandbox_home_dir, require_os_sandbox=False)
            baseline_sha = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
            ).stdout.strip()
            repro = ReproduceRole(
                guard=guard,
                sandbox=sb,
                verification_config=cfg.verification,
            ).run(i3, TriageRoleTestsHelper.actionable_triage(i3), worktree_dir=repo, baseline_commit=baseline_sha)
            assert repro is not None and repro.baseline_failed

            # Fix tax.py cleanly -> baseline failures in calculator remain unchanged -> MUST PASS
            (repo / "src" / "tax.py").write_text(
                "def calculate_total_with_tax(subtotal: float, tax_rate: float) -> float:\n"
                "    return round(subtotal * (1.0 + tax_rate / 100.0), 2)\n",
                encoding="utf-8",
            )
            res_ok = VerifyRole(config=cfg, guard=guard, sandbox=sb, sonar=_OkSonar()).run(
                repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3
            )
            self.assertTrue(res_ok.verified, msg=str(res_ok.failure_reasons))
            self.assertEqual(len(res_ok.unchanged_baseline_failures), 2)
            self.assertEqual(res_ok.newly_introduced_failures, [])

            # Now break test_zero_discount_passes_on_baseline while keeping tax.py fixed -> MUST FAIL!
            (repo / "src" / "calculator.py").write_text(
                "def calculate_discount(price: float, percentage: float) -> float:\n"
                "    return price - 1.0\n",
                encoding="utf-8",
            )
            res_reg = VerifyRole(config=cfg, guard=guard, sandbox=sb, sonar=_OkSonar()).run(
                repro, worktree_dir=repo, branch_name="noxx/issue-3", issue_number=3
            )
            self.assertFalse(res_reg.verified)
            self.assertFalse(res_reg.existing_tests_passed)
            self.assertTrue(res_reg.relevant_tests_passed)
            self.assertIn("test_zero_discount_passes_on_baseline", " ".join(res_reg.newly_introduced_failures))

    def test_low_fixes_cross_page_dedup_failure_kind_preservation_and_cmd_validation(self) -> None:
        import json
        from noxx.github_client import GhCliClient
        from noxx.omega_runtime import OmegaTerminalIssueError

        # A. Cross-page list_issues deduplicates identical repeats cleanly & rejects conflicting duplicates
        gh_cli = GhCliClient(issue_repo="org/repo", fork_repo="org/repo")
        page1 = [{"number": 1, "title": "First", "body": "a", "html_url": "https://g/1", "labels": [{"name": "bug"}]}] * 100
        page2_dup = [{"number": 1, "title": "First", "body": "a", "html_url": "https://g/1", "labels": [{"name": "bug"}]},
                     {"number": 2, "title": "Second", "body": "b", "html_url": "https://g/2", "labels": [{"name": "bug"}]}]
        with patch.object(gh_cli, "_run_gh", side_effect=[json.dumps(page1), json.dumps(page2_dup)]):
            deduped = gh_cli.list_issues(label="bug", limit=5)
        self.assertEqual([i.number for i in deduped], [1, 2])

        page2_conflict = [{"number": 1, "title": "Tampered Title", "body": "a", "html_url": "https://g/1", "labels": [{"name": "bug"}]}]
        with patch.object(gh_cli, "_run_gh", side_effect=[json.dumps(page1), json.dumps(page2_conflict)]):
            with self.assertRaises(RuntimeError) as conf_err:
                gh_cli.list_issues(label="bug", limit=5)
            self.assertIn("Conflicting duplicate GitHub issue", str(conf_err.exception))

        # C. manual_review_required failure_kind preserved across Omega stage_cli -> pipeline._run_issue_sequence
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "target"
            _init_two_module_repo(repo)
            cfg = self._build_cfg(root, repo, max_issues=1)
            store = CheckpointStore(cfg.state_db_path)
            i1 = self._issue_1()
            store.start_run("run-preserve-kind")
            store.save_checkpoint(
                IssueCheckpoint(
                    run_id="run-preserve-kind",
                    issue_number=1,
                    issue_title=i1.title,
                    issue_url=i1.url,
                    stage=Stage.FAILED,
                    failure_kind="manual_review_required",
                    error="PR #2 manual review",
                )
            )
            pipe = IssuePipeline(
                config=cfg,
                store=store,
                logger=RunLogger(cfg.logs_dir, "run-preserve-kind"),
                github=_ConfigurableGitHub(issues=[i1]),
                tirion=_RecordingTaxTirion(),
                sonar=_OkSonar(),
            )
            with patch.object(pipe, "process_issue", side_effect=OmegaTerminalIssueError("PR #2 manual review")):
                res = pipe._run_issue_sequence("run-preserve-kind", [i1])
            self.assertEqual(res[0].stage, Stage.FAILED)
            self.assertEqual(res[0].failure_kind, "manual_review_required")

        # D. Trivial inline python -c variants (raise SystemExit(0), print('ok'), quit(0), SyntaxError) rejected
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "target"
            _init_two_module_repo(repo)
            for trivial_c in ("raise SystemExit(0)", "print('ok')", "quit(0)", "# comment", "def broken(:"):
                cfg_p = root / "noxx.toml"
                cfg_p.write_text(
                    f'[github]\nfork_repo = "org/fork"\nissue_repo = "org/fork"\n'
                    f'[paths]\ntarget_repo_dir = "{repo}"\nruntime_dir = "{root / "rt"}"\n'
                    f'[verification.issue_test_commands]\n3 = ["python3", "-c", {trivial_c!r}]\n',
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError, msg=trivial_c):
                    load_config(cfg_p)


class TriageRoleTestsHelper:
    @staticmethod
    def actionable_triage(issue: GitHubIssue):
        from noxx.models import TriageResult

        return TriageResult(actionable=True, summary=issue.title, suspected_files=["src/tax.py"])


if __name__ == "__main__":
    unittest.main()
