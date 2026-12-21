from __future__ import annotations

import json
import os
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
from noxx.git_ops import GitPushTransport
from noxx.logging_utils import RunLogger
from noxx.models import GitHubIssue, Outcome, ReproducerArtifact, SonarResult, Stage, TriageResult
from noxx.pipeline import IssuePipeline
from noxx.reproducer_guard import ReproducerGuard, is_outside_directory
from noxx.roles.repair import RepairRole
from noxx.roles.reproduce import ReproduceRole, capture_baseline_suite_evidence
from noxx.roles.verify import VerifyRole
from noxx.sandbox import SandboxRunner
from noxx.stage_cli import execute_stage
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


def _create_target_fork(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "slug.py").write_text(
        "def slugify(text: str) -> str:\n"
        "    return text.lower().replace(' ', '-')\n",
        encoding="utf-8",
    )
    (repo_dir / "test_slug.py").write_text(
        "import unittest\n"
        "from slug import slugify\n\n"
        "class SlugTests(unittest.TestCase):\n"
        "    def test_basic(self):\n"
        "        self.assertEqual(slugify('Hello World'), 'hello-world')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=repo_dir, check=True)
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_dir, check=True, capture_output=True)


class _FakeGitHub:
    def __init__(self, issues: dict[int, GitHubIssue] | None = None) -> None:
        self.issues = issues or {}
        self.draft_prs: list[dict[str, str]] = []

    def list_issues(self, *, label: str, limit: int) -> list[GitHubIssue]:  # noqa: ARG002
        return list(self.issues.values())

    def get_issue(self, issue_number: int) -> GitHubIssue:
        return self.issues[issue_number]

    def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None:  # noqa: ARG002
        return None

    def create_draft_pr(self, *, head_branch: str, base_branch: str, title: str, body: str) -> str:
        self.draft_prs.append(
            {"head": head_branch, "base": base_branch, "title": title, "body": body}
        )
        return "https://github.com/org/fork/pull/42"


