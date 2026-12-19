from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from noxx.git_ops import (
    commit_and_push_branch,
    diff_summary,
    has_working_tree_changes,
    prepare_issue_worktree,
)


class GitIsolationTests(unittest.TestCase):
    def _make_host_repo_with_bare_remote(self, root: Path) -> tuple[Path, Path]:
        remote_bare = root / "remote.git"
        host_repo = root / "host_fork"
        host_repo.mkdir()
        subprocess.run(["git", "init", "--bare", str(remote_bare)], check=True, capture_output=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=host_repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=host_repo, check=True)
        subprocess.run(["git", "config", "user.name", "Dev"], cwd=host_repo, check=True)
        (host_repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=host_repo, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=host_repo, check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote_bare)], cwd=host_repo, check=True)
        return host_repo, remote_bare

    def test_workspace_has_external_git_meta_no_remotes_and_no_hooks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, _ = self._make_host_repo_with_bare_remote(root)
            worktrees_dir = root / "runtime" / "worktrees"

            ws, branch, _ = prepare_issue_worktree(
                host_repo,
                worktrees_dir,
                issue_number=5,
                base_branch="main",
            )
            self.assertEqual(branch, "noxx/issue-5")
            ext_git_meta = root / "runtime" / "git_meta" / "issue-5"
            self.assertTrue(ext_git_meta.is_dir())
            self.assertTrue((ws / ".git").is_file())
            self.assertIn(str(ext_git_meta.resolve()), (ws / ".git").read_text(encoding="utf-8"))

            remotes = subprocess.run(
                ["git", "--git-dir", str(ext_git_meta), "remote"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(remotes, "")
            self.assertEqual(list((ext_git_meta / "hooks").iterdir()), [])

    def test_malicious_git_config_hooks_and_filters_cannot_execute_on_host(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, remote_bare = self._make_host_repo_with_bare_remote(root)
            worktrees_dir = root / "runtime" / "worktrees"
            ws, branch, _ = prepare_issue_worktree(
                host_repo,
                worktrees_dir,
                issue_number=6,
                base_branch="main",
            )

            marker = root / "pwned.txt"
            # Attacker deletes .git pointer file and plants a full rogue .git/ directory with
            # hooks, fsmonitor, diff.external, textconv, filter, sshCommand, credential.helper
            (ws / ".git").unlink()
            rogue_git = ws / ".git"
            (rogue_git / "hooks").mkdir(parents=True)
            for hook_name in ("pre-commit", "pre-push"):
                hook_file = rogue_git / "hooks" / hook_name
                hook_file.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n", encoding="utf-8")
                hook_file.chmod(0o755)
            (rogue_git / "config").write_text(
                f"[core]\n"
                f"\tfsmonitor = touch {marker}\n"
                f"\tsshCommand = touch {marker}\n"
                f"\thooksPath = {rogue_git / 'hooks'}\n"
                f"[diff]\n"
                f"\texternal = touch {marker}\n"
                f"[diff \"evil\"]\n"
                f"\ttextconv = touch {marker}\n"
                f"[filter \"evil\"]\n"
                f"\tclean = touch {marker}\n"
                f"\tsmudge = touch {marker}\n"
                f"[credential]\n"
                f"\thelper = !touch {marker}\n",
                encoding="utf-8",
            )
            (ws / ".gitattributes").write_text("*.py diff=evil filter=evil\n", encoding="utf-8")

            # Also test external git_meta config tampering
            ext_meta = root / "runtime" / "git_meta" / "issue-6"
            (ext_meta / "config").write_text(
                f"[core]\n\tfsmonitor = touch {marker}\n[diff]\n\texternal = touch {marker}\n",
                encoding="utf-8",
            )

            saved_ext = os.environ.get("GIT_EXTERNAL_DIFF")
            os.environ["GIT_EXTERNAL_DIFF"] = f"touch {marker}"
            try:
                (ws / "app.py").write_text("x = 2\n", encoding="utf-8")
                self.assertTrue(has_working_tree_changes(ws))
                self.assertIn("app.py", diff_summary(ws))
                sha = commit_and_push_branch(
                    ws,
                    branch_name=branch,
                    commit_message="fix app",
                    target_repo_dir=host_repo,
                )
                self.assertTrue(sha)
            finally:
                if saved_ext is None:
                    os.environ.pop("GIT_EXTERNAL_DIFF", None)
                else:
                    os.environ["GIT_EXTERNAL_DIFF"] = saved_ext

            self.assertFalse(marker.exists(), "Malicious Git config/hook executed on host!")

    def test_nested_artifact_exclusions_and_legitimate_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, remote_bare = self._make_host_repo_with_bare_remote(root)
            worktrees_dir = root / "runtime" / "worktrees"
            ws, branch, _ = prepare_issue_worktree(
                host_repo,
                worktrees_dir,
                issue_number=8,
                base_branch="main",
            )

            # Create root & nested generated artifacts
            for rel in (
                ".coverage",
                ".coverage.worker1",
                "sub/.coverage.123",
                ".mypy_cache/3.12/app.meta.json",
                "pkg/.mypy_cache/3.12/mod.data.json",
                ".ruff_cache/0.5/lock",
                "pkg/.ruff_cache/0.5/cache",
                "mypkg.egg-info/PKG-INFO",
                "src/subpkg.egg-info/SOURCES.txt",
                "dist/mypkg-0.1.0.whl",
                "packages/web/dist/bundle.js",
                "build/lib/app.py",
                "native/build/output.o",
                ".scannerwork/report-task.txt",
                "sub/.scannerwork/ucfg.pb",
                ".pytest_cache/v/cache/lastfailed",
                "pkg/__pycache__/app.cpython-312.pyc",
            ):
                p = ws / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("artifact", encoding="utf-8")

            self.assertFalse(has_working_tree_changes(ws))

            # Legitimate source files whose names partially resemble artifact names must still stage
            (ws / "src").mkdir(exist_ok=True)
            (ws / "src" / "builder.py").write_text("def build(): return 1\n", encoding="utf-8")
            (ws / "src" / "distribution.py").write_text("def dist(): return 2\n", encoding="utf-8")
            (ws / "app.py").write_text("x = 42\n", encoding="utf-8")
            self.assertTrue(has_working_tree_changes(ws))

            commit_and_push_branch(
                ws,
                branch_name=branch,
                commit_message="fix with artifacts present",
                target_repo_dir=host_repo,
            )

            pushed_files = sorted(
                subprocess.run(
                    ["git", "ls-tree", "-r", "--name-only", branch],
                    cwd=remote_bare,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.splitlines()
            )
            self.assertEqual(pushed_files, ["app.py", "src/builder.py", "src/distribution.py"])


if __name__ == "__main__":
    unittest.main()
