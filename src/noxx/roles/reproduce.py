"""Role 2: Investigation & Reproduction outside Tirion's writable area."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Protocol

from noxx.config import VerificationConfig
from noxx.models import GitHubIssue, ReproducerArtifact, TriageResult
from noxx.reproducer_guard import ReproducerGuard
from noxx.sandbox import SandboxRunner

_PY_FENCE_RE = re.compile(r"```(?:python|py)\s*\n(.*?)```", flags=re.DOTALL | re.IGNORECASE)


class ReproducerGenerator(Protocol):
    """Generates a pytest reproducer source string from an issue and target repo."""

    def generate(
        self,
        issue: GitHubIssue,
        triage: TriageResult,
        worktree_dir: Path,
    ) -> str | None: ...


class IssueSnippetReproducerGenerator:
    """Extracts an explicit pytest/Python reproducer snippet from issue text."""

    def generate(
        self,
        issue: GitHubIssue,
        triage: TriageResult,
        worktree_dir: Path,  # noqa: ARG002
    ) -> str | None:
        text = "\n\n".join([issue.body, *issue.comments])
        blocks = _PY_FENCE_RE.findall(text)
        if not blocks:
            return None

        snippet = blocks[0].strip()
        if not snippet:
            return None

        if "def test_" in snippet:
            return snippet + "\n"

        indented = "\n".join(f"    {line}" if line.strip() else "" for line in snippet.splitlines())
        return f"def test_repro_issue_{issue.number}():\n{indented}\n"


class ReproduceRole:
    """Creates a hash-locked reproducer outside worktree and verifies baseline failure."""

    def __init__(
        self,
        *,
        guard: ReproducerGuard,
        sandbox: SandboxRunner,
        verification_config: VerificationConfig,
        generator: ReproducerGenerator | None = None,
    ) -> None:
        self.guard = guard
        self.sandbox = sandbox
        self.verification_config = verification_config
        self.generator = generator or IssueSnippetReproducerGenerator()

    def run(
        self,
        issue: GitHubIssue,
        triage: TriageResult,
        *,
        worktree_dir: Path,
        baseline_commit: str,
    ) -> ReproducerArtifact | None:
        """Build reproducer outside worktree, lock hash, and prove baseline fails."""
        source = self.generator.generate(issue, triage, worktree_dir)
        if not source:
            return None

        repro_path, sha256 = self.guard.write_and_lock(
            issue.number,
            source,
            worktree_dir=worktree_dir,
        )

        ok_before, msg_before = self.guard.verify_integrity(
            repro_path, sha256, worktree_dir=worktree_dir
        )
        if not ok_before:
            raise RuntimeError(msg_before)

        cmd = [*self.verification_config.reproducer_command, str(repro_path)]
        result = self.sandbox.run(
            cmd,
            cwd=worktree_dir,
            timeout_seconds=self.verification_config.timeout_seconds,
            extra_pythonpath=[worktree_dir],
            read_only_paths=[repro_path],
        )

        ok_after, msg_after = self.guard.verify_integrity(
            repro_path, sha256, worktree_dir=worktree_dir
        )
        if not ok_after:
            raise RuntimeError(msg_after)

        # For pytest, exit code 1 means the test failed cleanly (reproduced).
        # Exit codes 2..5 indicate collection/usage/syntax/no-tests errors, not a valid repro.
        is_pytest = any(Path(part).name.startswith("pytest") for part in cmd[:3])
        baseline_failed = (result.returncode == 1) if is_pytest else (result.returncode != 0)

        return ReproducerArtifact(
            path=str(repro_path),
            sha256=sha256,
            baseline_commit=baseline_commit,
            baseline_failed=baseline_failed,
            baseline_output=result.combined_output[-2000:],
        )