class _FeedbackDrivenTirion:
    """Fails SonarQube on attempt 1, receives SonarQube feedback, and fixes cleanly on attempt 2."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def run_repair(self, *, worktree_dir: Path, prompt: str, attempt: int) -> TirionRunResult:
        self.prompts.append(prompt)
        if attempt == 1:
            (worktree_dir / "slug.py").write_text(
                "def slugify(text: str) -> str:\n"
                "    # SONAR_SMELL: redundant branch\n"
                "    return ' '.join(text.strip().split()).lower().replace(' ', '-')\n",
                encoding="utf-8",
            )
        else:
            (worktree_dir / "slug.py").write_text(
                "def slugify(text: str) -> str:\n"
                "    return '-'.join(text.strip().lower().split())\n",
                encoding="utf-8",
            )
        return TirionRunResult(
            exit_code=0,
            outcome="success",
            final_text=f"patched on attempt {attempt}",
            session_id=f"tirion-sess-{attempt}",
        )


class _CodeInspectingSonar:
    def check_quality_gate(self, *, worktree_dir: Path, branch_name: str) -> SonarResult:  # noqa: ARG002
        from noxx.git_ops import head_commit

        content = (worktree_dir / "slug.py").read_text(encoding="utf-8")
        if "SONAR_SMELL" in content:
            return SonarResult(
                executed=True,
                passed=False,
                status="ERROR",
                details="python:S1234 remove SONAR_SMELL marker",
            )
        return SonarResult(
            executed=True,
            passed=True,
            status="OK",
            sonar_status="OK",
            details="Quality gate OK",
            analysis_id="aid-slug-123",
            ce_task_id="ce-slug-123",
            project_key="slug-proj",
            server_url="https://sonarcloud.io",
            revision=head_commit(worktree_dir),
        )


class _AlwaysFailingSonar:
    def check_quality_gate(self, *, worktree_dir: Path, branch_name: str) -> SonarResult:  # noqa: ARG002
        return SonarResult(
            executed=True,
            passed=False,
            status="ERROR",
            details="New code coverage below 80%",
        )


class _FakeOmegaThreads:
    def __init__(self) -> None:
        self.created: list[dict[str, object]] = []

    def create(self, payload: dict[str, object], **kwargs: object) -> dict[str, str]:
        tid = str(kwargs.get("thread_id") or f"omega-thread-{len(self.created) + 1}")
        self.created.append({"payload": payload, "thread_id": tid})
        return {"id": tid}


class _FakeOmegaRuns:
    def __init__(
        self,
        gh: _FakeGitHub,
        tirion: _FeedbackDrivenTirion,
        sonar: _CodeInspectingSonar,
        target_repo: Path | None = None,
    ) -> None:
        self.gh = gh
        self.tirion = tirion
        self.sonar = sonar
        self.target_repo = target_repo

    def wait(self, payload: dict[str, object], *, thread_id: str, **kwargs: object) -> dict[str, object]:
        del kwargs
        inp = dict(payload["input"])  # type: ignore[arg-type]
        triage_out = execute_stage(stage="triage", payload=inp, github=self.gh, tirion=self.tirion, sonar=self.sonar)
        if not triage_out.get("actionable"):
            return {"id": "omega-run-1", "thread_id": thread_id, "status": "succeeded", "output": triage_out}
        repro_out = execute_stage(stage="reproduce", payload=inp, github=self.gh, tirion=self.tirion, sonar=self.sonar)
        if not repro_out.get("baseline_failed"):
            return {"id": "omega-run-1", "thread_id": thread_id, "status": "succeeded", "output": repro_out}
        execute_stage(stage="repair", payload=inp, github=self.gh, tirion=self.tirion, sonar=self.sonar)
        # Real hardened git transport against the local bare remote (no push hook bypass).
        transport = (
            GitPushTransport(target_repo_dir=self.target_repo) if self.target_repo is not None else None
        )
        verify_out = execute_stage(
            stage="verify",
            payload=inp,
            github=self.gh,
            tirion=self.tirion,
            sonar=self.sonar,
            push_transport=transport,
        )
        return {"id": "omega-run-1", "thread_id": thread_id, "status": "succeeded", "output": verify_out}


class _FakeOmegaClient:
    def __init__(
        self,
        gh: _FakeGitHub,
        tirion: _FeedbackDrivenTirion,
        sonar: _CodeInspectingSonar,
        target_repo: Path | None = None,
    ) -> None:
        self.threads = _FakeOmegaThreads()
        self.runs = _FakeOmegaRuns(gh, tirion, sonar, target_repo=target_repo)

    def entries(self) -> dict[str, list[dict[str, str]]]:
        return {"entries": [{"id": "noxx-issue-pipeline", "kind": "workflow", "label": "Noxx"}]}


class EndToEndWorkflowTests(unittest.TestCase):
    def _make_config(
        self,
        target_repo: Path,
        runtime_dir: Path,
        *,
        omega_enabled: bool,
        config_path: Path | None = None,
    ) -> NoxxConfig:
        return NoxxConfig(
            github=GitHubConfig(fork_repo="org/fork", issue_repo="org/upstream", base_branch="main"),
            paths=PathsConfig(target_repo_dir=target_repo, runtime_dir=runtime_dir),
            omega=OmegaConfig(enabled=omega_enabled),
            tirion=TirionConfig(max_repair_attempts=3),
            sandbox=SandboxConfig(require_os_sandbox=False),
            verification=VerificationConfig(
                existing_test_command=[sys.executable, "-m", "unittest", "discover", "-q"],
                reproducer_command=REPRO_RUNNER_CMD,
            ),
            sonarqube=SonarQubeConfig(enabled=True, project_key="slug-proj"),
            config_path=config_path,
        )

    def test_reproduced_and_fixed_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_repo = root / "fork"
            runtime_dir = root / "runtime"
            _create_target_fork(target_repo)

            # Create a real local bare remote so host commit_and_push_branch pushes to it
            remote_bare = root / "remote.git"
            subprocess.run(["git", "init", "--bare", str(remote_bare)], check=True, capture_output=True)
            subprocess.run(["git", "remote", "add", "origin", str(remote_bare)], cwd=target_repo, check=True)

            cfg_file = root / "noxx.toml"
            cfg_file.write_text(
                f"""
[github]
fork_repo = "org/fork"
issue_repo = "org/upstream"
base_branch = "main"

[paths]
target_repo_dir = "{target_repo}"
runtime_dir = "{runtime_dir}"

[omega]
enabled = true

[tirion]
max_repair_attempts = 3

[sandbox]
require_os_sandbox = false

[verification]
existing_test_command = {json.dumps([sys.executable, "-m", "unittest", "discover", "-q"])}
reproducer_command = {json.dumps(REPRO_RUNNER_CMD)}

