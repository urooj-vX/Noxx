"""Role 1: Triage GitHub issues for actionability and suspected target files."""

from __future__ import annotations

import re
from pathlib import Path

from noxx.models import GitHubIssue, TriageResult

_FILE_REF_RE = re.compile(r"\b([A-Za-z0-9_./-]+\.(?:py|js|ts|tsx|jsx|go|rs|java|rb))\b")
_NON_ACTIONABLE_LABELS = frozenset({"wontfix", "invalid", "duplicate", "question", "documentation"})


class TriageRole:
    """Determines whether an issue is actionable and extracts repo-grounded hints."""

    def run(self, issue: GitHubIssue, worktree_dir: Path) -> TriageResult:
        lowered_labels = {lbl.lower() for lbl in issue.labels}
        blocked = sorted(lowered_labels & _NON_ACTIONABLE_LABELS)
        if blocked:
            return TriageResult(
                actionable=False,
                summary=issue.title,
                reason=f"Skipped due to label(s): {', '.join(blocked)}",
            )

        combined_text = "\n".join([issue.title, issue.body, *issue.comments]).strip()
        if not combined_text:
            return TriageResult(
                actionable=False,
                summary=issue.title,
                reason="Issue has no title or description.",
            )

        candidates = _FILE_REF_RE.findall(combined_text)
        suspected: list[str] = []
        for rel in candidates:
            candidate_path = (worktree_dir / rel).resolve()
            try:
                candidate_path.relative_to(worktree_dir.resolve())
            except ValueError:
                continue
            if candidate_path.is_file() and rel not in suspected:
                suspected.append(rel)

        hint = _extract_repro_hint(combined_text)
        return TriageResult(
            actionable=True,
            summary=issue.title.strip(),
            suspected_files=suspected,
            reproduction_hint=hint,
        )


def _extract_repro_hint(text: str) -> str:
    blocks = re.findall(r"```(?:python|py)?[ \t]*\n(?:[ \t]*\n)*+(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    if blocks:
        return blocks[0].strip()
    return text[:1000].strip()
