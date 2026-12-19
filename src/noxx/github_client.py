"""Host-only GitHub client via `gh` CLI (never invoked inside target sandbox)."""

from __future__ import annotations

import json
import subprocess
from typing import Protocol

from noxx.models import GitHubIssue


class IssueSource(Protocol):
    """Protocol for fetching GitHub issues and opening draft PRs."""

    def list_issues(self, *, label: str, limit: int) -> list[GitHubIssue]: ...

    def get_issue(self, issue_number: int) -> GitHubIssue: ...

    def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None: ...

    def create_draft_pr(
        self,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
    ) -> str: ...


class GhCliClient:
    """GitHub client backed by the `gh` CLI on the host."""

    def __init__(self, *, issue_repo: str, fork_repo: str) -> None:
        self.issue_repo = issue_repo
        self.fork_repo = fork_repo

    def _run_gh(self, args: list[str]) -> str:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"gh {' '.join(args)} failed (exit {proc.returncode}): {proc.stderr.strip()}"
            )
        return proc.stdout

    def list_issues(self, *, label: str, limit: int) -> list[GitHubIssue]:
        """Fetch open GitHub issues from `issue_repo`."""
        args = [
            "issue",
            "list",
            "--repo",
            self.issue_repo,
            "--state",
            "open",
            "--limit",
            str(limit),
            "--json",
            "number,title,body,url,labels",
        ]
        if label:
            args.extend(["--label", label])
        raw = json.loads(self._run_gh(args) or "[]")
        return [
            GitHubIssue(
                number=int(item["number"]),
                title=str(item.get("title", "")),
                body=str(item.get("body", "")),
                url=str(item.get("url", "")),
                labels=tuple(str(lbl.get("name", "")) for lbl in item.get("labels", [])),
            )
            for item in raw
        ]

    def get_issue(self, issue_number: int) -> GitHubIssue:
        """Fetch full details and comments for one GitHub issue."""
        args = [
            "issue",
            "view",
            str(issue_number),
            "--repo",
            self.issue_repo,
            "--json",
            "number,title,body,url,labels,comments",
        ]
        item = json.loads(self._run_gh(args))
        return GitHubIssue(
            number=int(item["number"]),
            title=str(item.get("title", "")),
            body=str(item.get("body", "")),
            url=str(item.get("url", "")),
            labels=tuple(str(lbl.get("name", "")) for lbl in item.get("labels", [])),
            comments=tuple(str(c.get("body", "")) for c in item.get("comments", [])),
        )

    def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None:
        """Return URL of an existing open PR for `head_branch` -> `base_branch`, if any."""
        output = self._run_gh(
            [
                "pr",
                "list",
                "--repo",
                self.fork_repo,
                "--head",
                head_branch,
                "--base",
                base_branch,
                "--state",
                "open",
                "--limit",
                "1",
                "--json",
                "url",
            ]
        )
        items = json.loads(output or "[]")
        if isinstance(items, list) and items:
            url = items[0].get("url")
            return str(url) if url else None
        return None

    def create_draft_pr(
        self,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
    ) -> str:
        """Create a draft PR on `fork_repo`. Never merges automatically."""
        output = self._run_gh(
            [
                "pr",
                "create",
                "--repo",
                self.fork_repo,
                "--draft",
                "--base",
                base_branch,
                "--head",
                head_branch,
                "--title",
                title,
                "--body",
                body,
            ]
        )
        return output.strip().splitlines()[-1] if output.strip() else ""