[sonarqube]
enabled = true
project_key = "slug-proj"
""",
                encoding="utf-8",
            )

            issue = GitHubIssue(
                number=12,
                title="slugify leaves double hyphens on multiple spaces",
                body=(
                    "Fix `slug.py`:\n"
                    "```python\n"
                    "from slug import slugify\n"
                    "assert slugify('hello   world') == 'hello-world'\n"
                    "```\n"
                ),
            )

            cfg = self._make_config(target_repo, runtime_dir, omega_enabled=True, config_path=cfg_file)
            store = CheckpointStore(cfg.state_db_path)
            logger = RunLogger(cfg.logs_dir, "run-e2e-fixed")
            gh = _FakeGitHub({12: issue})
            tirion = _FeedbackDrivenTirion()
            sonar = _CodeInspectingSonar()
            omega_client = _FakeOmegaClient(gh, tirion, sonar, target_repo=target_repo)

            os.environ["OMEGA_TOKEN"] = "omega-test-token"
            try:
                pipeline = IssuePipeline(
                    config=cfg,
                    store=store,
                    logger=logger,
                    github=gh,
                    tirion=tirion,
                    sonar=sonar,
                    omega_client_factory=lambda url, tok, t: omega_client,
                )
                cp = pipeline.process_issue("run-e2e-fixed", issue)
            finally:
                os.environ.pop("OMEGA_TOKEN", None)

            self.assertEqual(cp.stage, Stage.DONE)
            self.assertEqual(cp.outcome, Outcome.REPRODUCED_AND_FIXED)
            self.assertEqual(cp.omega_thread_id, "run-e2e-fixed-issue-12")
            self.assertEqual(cp.omega_run_id, "omega-run-1")
            self.assertEqual(len(cp.repair_attempts), 2)
            self.assertIn("python:S1234", tirion.prompts[1])
            self.assertTrue(cp.verification["verified"])
            self.assertTrue(cp.verification["baseline_reproducer_failed"])
            self.assertTrue(cp.verification["reproducer_hash_unchanged"])
            self.assertTrue(cp.verification["post_patch_reproducer_passed"])
            self.assertTrue(cp.verification["existing_tests_passed"])
            self.assertTrue(cp.verification["sonarqube_gate_passed"])
            self.assertEqual(cp.draft_pr_url, "https://github.com/org/fork/pull/42")
            self.assertEqual(len(gh.draft_prs), 1)
            self.assertIn("slug.py", gh.draft_prs[0]["body"])
            self.assertIn("1 file changed", gh.draft_prs[0]["body"])
            self.assertTrue(is_outside_directory(Path(cp.reproducer["path"]), Path(cp.worktree_path)))

            log_lines = [
                json.loads(line)
                for line in logger.run_log_path.read_text(encoding="utf-8").splitlines()
            ]
            events = {entry["event"] for entry in log_lines}
            self.assertIn("issue_queued", events)
            self.assertIn("omega_run_started", events)
            self.assertIn("omega_run_completed", events)
            self.assertIn("issue_finished", events)

    def test_reproduced_only_when_sonarqube_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_repo = root / "fork"
            runtime_dir = root / "runtime"
            _create_target_fork(target_repo)

            issue = GitHubIssue(
                number=13,
                title="slugify leaves double hyphens",
                body="```python\nfrom slug import slugify\nassert slugify('a  b') == 'a-b'\n```",
            )
            cfg = self._make_config(target_repo, runtime_dir, omega_enabled=False)
            cfg.tirion.max_repair_attempts = 2
            store = CheckpointStore(cfg.state_db_path)
            logger = RunLogger(cfg.logs_dir, "run-e2e-sonar-fail")
            gh = _FakeGitHub()
            tirion = _FeedbackDrivenTirion()

            pipeline = IssuePipeline(
                config=cfg,
                store=store,
                logger=logger,
                github=gh,
                tirion=tirion,
                sonar=_AlwaysFailingSonar(),
                push_transport=InMemoryPushTransport(),
            )
            cp = pipeline.process_issue("run-e2e-sonar-fail", issue)

            self.assertEqual(cp.outcome, Outcome.REPRODUCED_ONLY)
            self.assertFalse(cp.verification["verified"])
            self.assertFalse(cp.verification["sonarqube_gate_passed"])
            self.assertEqual(len(cp.repair_attempts), 2)
            self.assertEqual(gh.draft_prs, [])
            self.assertEqual(cp.draft_pr_url, "")

    def test_could_not_reproduce_skips_repair_and_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target_repo = root / "fork"
            runtime_dir = root / "runtime"
            _create_target_fork(target_repo)

            issue = GitHubIssue(
                number=14,
                title="slugify fails on single space",
                body="```python\nfrom slug import slugify\nassert slugify('a b') == 'a-b'\n```",
            )
            cfg = self._make_config(target_repo, runtime_dir, omega_enabled=False)
            store = CheckpointStore(cfg.state_db_path)
            logger = RunLogger(cfg.logs_dir, "run-e2e-no-repro")
            gh = _FakeGitHub()
            tirion = _FeedbackDrivenTirion()

            pipeline = IssuePipeline(
                config=cfg,
                store=store,
                logger=logger,
                github=gh,
                tirion=tirion,
                sonar=_CodeInspectingSonar(),
            )
            cp = pipeline.process_issue("run-e2e-no-repro", issue)

            self.assertEqual(cp.outcome, Outcome.COULD_NOT_REPRODUCE)
            self.assertEqual(tirion.prompts, [])
            self.assertEqual(gh.draft_prs, [])

    def test_final_classification_requires_explicit_ok_quality_gate_and_all_five_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wt = root / "wt"
            _create_target_fork(wt)
            cfg = self._make_config(wt, root / "rt", omega_enabled=False)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            # Real baseline suite evidence captured on the unpatched baseline (production code path).
            baseline_fields = capture_baseline_suite_evidence(
                cfg.verification, sb, issue_number=15, worktree_dir=wt
            )
            (wt / "slug.py").write_text(
                "def slugify(text: str) -> str:\n    return '-'.join(text.strip().lower().split())\n",
                encoding="utf-8",
            )
            repro_dir = root / "repro"
            guard = ReproducerGuard(repro_dir)
            repro_path, sha = guard.write_and_lock(
                15,
                "from slug import slugify\ndef test_repro():\n    assert slugify('a  b') == 'a-b'\n",
                worktree_dir=wt,
            )
            repro = ReproducerArtifact(
                path=str(repro_path),
                sha256=sha,
                baseline_commit=subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, capture_output=True, text=True, check=True).stdout.strip(),  # Phase 12.2.10: real baseline HEAD (test-integrity reads the baseline Git tree)
                baseline_failed=True,
                baseline_output="AssertionError",
                **baseline_fields,
            )
            logger = RunLogger(root / "logs", "classify-gates")
            issue = GitHubIssue(number=15, title="Slug spaces", body="fix")
            triage = TriageResult(actionable=True, summary="fix", suspected_files=["slug.py"])

            class _FixedAgent:
                def run_repair(self, *, worktree_dir: Path, prompt: str, attempt: int) -> TirionRunResult:  # noqa: ARG002
                    return TirionRunResult(exit_code=0, outcome="success", final_text="fixed", session_id="s1")

            class _StubSonar:
                def __init__(self, result: SonarResult) -> None:
                    self._result = result

                def check_quality_gate(self, *, worktree_dir: Path, branch_name: str) -> SonarResult:  # noqa: ARG002
                    return self._result

            # 1. Missing / disabled / unexecuted / non-OK Quality Gate NEVER yields verified_fix or verified=True
            for non_ok in (
                SonarResult(executed=False, passed=True, status="OK", details="inconsistent"),
                SonarResult(executed=False, passed=False, status="NOT_CONFIGURED"),
                SonarResult(executed=True, passed=False, status="PENDING"),
                SonarResult(executed=True, passed=False, status="ERROR", details="gate failed"),
                SonarResult(executed=True, passed=False, status="API_UNAVAILABLE"),
                SonarResult(executed=True, passed=True, status="WARN", details="not explicit OK"),
            ):
                stub = _StubSonar(non_ok)
                v_res = VerifyRole(config=cfg, guard=guard, sandbox=sb, sonar=stub).run(
                    repro, worktree_dir=wt, branch_name="noxx/issue-15"
                )
                self.assertFalse(v_res.verified, msg=f"VerifyRole must reject {non_ok}")
                self.assertFalse(v_res.sonarqube_gate_passed, msg=f"Gate must fail closed for {non_ok}")

                r_attempts = RepairRole(
                    config=cfg,
                    tirion=_FixedAgent(),
                    guard=guard,
                    sandbox=sb,
                    sonar=stub,
                    logger=logger,
                ).run(issue, triage, repro, worktree_dir=wt, branch_name="noxx/issue-15")
                if not (non_ok.executed and non_ok.passed):
                    self.assertEqual(r_attempts[0].repair_outcome, "patch_failed_verification")
                    self.assertFalse(r_attempts[0].sonar_passed)

            # 2. Only when executed=True, passed=True, status=='OK' and all 4 other gates pass -> verified_fix & verified=True
            from noxx.git_ops import head_commit as _hc

            ok_sonar = _StubSonar(
                SonarResult(
                    executed=True,
                    passed=True,
                    status="OK",
                    sonar_status="OK",
                    details="Quality gate OK",
                    analysis_id="aid-e2e-1",
                    ce_task_id="ce-e2e-1",
                    project_key=cfg.sonarqube.project_key,
                    server_url=cfg.sonarqube.host_url,
                    revision=_hc(wt),
                )
            )
            v_ok = VerifyRole(config=cfg, guard=guard, sandbox=sb, sonar=ok_sonar).run(
                repro, worktree_dir=wt, branch_name="noxx/issue-15"
            )
            self.assertTrue(v_ok.verified, msg=v_ok.failure_reasons)
            self.assertTrue(v_ok.baseline_reproducer_failed)
            self.assertTrue(v_ok.reproducer_hash_unchanged)
            self.assertTrue(v_ok.post_patch_reproducer_passed)
            self.assertTrue(v_ok.existing_tests_passed)
            self.assertTrue(v_ok.sonarqube_gate_passed)

            r_ok = RepairRole(
                config=cfg,
                tirion=_FixedAgent(),
                guard=guard,
                sandbox=sb,
                sonar=ok_sonar,
                logger=logger,
            ).run(issue, triage, repro, worktree_dir=wt, branch_name="noxx/issue-15")
            self.assertEqual(r_ok[0].repair_outcome, "verified_fix")
            self.assertTrue(r_ok[0].patch_applied)
            self.assertTrue(r_ok[0].reproducer_passed)
            self.assertTrue(r_ok[0].existing_tests_passed)
            self.assertTrue(r_ok[0].sonar_passed)

    def test_bounded_investigation_reproducer_doctest_and_inconclusive_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wt = root / "wt"
            _create_target_fork(wt)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            guard = ReproducerGuard(root / "repro")
            vcfg = VerificationConfig(
                existing_test_command=[sys.executable, "-m", "unittest", "discover", "-q"],
                reproducer_command=REPRO_RUNNER_CMD,
            )

            # 1. Doctest-style prose issue reproduces deterministically via doctest_fallback
            doctest_issue = GitHubIssue(
                number=91,
                title="Double hyphens in slug.py",
                body="Example in slug.py:\n>>> slugify('hello   world')\n'hello-world'\n",
            )
            triage = TriageResult(
                actionable=True,
                summary="double hyphen",
                suspected_files=["slug.py"],
            )
            repro = ReproduceRole(guard=guard, sandbox=sb, verification_config=vcfg).run(
                doctest_issue,
                triage,
                worktree_dir=wt,
                baseline_commit="base-sha",
            )
            assert repro is not None
            self.assertTrue(repro.baseline_failed)
            self.assertEqual(repro.reproduction_method, "doctest_fallback")
            self.assertEqual(repro.reproduction_status, "reproduced")
            self.assertTrue(is_outside_directory(Path(repro.path), wt))

            # 2. Pure prose without snippet/doctest -> honest inconclusive result
            prose_issue = GitHubIssue(number=92, title="Vague bug", body="Sometimes wrong")
            repro_inc = ReproduceRole(guard=guard, sandbox=sb, verification_config=vcfg).run(
                prose_issue,
                TriageResult(actionable=True, summary="vague"),
                worktree_dir=wt,
                baseline_commit="base-sha",
            )
            assert repro_inc is not None
            self.assertFalse(repro_inc.baseline_failed)
            self.assertEqual(repro_inc.reproduction_status, "inconclusive")

            # 3. Investigator that mutates target worktree must fail closed
            class _MutatingInvestigator:
                def investigate(self, *, issue, triage, worktree_dir, sandbox, attempt):  # noqa: ARG002
                    (worktree_dir / "slug.py").write_text("tampered = 1\n", encoding="utf-8")
                    return "def test_x():\n    assert False\n"

            with self.assertRaises(RuntimeError):
                ReproduceRole(
                    guard=guard,
                    sandbox=sb,
                    verification_config=vcfg,
                    investigator=_MutatingInvestigator(),
                ).run(
                    prose_issue,
                    TriageResult(actionable=True, summary="vague"),
                    worktree_dir=wt,
                    baseline_commit="base-sha",
                )

    def test_reproducer_exit_and_error_classification_rejects_broken_reproducers(self) -> None:
        from noxx.roles.reproduce import classify_reproducer_execution
        from noxx.sandbox import SandboxResult

        # 1. Direct classifier matrix for every required failure category
        cases = [
            (
                SandboxResult(command=["python3"], returncode=0, stdout="", stderr="", timed_out=False, os_sandboxed=False),
                False,
                (False, "baseline_passed", "baseline_passed"),
            ),
            (
                SandboxResult(command=["python3"], returncode=1, stdout="", stderr="AssertionError: expected 80 got 98", timed_out=False, os_sandboxed=False),
                False,
                (True, "reproduced", "assertion_failure"),
            ),
            (
                SandboxResult(command=["python3"], returncode=1, stdout="", stderr="ValueError: negative discount unhandled", timed_out=False, os_sandboxed=False),
                False,
                (True, "reproduced", "behavior_failure"),
            ),
            (
                SandboxResult(command=["python3"], returncode=1, stdout="", stderr="SyntaxError: invalid syntax", timed_out=False, os_sandboxed=False),
                False,
                (False, "inconclusive", "syntax_error"),
            ),
            (
                SandboxResult(command=["python3"], returncode=1, stdout="", stderr="ImportError: cannot import name 'missing' from 'mod'", timed_out=False, os_sandboxed=False),
                False,
                (False, "inconclusive", "import_error"),
            ),
            (
                SandboxResult(command=["python3"], returncode=1, stdout="", stderr="ModuleNotFoundError: No module named 'missing_pkg'", timed_out=False, os_sandboxed=False),
                False,
                (False, "inconclusive", "missing_dependency"),
            ),
            (
                SandboxResult(command=["python3"], returncode=1, stdout="", stderr="NameError: name 'unknown_fn' is not defined", timed_out=False, os_sandboxed=False),
                False,
                (False, "inconclusive", "name_error"),
            ),
            (
                SandboxResult(command=["python3"], returncode=124, stdout="", stderr="Command timed out after 10s", timed_out=True, os_sandboxed=False),
                False,
                (False, "inconclusive", "timeout"),
            ),
            (
                SandboxResult(command=["python3"], returncode=-11, stdout="", stderr="Segmentation fault", timed_out=False, os_sandboxed=False),
                False,
                (False, "inconclusive", "infrastructure_failure"),
            ),
            (
                SandboxResult(command=["python3"], returncode=3, stdout="", stderr="Unexpected infra exit", timed_out=False, os_sandboxed=False),
                False,
                (False, "inconclusive", "infrastructure_failure"),
            ),
            (
                SandboxResult(command=["pytest", "-q"], returncode=1, stdout="1 failed", stderr="", timed_out=False, os_sandboxed=False),
                True,
                (True, "reproduced", "assertion_failure"),
            ),
            (
                SandboxResult(command=["pytest", "-q"], returncode=3, stdout="", stderr="INTERNALERROR", timed_out=False, os_sandboxed=False),
                True,
                (False, "inconclusive", "infrastructure_failure"),
            ),
        ]
        for sb_res, is_pytest, expected in cases:
            self.assertEqual(
                classify_reproducer_execution(sb_res, is_pytest=is_pytest),
                expected,
                msg=f"Mismatch for {expected[2]}",
            )

        # 2. End-to-end ReproduceRole.run with real snippets for syntax/import/name errors & missing doctest imports
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wt = root / "wt"
            _create_target_fork(wt)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            guard = ReproducerGuard(root / "repro")
            vcfg = VerificationConfig(
                existing_test_command=[sys.executable, "-m", "unittest", "discover", "-q"],
                reproducer_command=REPRO_RUNNER_CMD,
            )
            role = ReproduceRole(guard=guard, sandbox=sb, verification_config=vcfg)

            syntax_issue = GitHubIssue(number=101, title="Syntax broken", body="```python\ndef broken(:\n```")
            res_syn = role.run(syntax_issue, TriageResult(actionable=True, summary="s"), worktree_dir=wt, baseline_commit="sha")
            assert res_syn is not None
            self.assertFalse(res_syn.baseline_failed)
            self.assertEqual(res_syn.reproduction_status, "inconclusive")
            self.assertEqual(res_syn.failure_category, "syntax_error")

            dep_issue = GitHubIssue(
                number=102,
                title="Missing pkg",
                body="```python\nimport nonexistent_third_party_pkg\nassert False\n```",
            )
            res_dep = role.run(dep_issue, TriageResult(actionable=True, summary="d"), worktree_dir=wt, baseline_commit="sha")
            assert res_dep is not None
            self.assertFalse(res_dep.baseline_failed)
            self.assertEqual(res_dep.reproduction_status, "inconclusive")
            self.assertEqual(res_dep.failure_category, "missing_dependency")

            name_issue = GitHubIssue(
                number=103,
                title="Name broken",
                body="```python\nassert undefined_symbol() == 1\n```",
            )
            res_name = role.run(name_issue, TriageResult(actionable=True, summary="n"), worktree_dir=wt, baseline_commit="sha")
            assert res_name is not None
            self.assertFalse(res_name.baseline_failed)
            self.assertEqual(res_name.reproduction_status, "inconclusive")
            self.assertEqual(res_name.failure_category, "name_error")

            doctest_no_imports = GitHubIssue(
                number=104,
                title="Doctest without file",
                body=">>> undefined_slugify('a b')\n'a-b'\n",
            )
            res_dt = role.run(
                doctest_no_imports,
                TriageResult(actionable=True, summary="dt", suspected_files=[]),
                worktree_dir=wt,
                baseline_commit="sha",
            )
            assert res_dt is not None
            self.assertFalse(res_dt.baseline_failed)
            self.assertEqual(res_dt.reproduction_status, "inconclusive")
            self.assertEqual(res_dt.failure_category, "no_reproducer")

        # 3. Realistic captured pytest outputs (with `E   ` prefix & collection banners)
        pytest_cases = [
            (
                "E   AssertionError: assert 98.0 == 80.0\n1 failed in 0.05s",
                1,
                False,
                (True, "reproduced", "assertion_failure"),
            ),
            (
                "E   ValueError: discount cannot exceed 100\n1 failed in 0.05s",
                1,
                False,
                (True, "reproduced", "behavior_failure"),
            ),
            (
                "    def test_x():\n>       assert missing_sym() == 1\nE       NameError: name 'missing_sym' is not defined\n1 failed in 0.05s",
                1,
                False,
                (False, "inconclusive", "name_error"),
            ),
            (
                "E   ImportError: cannot import name 'missing_helper' from 'calc'\n1 failed in 0.05s",
                1,
                False,
                (False, "inconclusive", "import_error"),
            ),
            (
                "E   ModuleNotFoundError: No module named 'nonexistent_dep'\n1 failed in 0.05s",
                1,
                False,
                (False, "inconclusive", "missing_dependency"),
            ),
            (
                "E     File \"repro.py\", line 2\nE       def bad(:\nE               ^\nE   SyntaxError: invalid syntax\n1 error in 0.03s",
                1,
                False,
                (False, "inconclusive", "syntax_error"),
            ),
            (
                "ERROR collecting /tmp/repro_issue_1.py\n!!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!\n1 error in 0.04s",
                2,
                False,
                (False, "inconclusive", "collection_error"),
            ),
            (
                "FAILED test_repro.py::test_fn - NameError: name 'foo' is not defined",
                1,
                False,
                (False, "inconclusive", "name_error"),
            ),
        ]
        for out_text, rc_val, timed_out_val, expected in pytest_cases:
            res = classify_reproducer_execution(
                SandboxResult(
                    command=["pytest", "-q"],
                    returncode=rc_val,
                    stdout=out_text,
                    stderr="",
                    timed_out=timed_out_val,
                    os_sandboxed=False,
                ),
                is_pytest=True,
            )
            self.assertEqual(res, expected, msg=f"Failed pytest case: {out_text}")

        # Verify broken pytest reproducer NEVER dispatches Tirion in full IssuePipeline
        with tempfile.TemporaryDirectory() as tmp2:
            root2 = Path(tmp2)
            wt2 = root2 / "target_fork"
            _create_target_fork(wt2)
            store2 = CheckpointStore(root2 / "rt" / "state.db")
            logger2 = RunLogger(root2 / "rt" / "logs", "run-pytest-broken")

            class _FakePytestBrokenSandbox:
                @staticmethod
                def from_config(c):  # noqa: ARG001
                    return _FakePytestBrokenSandbox()

                @staticmethod
                def run(cmd, **kwargs):  # noqa: ARG001
                    return SandboxResult(
                        command=cmd,
                        returncode=1,
                        stdout="E   NameError: name 'broken_sym' is not defined",
                        stderr="",
                        timed_out=False,
                        os_sandboxed=False,
                    )

            class _RecordingTirion:
                def __init__(self) -> None:
                    self.called = False

                def run_repair(self, *, worktree_dir: Path, prompt: str, attempt: int) -> TirionRunResult:  # noqa: ARG002
                    self.called = True
                    return TirionRunResult(exit_code=0, outcome="success", final_text="")

            tir_rec = _RecordingTirion()
            cfg2 = NoxxConfig(
                github=GitHubConfig(fork_repo="org/fork", issue_repo="org/fork", base_branch="main"),
                paths=PathsConfig(target_repo_dir=wt2, runtime_dir=root2 / "rt"),
                sandbox=SandboxConfig(require_os_sandbox=False),
                verification=VerificationConfig(reproducer_command=["pytest", "-q"]),
            )
            pipe2 = IssuePipeline(
                config=cfg2,
                store=store2,
                logger=logger2,
                github=_FakeGitHub(),
                tirion=tir_rec,
                sonar=_CodeInspectingSonar(),
            )
            pipe2.sandbox = _FakePytestBrokenSandbox()  # type: ignore[assignment]
            pipe2.reproduce_role.sandbox = _FakePytestBrokenSandbox()  # type: ignore[assignment]
            cp_broken = pipe2.process_issue(
                "run-pytest-broken",
                GitHubIssue(number=77, title="Broken pytest repro", body="```python\nassert broken_sym() == 1\n```"),
            )
            self.assertEqual(cp_broken.outcome, Outcome.COULD_NOT_REPRODUCE)
            self.assertFalse(tir_rec.called)

        # 4. IndentationError, TabError, and POSIX shell/signal codes fail closed without reaching Tirion
        for out_text, rc_val, expected_cat in (
            ("E     IndentationError: unexpected indent", 1, "syntax_error"),
            ("E     TabError: inconsistent use of tabs and spaces", 1, "syntax_error"),
            ("Killed", 137, "infrastructure_failure"),
            ("Permission denied", 126, "infrastructure_failure"),
            ("pytest: command not found", 127, "infrastructure_failure"),
        ):
            self.assertEqual(
                classify_reproducer_execution(
                    SandboxResult(command=["pytest", "-q"], returncode=rc_val, stdout=out_text, stderr=""),
                    is_pytest=True,
                ),
                (False, "inconclusive", expected_cat),
            )

        # 5. C-2: Empty, whitespace-only, and non-diagnostic rc=1 outputs must fail closed (never behavior_failure)
        for is_py in (True, False):
            for ambig_out, ambig_err in (
                ("", ""),
                ("   \n\t  ", " \n "),
                ("generic script message with no traceback or exception", ""),
            ):
                self.assertEqual(
                    classify_reproducer_execution(
                        SandboxResult(
                            command=["pytest" if is_py else "python3"],
                            returncode=1,
                            stdout=ambig_out,
                            stderr=ambig_err,
                        ),
                        is_pytest=is_py,
                    ),
                    (False, "inconclusive", "infrastructure_failure"),
                    msg=f"Ambiguous rc=1 output must not pass as reproduced (is_pytest={is_py}, out={ambig_out!r})",
                )

        # Genuine assertion and behavior failures remain reproduced
        for good_out, good_err, is_py, expected_res in (
            ("Traceback (most recent call last):\n  File 't.py', line 1\nAssertionError\n", "", False, (True, "reproduced", "assertion_failure")),
            ("FAIL: test_calc (t.CalcTests)\nAssertionError: 1 != 2\nFAILED (failures=1)", "", False, (True, "reproduced", "assertion_failure")),
            ("Traceback (most recent call last):\n  File 't.py', line 1\nZeroDivisionError: division by zero\n", "", False, (True, "reproduced", "behavior_failure")),
            ("", "RuntimeError: unexpected state", False, (True, "reproduced", "behavior_failure")),
            ("FAILED (errors=1)", "", False, (True, "reproduced", "behavior_failure")),
            ("E   assert 98 == 80", "", True, (True, "reproduced", "assertion_failure")),
            ("E   ZeroDivisionError: division by zero", "", True, (True, "reproduced", "behavior_failure")),
        ):
            self.assertEqual(
                classify_reproducer_execution(
                    SandboxResult(command=["pytest" if is_py else "python3"], returncode=1, stdout=good_out, stderr=good_err),
                    is_pytest=is_py,
                ),
                expected_res,
            )

        # 6. C-2 pipeline check: ambiguous rc=1 reproducer never invokes Tirion
        for ambig_stdout in ("", "   \n\t ", "silent failure exit 1"):
            with tempfile.TemporaryDirectory() as tmp3:
                root3 = Path(tmp3)
                wt3 = root3 / "target"
                _create_target_fork(wt3)
                store3 = CheckpointStore(root3 / "rt" / "state.db")
                logger3 = RunLogger(root3 / "rt" / "logs", "run-ambig-repro")

                class _FakeAmbiguousSandbox:
                    def run(self, command, *, cwd, **kwargs):  # noqa: ARG002
                        return SandboxResult(
                            command=list(command),
                            returncode=1,
                            stdout=ambig_stdout,
                            stderr="",
                            timed_out=False,
                            os_sandboxed=False,
                        )

                class _FailIfCalledTirion:
                    def __init__(self) -> None:
                        self.called = False

                    def run_repair(self, *, worktree_dir: Path, prompt: str, attempt: int) -> TirionRunResult:  # noqa: ARG002
                        self.called = True
                        return TirionRunResult(exit_code=0, outcome="success", final_text="")

                tir3 = _FailIfCalledTirion()
                cfg3 = NoxxConfig(
                    github=GitHubConfig(fork_repo="org/fork", issue_repo="org/fork", base_branch="main"),
                    paths=PathsConfig(target_repo_dir=wt3, runtime_dir=root3 / "rt"),
                    sandbox=SandboxConfig(require_os_sandbox=False),
                    verification=VerificationConfig(reproducer_command=REPRO_RUNNER_CMD),
                )
                pipe3 = IssuePipeline(
                    config=cfg3,
                    store=store3,
                    logger=logger3,
                    github=_FakeGitHub(),
                    tirion=tir3,
                    sonar=_CodeInspectingSonar(),
                )
                pipe3.sandbox = _FakeAmbiguousSandbox()  # type: ignore[assignment]
                pipe3.reproduce_role.sandbox = _FakeAmbiguousSandbox()  # type: ignore[assignment]
                cp_ambig = pipe3.process_issue(
                    "run-ambig-repro",
                    GitHubIssue(number=78, title="Ambiguous repro", body="```python\nassert 1 == 2\n```"),
                )
                self.assertEqual(cp_ambig.outcome, Outcome.COULD_NOT_REPRODUCE)
                self.assertFalse(tir3.called)


if __name__ == "__main__":
    unittest.main()
