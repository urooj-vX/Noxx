from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from noxx.config import (
    GitHubConfig,
    NoxxConfig,
    PathsConfig,
    SandboxConfig,
    SonarQubeConfig,
    VerificationConfig,
    load_config,
)
from noxx.git_ops import (
    _SAFE_GIT_CONFIG,
    _build_ssh_command,
    commit_and_push_branch,
    committed_diff_summary,
    compute_worktree_diff_fingerprint,
    diff_summary,
    has_working_tree_changes,
    head_commit,
    normalize_github_repo_slug,
    prepare_issue_worktree,
    validate_push_remote,
    verify_ssh_push_auth,
)
from noxx.logging_utils import RunLogger
from noxx.models import GitHubIssue, ReproducerArtifact, VerificationResult
from noxx.pipeline import IssuePipeline
from noxx.sandbox import SandboxRunner
from noxx.sonarqube import SonarGateChecker
from noxx.state import CheckpointStore
from noxx.tirion_runner import RepairAgent, TirionRunResult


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

    def test_read_only_git_helpers_do_not_mutate_repository_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, remote_bare = self._make_host_repo_with_bare_remote(root)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=host_repo, check=True, capture_output=True)

            hook_path = host_repo / ".git" / "hooks" / "pre-commit"
            hook_bytes = b"#!/bin/sh\necho keep-host-hook\n"
            hook_path.write_bytes(hook_bytes)

            git_config_path = host_repo / ".git" / "config"
            config_before = git_config_path.read_bytes()
            expected_head = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=host_repo,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

            self.assertEqual(head_commit(host_repo), expected_head)
            self.assertEqual(git_config_path.read_bytes(), config_before)

            (host_repo / "app.py").write_text("x = 99\n", encoding="utf-8")
            self.assertTrue(has_working_tree_changes(host_repo))
            fp = compute_worktree_diff_fingerprint(host_repo)
            self.assertTrue(fp)
            summary = diff_summary(host_repo)
            self.assertIn("app.py", summary)

            # Byte-for-byte metadata preservation after all read-only helpers
            self.assertEqual(git_config_path.read_bytes(), config_before)
            self.assertEqual(hook_path.read_bytes(), hook_bytes)
            origin_url = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                cwd=host_repo,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(origin_url, str(remote_bare))

    def test_isolated_worktree_operations_preserve_host_repo_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, remote_bare = self._make_host_repo_with_bare_remote(root)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=host_repo, check=True, capture_output=True)
            config_before = (host_repo / ".git" / "config").read_bytes()

            worktrees_dir = root / "runtime" / "worktrees"
            ws, branch, base_sha = prepare_issue_worktree(
                host_repo,
                worktrees_dir,
                issue_number=99,
                base_branch="main",
            )
            ext_meta = root / "runtime" / "git_meta" / "issue-99"
            self.assertEqual((host_repo / ".git" / "config").read_bytes(), config_before)
            self.assertEqual(base_sha, head_commit(host_repo))
            self.assertNotIn(str(remote_bare), (ext_meta / "config").read_text(encoding="utf-8"))

            (ws / "app.py").write_text("x = 2\n", encoding="utf-8")
            self.assertEqual(head_commit(ws), head_commit(host_repo))
            self.assertTrue(has_working_tree_changes(ws))
            self.assertTrue(compute_worktree_diff_fingerprint(ws))
            self.assertIn("app.py", diff_summary(ws))

            commit_and_push_branch(
                ws,
                branch_name=branch,
                commit_message="isolated fix",
                target_repo_dir=host_repo,
            )
            self.assertEqual((host_repo / ".git" / "config").read_bytes(), config_before)
            origin_url = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                cwd=host_repo,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(origin_url, str(remote_bare))

    def test_publication_resolves_remote_and_sanitizes_isolated_meta_without_touching_host_repo(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, remote_bare = self._make_host_repo_with_bare_remote(root)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=host_repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "pull.ff", "only"], cwd=host_repo, check=True)

            host_hook = host_repo / ".git" / "hooks" / "pre-commit"
            host_hook_bytes = b"#!/bin/sh\necho preserve-host-hook\n"
            host_hook.write_bytes(host_hook_bytes)
            config_before = (host_repo / ".git" / "config").read_bytes()

            ws, branch, _ = prepare_issue_worktree(
                host_repo,
                root / "runtime" / "worktrees",
                issue_number=101,
                base_branch="main",
            )
            ext_meta = root / "runtime" / "git_meta" / "issue-101"

            # Plant tampering inside isolated ext_meta to verify sanitize=True still runs there.
            marker = root / "should_not_exist.txt"
            evil_hook = ext_meta / "hooks" / "pre-push"
            evil_hook.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n", encoding="utf-8")
            evil_hook.chmod(0o755)
            (ext_meta / "config").write_text(
                f"[core]\n\tfsmonitor = touch {marker}\n[remote \"evil\"]\n\turl = {root / 'evil.git'}\n",
                encoding="utf-8",
            )

            (ws / "app.py").write_text("x = 42\n", encoding="utf-8")
            pushed_sha = commit_and_push_branch(
                ws,
                branch_name=branch,
                commit_message="fix: verified change",
                target_repo_dir=host_repo,
                remote="origin",
            )

            # 1. Host target repo metadata and remote config stayed byte-for-byte unchanged.
            self.assertEqual((host_repo / ".git" / "config").read_bytes(), config_before)
            self.assertEqual(host_hook.read_bytes(), host_hook_bytes)
            self.assertEqual(
                subprocess.run(
                    ["git", "remote", "get-url", "origin"],
                    cwd=host_repo,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip(),
                str(remote_bare),
            )

            # 2. Isolated worktree metadata was sanitized and did not execute rogue hooks/config.
            self.assertFalse(marker.exists())
            self.assertEqual((ext_meta / "config").read_text(encoding="utf-8"), _SAFE_GIT_CONFIG)
            self.assertEqual(list((ext_meta / "hooks").iterdir()), [])

            # 3. Intended bare remote received the exact commit on the issue branch.
            remote_branch_sha = subprocess.run(
                ["git", "rev-parse", f"refs/heads/{branch}"],
                cwd=remote_bare,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertEqual(remote_branch_sha, pushed_sha)

    def test_commit_and_push_rejects_host_repo_identical_dotdot_symlink_and_non_isolated_paths(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, _ = self._make_host_repo_with_bare_remote(root)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=host_repo, check=True, capture_output=True)
            config_before = (host_repo / ".git" / "config").read_bytes()

            (host_repo / "sub").mkdir()
            dotdot_alias = host_repo / "sub" / ".."
            symlink_alias = root / "host_symlink"
            symlink_alias.symlink_to(host_repo)

            plain_clone = root / "plain_clone"
            subprocess.run(
                ["git", "clone", str(host_repo), str(plain_clone)],
                check=True,
                capture_output=True,
            )
            plain_config_before = (plain_clone / ".git" / "config").read_bytes()

            for invalid_wt in (host_repo, dotdot_alias, symlink_alias, plain_clone):
                with self.assertRaises(RuntimeError):
                    commit_and_push_branch(
                        invalid_wt,
                        branch_name="noxx/issue-1",
                        commit_message="must reject",
                        target_repo_dir=host_repo,
                    )
                self.assertEqual((host_repo / ".git" / "config").read_bytes(), config_before)
            self.assertEqual((plain_clone / ".git" / "config").read_bytes(), plain_config_before)

            ws, branch, _ = prepare_issue_worktree(
                host_repo,
                root / "runtime" / "worktrees",
                issue_number=202,
                base_branch="main",
            )
            # Symlink attack inside worktree pointing .git at host_repo/.git must also fail closed
            (ws / ".git").unlink()
            (ws / ".git").symlink_to(host_repo / ".git")
            with self.assertRaises(RuntimeError):
                commit_and_push_branch(
                    ws,
                    branch_name=branch,
                    commit_message="must reject symlinked git",
                    target_repo_dir=host_repo,
                )
            self.assertEqual((host_repo / ".git" / "config").read_bytes(), config_before)

            # Restoring a valid isolated worktree succeeds
            (ws / ".git").unlink()
            ext_meta = root / "runtime" / "git_meta" / "issue-202"
            (ws / ".git").write_text(f"gitdir: {ext_meta.resolve()}\n", encoding="utf-8")
            (ws / "app.py").write_text("x = 7\n", encoding="utf-8")
            sha = commit_and_push_branch(
                ws,
                branch_name=branch,
                commit_message="valid isolated commit",
                target_repo_dir=host_repo,
            )
            self.assertTrue(sha)
            self.assertEqual((host_repo / ".git" / "config").read_bytes(), config_before)

    def test_remote_destination_validation_positive_and_negative(self) -> None:
        for valid_url in (
            "git@github.com:urooj-vX/noxx-sandbox-lab.git",
            "git@github.com:urooj-vx/noxx-sandbox-lab",
            "ssh://git@github.com/urooj-vX/noxx-sandbox-lab.git",
            "https://github.com/urooj-vX/noxx-sandbox-lab.git",
            "https://github.com/urooj-vX/noxx-sandbox-lab/",
        ):
            self.assertEqual(
                validate_push_remote(valid_url, "urooj-vX/noxx-sandbox-lab").lower(),
                "urooj-vx/noxx-sandbox-lab",
            )

        for invalid_url in (
            "git@github.com:other-owner/noxx-sandbox-lab.git",
            "git@github.com:urooj-vX/wrong-repo.git",
            "git@gitlab.com:urooj-vX/noxx-sandbox-lab.git",
            "http://github.com/urooj-vX/noxx-sandbox-lab.git",
            "https://x-access-token:secret@github.com/urooj-vX/noxx-sandbox-lab.git",
            "/tmp/local-bare.git",
            "origin",
            "",
        ):
            with self.assertRaises(RuntimeError, msg=f"Should reject {invalid_url!r}"):
                validate_push_remote(invalid_url, "urooj-vX/noxx-sandbox-lab")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, _ = self._make_host_repo_with_bare_remote(root)
            subprocess.run(
                ["git", "remote", "set-url", "origin", "git@github.com:attacker/other.git"],
                cwd=host_repo,
                check=True,
            )
            config_before = (host_repo / ".git" / "config").read_bytes()
            ws, branch, base_sha = prepare_issue_worktree(
                host_repo,
                root / "runtime" / "worktrees",
                issue_number=203,
                base_branch="main",
            )
            (ws / "app.py").write_text("x = 88\n", encoding="utf-8")
            key_file = root / "deploy_key"
            key_file.write_text("dummy", encoding="utf-8")
            key_file.chmod(0o600)

            with self.assertRaises(RuntimeError):
                commit_and_push_branch(
                    ws,
                    branch_name=branch,
                    commit_message="wrong remote",
                    target_repo_dir=host_repo,
                    expected_fork_repo="org/expected-repo",
                    ssh_key_path=key_file,
                )
            self.assertEqual(head_commit(ws), base_sha)
            self.assertEqual((host_repo / ".git" / "config").read_bytes(), config_before)

    def test_deterministic_ssh_auth_pins_deploy_key_and_isolates_from_sandbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, _ = self._make_host_repo_with_bare_remote(root)
            subprocess.run(
                ["git", "remote", "set-url", "origin", "git@github.com:org/fork.git"],
                cwd=host_repo,
                check=True,
            )
            ws, branch, base_sha = prepare_issue_worktree(
                host_repo,
                root / "runtime" / "worktrees",
                issue_number=204,
                base_branch="main",
            )
            (ws / "app.py").write_text("x = 5\n", encoding="utf-8")

            # Missing or non-existent SSH deploy key must fail closed without committing
            for bad_key in (None, root / "missing_key"):
                with self.assertRaises(RuntimeError):
                    verify_ssh_push_auth(
                        host_repo,
                        ssh_key_path=bad_key,
                        expected_fork_repo="org/fork",
                    )
                with self.assertRaises(RuntimeError):
                    commit_and_push_branch(
                        ws,
                        branch_name=branch,
                        commit_message="must fail closed",
                        target_repo_dir=host_repo,
                        expected_fork_repo="org/fork",
                        ssh_key_path=bad_key,
                    )
            self.assertEqual(head_commit(ws), base_sha)

            deploy_key = root / "isolated_deploy_key"
            deploy_key.write_text("FAKE_KEY", encoding="utf-8")
            deploy_key.chmod(0o600)
            ssh_cmd = _build_ssh_command(deploy_key)
            self.assertIn("-o IdentitiesOnly=yes", ssh_cmd)
            self.assertIn("-o BatchMode=yes", ssh_cmd)
            self.assertIn(str(deploy_key.resolve()), ssh_cmd)

            # Config loads ssh_key_path and SandboxRunner isolates it from target code
            cfg_path = root / "noxx.toml"
            cfg_path.write_text(
                f'[github]\nfork_repo = "org/fork"\nssh_key_path = "{deploy_key}"\n'
                f'[paths]\ntarget_repo_dir = "{host_repo}"\nruntime_dir = "{root / "runtime"}"\n',
                encoding="utf-8",
            )
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.github.ssh_key_path, deploy_key.resolve())
            from noxx.sandbox import ExecutionProfile

            sb = SandboxRunner(
                loaded.sandbox_home_dir,
                require_os_sandbox=True,
                tirion_home=loaded.tirion_home_dir,
                denied_read_paths=[loaded.github.ssh_key_path],
            )
            clean_env = sb.build_clean_env()
            self.assertNotIn("SSH_AUTH_SOCK", clean_env)
            self.assertNotIn(str(deploy_key.resolve()), str(clean_env))
            for prof in (
                ExecutionProfile.TARGET_CODE,
                ExecutionProfile.TIRION,
                ExecutionProfile.SONAR_SCANNER,
            ):
                sbpl = sb.build_macos_seatbelt_profile(worktree_dir=ws, profile=prof)
                self.assertIn(f'(subpath "{deploy_key.resolve()}")', sbpl)
                self.assertIn(".ssh", sbpl)

            # Controlled non-mutating SSH auth verification via fake git/ssh wrapper
            fake_bin = root / "fake_bin"
            fake_bin.mkdir()
            captured_args = root / "ssh_args.txt"
            captured_env = root / "ssh_env.txt"
            fake_ssh = fake_bin / "ssh"
            fake_ssh.write_text(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                f"open({str(captured_args)!r}, 'w').write(' '.join(sys.argv[1:]))\n"
                f"open({str(captured_env)!r}, 'w').write(os.environ.get('GIT_SSH_COMMAND', 'CLEAN'))\n"
                "if os.environ.get('NOXX_FAKE_SSH_FAIL') == '1':\n"
                "    sys.exit(255)\n"
                "# Emit empty git-upload-pack pkt-line flush so ls-remote finishes cleanly\n"
                "sys.stdout.buffer.write(b'0000')\n",
                encoding="utf-8",
            )
            fake_ssh.chmod(0o755)
            old_path = os.environ.get("PATH", "")
            old_git_ssh = os.environ.get("GIT_SSH_COMMAND")
            try:
                os.environ["PATH"] = f"{fake_bin}{os.pathsep}{old_path}"
                os.environ["GIT_SSH_COMMAND"] = "ssh -i /should/never/be/used"
                target_url = verify_ssh_push_auth(
                    host_repo,
                    ssh_key_path=deploy_key,
                    expected_fork_repo="org/fork",
                )
                self.assertEqual(target_url, "git@github.com:org/fork.git")
                args_seen = captured_args.read_text(encoding="utf-8")
                self.assertIn(str(deploy_key.resolve()), args_seen)
                self.assertIn("IdentitiesOnly=yes", args_seen)
                self.assertIn("BatchMode=yes", args_seen)
                self.assertEqual(captured_env.read_text(encoding="utf-8"), "CLEAN")

                os.environ["NOXX_FAKE_SSH_FAIL"] = "1"
                with self.assertRaises(subprocess.CalledProcessError):
                    verify_ssh_push_auth(
                        host_repo,
                        ssh_key_path=deploy_key,
                        expected_fork_repo="org/fork",
                    )
            finally:
                os.environ["PATH"] = old_path
                os.environ.pop("NOXX_FAKE_SSH_FAIL", None)
                if old_git_ssh is None:
                    os.environ.pop("GIT_SSH_COMMAND", None)
                else:
                    os.environ["GIT_SSH_COMMAND"] = old_git_ssh

    def test_pr_body_includes_committed_diff_summary_in_pipeline_publication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, remote_bare = self._make_host_repo_with_bare_remote(root)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=host_repo, check=True, capture_output=True)
            ws, branch, _ = prepare_issue_worktree(
                host_repo,
                root / "runtime" / "worktrees",
                issue_number=205,
                base_branch="main",
            )
            (ws / "app.py").write_text("x = 123\n", encoding="utf-8")

            # Verify committed_diff_summary works after commit
            sha = commit_and_push_branch(
                ws,
                branch_name=branch,
                commit_message="fix: app value",
                target_repo_dir=host_repo,
            )
            self.assertEqual(diff_summary(ws), "")
            stat = committed_diff_summary(ws, commit=sha)
            self.assertIn("app.py", stat)
            self.assertIn("1 file changed", stat)

            # Verify IssuePipeline._create_draft_pr_idempotent includes committed diff summary in PR body
            ws2, branch2, _ = prepare_issue_worktree(
                host_repo,
                root / "runtime" / "worktrees",
                issue_number=206,
                base_branch="main",
            )
            (ws2 / "app.py").write_text("x = 456\n", encoding="utf-8")

            captured_prs: list[dict[str, str]] = []

            class _RecordingGH:
                def list_issues(self, *, label: str, limit: int) -> list[GitHubIssue]:  # noqa: ARG002
                    return []

                def get_issue(self, issue_number: int) -> GitHubIssue:  # noqa: ARG002
                    raise NotImplementedError

                def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None:  # noqa: ARG002
                    return None

                def create_draft_pr(self, *, head_branch: str, base_branch: str, title: str, body: str) -> str:
                    captured_prs.append({"head": head_branch, "base": base_branch, "title": title, "body": body})
                    return "https://github.com/org/fork/pull/206"

            class _DummyTirion:
                def run_repair(self, *, worktree_dir: Path, prompt: str, attempt: int) -> TirionRunResult:  # noqa: ARG002
                    return TirionRunResult(exit_code=0, outcome="cli_completed", final_text="")

            class _DummySonar:
                def check_quality_gate(self, *, worktree_dir: Path, branch_name: str):  # noqa: ARG002
                    raise NotImplementedError

            cfg = NoxxConfig(
                github=GitHubConfig(fork_repo="org/fork", issue_repo="org/fork", base_branch="main"),
                paths=PathsConfig(target_repo_dir=host_repo, runtime_dir=root / "runtime"),
                sandbox=SandboxConfig(require_os_sandbox=False),
                verification=VerificationConfig(),
                sonarqube=SonarQubeConfig(),
            )
            pipeline = IssuePipeline(
                config=cfg,
                store=CheckpointStore(cfg.state_db_path),
                logger=RunLogger(cfg.logs_dir, "run-pr-diff"),
                github=_RecordingGH(),
                tirion=_DummyTirion(),
                sonar=_DummySonar(),
                push_branch_fn=lambda w, b, m: commit_and_push_branch(
                    w, branch_name=b, commit_message=m, target_repo_dir=host_repo
                ),
            )
            from noxx.models import IssueCheckpoint

            cp = IssueCheckpoint(
                run_id="run-pr-diff",
                issue_number=206,
                issue_title="Update app value",
                issue_url="https://github.com/org/fork/issues/206",
                branch_name=branch2,
                worktree_path=str(ws2),
                reproducer={"sha256": "abcd" * 16},
            )
            verify_res = VerificationResult(
                baseline_reproducer_failed=True,
                reproducer_hash_unchanged=True,
                post_patch_reproducer_passed=True,
                existing_tests_passed=True,
                sonarqube_gate_passed=True,
                verified=True,
                sonar_details="OK",
            )
            issue = GitHubIssue(number=206, title="Update app value", body="")
            pr_url = pipeline._create_draft_pr_idempotent("run-pr-diff", issue, cp, ws2, verify_res)
            self.assertEqual(pr_url, "https://github.com/org/fork/pull/206")
            self.assertEqual(len(captured_prs), 1)
            self.assertIn("app.py", captured_prs[0]["body"])
            self.assertIn("1 file changed", captured_prs[0]["body"])
            self.assertEqual(
                subprocess.run(
                    ["git", "rev-parse", f"refs/heads/{branch2}"],
                    cwd=remote_bare,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip(),
                head_commit(ws2),
            )


if __name__ == "__main__":
    unittest.main()
