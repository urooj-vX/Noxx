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
from noxx.git_ops import commit_and_push_branch
from noxx.logging_utils import RunLogger
from noxx.models import GitHubIssue, Outcome, ReproducerArtifact, SonarResult, Stage, TriageResult
from noxx.pipeline import IssuePipeline
from noxx.reproducer_guard import ReproducerGuard, is_outside_directory
from noxx.roles.repair import RepairRole
from noxx.roles.verify import VerifyRole
from noxx.sandbox import SandboxRunner
from noxx.stage_cli import execute_stage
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
        content = (worktree_dir / "slug.py").read_text(encoding="utf-8")
        if "SONAR_SMELL" in content:
            return SonarResult(
                executed=True,
                passed=False,
                status="ERROR",
                details="python:S1234 remove SONAR_SMELL marker",
            )
        return SonarResult(executed=True, passed=True, status="OK", details="Quality gate OK")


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
        push_fn = (
            (
                lambda wt, branch, msg: commit_and_push_branch(
                    wt,
                    branch_name=branch,
                    commit_message=msg,
                    target_repo_dir=self.target_repo,
                )
            )
            if self.target_repo is not None
            else None
        )
        verify_out = execute_stage(
            stage="verify",
            payload=inp,
            github=self.gh,
            tirion=self.tirion,
            sonar=self.sonar,
            push_branch=push_fn,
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
                push_branch_fn=lambda wt, branch, msg: "deadbeef",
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
                baseline_commit="deadbeef",
                baseline_failed=True,
                baseline_output="AssertionError",
            )
            cfg = self._make_config(wt, root / "rt", omega_enabled=False)
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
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
            ok_sonar = _StubSonar(SonarResult(executed=True, passed=True, status="OK", details="Quality gate OK"))
            v_ok = VerifyRole(config=cfg, guard=guard, sandbox=sb, sonar=ok_sonar).run(
                repro, worktree_dir=wt, branch_name="noxx/issue-15"
            )
            self.assertTrue(v_ok.verified)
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


if __name__ == "__main__":
    unittest.main()
