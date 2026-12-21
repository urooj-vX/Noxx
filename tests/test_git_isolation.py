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
    WorktreeAcquisition,
    WorktreeStateError,
    _build_ssh_command,
    acquire_issue_worktree,
    archive_issue_worktree,
    GitPushTransport,
    commit_and_push_branch,
    committed_diff_summary,
    compute_worktree_diff_fingerprint,
    diff_summary,
    has_working_tree_changes,
    head_commit,
    normalize_github_repo_slug,
    prepare_issue_worktree,
    validate_active_worktree_path,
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
                # Real hardened git transport to the local bare remote; Noxx itself commits and validates.
                push_transport=GitPushTransport(target_repo_dir=host_repo),
            )
            from noxx.git_ops import compute_worktree_diff_fingerprint, list_changed_files
            from noxx.models import IssueCheckpoint
            from noxx.publication import build_verification_manifest

            base_sha = head_commit(ws2)
            diff_fp = compute_worktree_diff_fingerprint(ws2)
            changed = list_changed_files(ws2)
            repro_file = cfg.reproducers_dir / "repro_issue_206.py"
            repro_file.parent.mkdir(parents=True, exist_ok=True)
            repro_file.write_text("assert True\n", encoding="utf-8")
            import hashlib as _hl

            repro_sha = _hl.sha256(repro_file.read_bytes()).hexdigest()
            manifest = build_verification_manifest(
                issue_number=206,
                repo="org/fork",
                baseline_commit=base_sha,
                verified_worktree_head=base_sha,
                reproducer_sha256=repro_sha,
                diff_fingerprint=diff_fp,
                changed_files=changed,
                relevant_test_fingerprint="1" * 64,
                full_suite_test_fingerprint="1" * 64,
                sonar_project_key="proj",
                sonar_server_url="https://sonarcloud.io",
                sonar_ce_task_id="ce-206",
                sonar_analysis_id="aid-206",
                sonar_status="OK",
                sonar_revision=base_sha,
            )
            cp = IssueCheckpoint(
                run_id="run-pr-diff",
                issue_number=206,
                issue_title="Update app value",
                issue_url="https://github.com/org/fork/issues/206",
                branch_name=branch2,
                worktree_path=str(ws2),
                baseline_commit=base_sha,
                reproducer={"path": str(repro_file), "sha256": repro_sha},
                verification_manifest=manifest.to_dict(),
            )
            verify_res = VerificationResult(
                baseline_reproducer_failed=True,
                reproducer_hash_unchanged=True,
                post_patch_reproducer_passed=True,
                existing_tests_passed=True,
                sonarqube_gate_passed=True,
                verified=True,
                sonar_details="OK",
                sonar_status="OK",
                sonar_analysis_id="aid-206",
                sonar_ce_task_id="ce-206",
                sonar_project_key="proj",
                sonar_server_url="https://sonarcloud.io",
                sonar_revision=base_sha,
                diff_fingerprint=diff_fp,
                changed_files=changed,
                relevant_test_fingerprint="1" * 64,
                full_suite_test_fingerprint="1" * 64,
                verification_manifest_hash=manifest.manifest_sha256,
                post_patch_commit=base_sha,
            )
            from dataclasses import asdict as _asdict

            cp.verification = _asdict(verify_res)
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

    def test_prepare_issue_worktree_lifecycle_reuse_and_fail_closed_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, _ = self._make_host_repo_with_bare_remote(root)
            other_repo = root / "other_fork"
            other_repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=other_repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "d@e.com"], cwd=other_repo, check=True)
            subprocess.run(["git", "config", "user.name", "D"], cwd=other_repo, check=True)
            (other_repo / "other.py").write_text("y = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=other_repo, check=True)
            subprocess.run(["git", "commit", "-m", "other"], cwd=other_repo, check=True, capture_output=True)

            worktrees_dir = root / "runtime" / "worktrees"
            ws, branch, base_sha = prepare_issue_worktree(
                host_repo,
                worktrees_dir,
                issue_number=301,
                base_branch="main",
                run_id="run-A",
            )
            # 1. Clean reuse with matching repo, base SHA, branch, clean state, and run_id succeeds
            ws_reused, branch_reused, sha_reused = prepare_issue_worktree(
                host_repo,
                worktrees_dir,
                issue_number=301,
                base_branch="main",
                run_id="run-A",
            )
            self.assertEqual(ws_reused, ws)
            self.assertEqual(branch_reused, branch)
            self.assertEqual(sha_reused, base_sha)

            # 2. Earlier run_id fails closed
            with self.assertRaises(WorktreeStateError):
                prepare_issue_worktree(
                    host_repo,
                    worktrees_dir,
                    issue_number=301,
                    base_branch="main",
                    run_id="run-B",
                )

            # 3. Incorrect repository identity fails closed
            with self.assertRaises(WorktreeStateError):
                prepare_issue_worktree(
                    other_repo,
                    worktrees_dir,
                    issue_number=301,
                    base_branch="main",
                    run_id="run-A",
                )

            # 4. Dirty tracked file fails closed and preserves uncommitted edit
            (ws / "app.py").write_text("x = 999\n", encoding="utf-8")
            with self.assertRaises(WorktreeStateError):
                prepare_issue_worktree(
                    host_repo,
                    worktrees_dir,
                    issue_number=301,
                    base_branch="main",
                    run_id="run-A",
                )
            self.assertEqual((ws / "app.py").read_text(encoding="utf-8"), "x = 999\n")

            # 5. Wrong HEAD fails closed (after committing dirty change)
            ext_meta = root / "runtime" / "git_meta" / "issue-301"
            subprocess.run(
                ["git", "--git-dir", str(ext_meta), "--work-tree", str(ws), "add", "app.py"],
                check=True,
            )
            subprocess.run(
                ["git", "--git-dir", str(ext_meta), "--work-tree", str(ws), "commit", "-m", "extra"],
                check=True,
                capture_output=True,
            )
            with self.assertRaises(WorktreeStateError):
                prepare_issue_worktree(
                    host_repo,
                    worktrees_dir,
                    issue_number=301,
                    base_branch="main",
                    run_id="run-A",
                )

            # 6. Explicit archive preserves forensic evidence and allows clean recreation
            archived = archive_issue_worktree(worktrees_dir, issue_number=301, reason="stale_run_A")
            self.assertTrue((archived / "worktree" / "app.py").is_file())
            self.assertFalse(ws.exists())

            ws_fresh, _, _ = prepare_issue_worktree(
                host_repo,
                worktrees_dir,
                issue_number=301,
                base_branch="main",
                run_id="run-B",
            )
            # 7. Untracked file fails closed and preserves evidence
            (ws_fresh / "evidence.txt").write_text("keep-me", encoding="utf-8")
            with self.assertRaises(WorktreeStateError):
                prepare_issue_worktree(
                    host_repo,
                    worktrees_dir,
                    issue_number=301,
                    base_branch="main",
                    run_id="run-B",
                )
            self.assertEqual((ws_fresh / "evidence.txt").read_text(encoding="utf-8"), "keep-me")

    def test_acquire_issue_worktree_lifecycle_across_sequential_dirty_interrupted_and_concurrent_runs(
        self,
    ) -> None:
        import json
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, _ = self._make_host_repo_with_bare_remote(root)
            worktrees_dir = root / "runtime" / "worktrees"

            # 1. Symlinked worktree path is rejected BEFORE .resolve()
            worktrees_dir.mkdir(parents=True)
            external_dir = root / "outside"
            external_dir.mkdir()
            sym_issue = worktrees_dir / "issue-401"
            sym_issue.symlink_to(external_dir)
            with self.assertRaises(WorktreeStateError):
                prepare_issue_worktree(
                    host_repo,
                    worktrees_dir,
                    issue_number=401,
                    base_branch="main",
                    run_id="run-sym",
                )
            with self.assertRaises(WorktreeStateError):
                acquire_issue_worktree(
                    host_repo,
                    worktrees_dir,
                    issue_number=401,
                    base_branch="main",
                    run_id="run-sym",
                )
            sym_issue.unlink()

            # 2. Sequential run IDs + dirty interrupted worktree archival preserves dirty evidence intact
            acq1 = acquire_issue_worktree(
                host_repo,
                worktrees_dir,
                issue_number=402,
                base_branch="main",
                run_id="night-1",
            )
            self.assertEqual(acq1.action, "created")
            (acq1.worktree_path / "app.py").write_text("partial_edit = 1\n", encoding="utf-8")
            (acq1.worktree_path / "scratch.txt").write_text("untracked-evidence\n", encoding="utf-8")

            # Same run_id still fails closed on dirty worktree
            with self.assertRaises(WorktreeStateError):
                acquire_issue_worktree(
                    host_repo,
                    worktrees_dir,
                    issue_number=402,
                    base_branch="main",
                    run_id="night-1",
                )

            # Sequential run_id explicitly archives dirty interrupted worktree intact & starts fresh clean clone
            acq2 = acquire_issue_worktree(
                host_repo,
                worktrees_dir,
                issue_number=402,
                base_branch="main",
                run_id="night-2",
                prior_stage="repair",
            )
            self.assertEqual(acq2.action, "archived_and_created")
            self.assertTrue(acq2.previous_dirty)
            self.assertEqual(acq2.previous_run_id, "night-1")
            self.assertIsNotNone(acq2.archived_path)
            assert acq2.archived_path is not None
            self.assertIn("dirty_prior_run_night-1", acq2.archived_reason)
            self.assertEqual(
                (acq2.archived_path / "worktree" / "app.py").read_text(encoding="utf-8"),
                "partial_edit = 1\n",
            )
            self.assertEqual(
                (acq2.archived_path / "worktree" / "scratch.txt").read_text(encoding="utf-8"),
                "untracked-evidence\n",
            )
            manifest = json.loads((acq2.archived_path / "archive_manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest["dirty"])
            self.assertEqual(manifest["prior_run_id"], "night-1")
            self.assertEqual(manifest["new_run_id"], "night-2")
            # Fresh night-2 worktree is clean at baseline
            self.assertEqual((acq2.worktree_path / "app.py").read_text(encoding="utf-8"), "x = 1\n")
            self.assertFalse((acq2.worktree_path / "scratch.txt").exists())

            # 3. Interrupted incomplete clone stamp (.pending-issue-N.json) from crash allows subsequent run recovery
            meta_root = worktrees_dir.parent / "git_meta"
            broken_wt = worktrees_dir / "issue-403"
            broken_meta = meta_root / "issue-403"
            broken_wt.mkdir()
            broken_meta.mkdir(parents=True)
            (meta_root / ".pending-issue-403.json").write_text(
                json.dumps({"issue_number": 403, "run_id": "crash-run", "target_repo_dir": str(host_repo.resolve())}),
                encoding="utf-8",
            )
            acq3 = acquire_issue_worktree(
                host_repo,
                worktrees_dir,
                issue_number=403,
                base_branch="main",
                run_id="recovery-run",
            )
            self.assertEqual(acq3.action, "archived_and_created")
            self.assertTrue((acq3.worktree_path / "app.py").is_file())

            # 4. Concurrent acquisition for the same issue/run serializes safely without corrupting metadata
            def _worker(_: int) -> WorktreeAcquisition:
                return acquire_issue_worktree(
                    host_repo,
                    worktrees_dir,
                    issue_number=404,
                    base_branch="main",
                    run_id="concurrent-run",
                )

            with ThreadPoolExecutor(max_workers=4) as pool:
                outs = list(pool.map(_worker, range(4)))
            actions = sorted(o.action for o in outs)
            self.assertEqual(actions, ["created", "reused", "reused", "reused"])
            meta_loaded = json.loads(
                (meta_root / "issue-404" / "noxx_worktree_meta.json").read_text(encoding="utf-8")
            )
            self.assertEqual(meta_loaded["run_id"], "concurrent-run")

    def test_worktree_symlink_root_and_interrupted_archival_recovery_idempotency(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, _ = self._make_host_repo_with_bare_remote(root)
            rt = root / "runtime"
            wt_root = rt / "worktrees"

            # 1. Symlinked worktrees_dir itself is rejected BEFORE .resolve() across all helpers
            outside = root / "outside_dir"
            outside.mkdir()
            rt.mkdir(parents=True)
            wt_root.symlink_to(outside)
            for call in (
                lambda: prepare_issue_worktree(host_repo, wt_root, issue_number=501, base_branch="main", run_id="r1"),
                lambda: acquire_issue_worktree(host_repo, wt_root, issue_number=501, base_branch="main", run_id="r1"),
                lambda: archive_issue_worktree(wt_root, issue_number=501, reason="sym"),
                lambda: validate_active_worktree_path(
                    wt_root / "issue-501",
                    worktrees_dir=wt_root,
                    issue_number=501,
                    target_repo_dir=host_repo,
                    run_id="r1",
                ),
            ):
                with self.assertRaises(WorktreeStateError):
                    call()
            wt_root.unlink()

            # 2. Interrupted archival after first move (worktree moved, git_meta still active, status='archiving')
            acq = acquire_issue_worktree(host_repo, wt_root, issue_number=502, base_branch="main", run_id="r-old")
            (acq.worktree_path / "dirty_evidence.txt").write_text("keep-my-diff\n", encoding="utf-8")

            archive_root = rt / "archived_worktrees"
            archive_root.mkdir(parents=True, exist_ok=True)
            partial_dir = archive_root / "issue-502-20261219T000000Z-interrupted"
            partial_dir.mkdir()
            (partial_dir / "archive_manifest.json").write_text(
                json.dumps({"issue_number": 502, "reason": "interrupted", "status": "archiving"}),
                encoding="utf-8",
            )
            (archive_root / ".active-archive-issue-502.json").write_text(
                json.dumps({"issue_number": 502, "archive_dir": str(partial_dir)}),
                encoding="utf-8",
            )
            # Simulate first move completed (`worktree`), second move (`git_meta`) pending
            import shutil

            shutil.move(str(acq.worktree_path), str(partial_dir / "worktree"))

            # Repeated archival recovery completes cleanly, moves git_meta, finalizes manifest, is idempotent
            recovered = archive_issue_worktree(wt_root, issue_number=502, reason="retry_arch")
            self.assertEqual(recovered, partial_dir.resolve())
            self.assertTrue((partial_dir / "worktree" / "dirty_evidence.txt").is_file())
            self.assertTrue((partial_dir / "git_meta" / "HEAD").is_file())
            manifest = json.loads((partial_dir / "archive_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "completed")
            self.assertTrue(manifest["recovered_incomplete_archival"])
            self.assertFalse((archive_root / ".active-archive-issue-502.json").exists())

            # Calling archive_issue_worktree again is idempotent (does not overwrite or clobber)
            again = archive_issue_worktree(wt_root, issue_number=502, reason="retry_arch")
            self.assertEqual(again, partial_dir.resolve())
            self.assertEqual(
                (partial_dir / "worktree" / "dirty_evidence.txt").read_text(encoding="utf-8"),
                "keep-my-diff\n",
            )

            # 3. Interrupted archival right BEFORE final manifest completion (`worktree` + `git_meta` moved,
            #    `.active-archive` pointer still present) recovers cleanly via acquire_issue_worktree
            acq2 = acquire_issue_worktree(host_repo, wt_root, issue_number=503, base_branch="main", run_id="r-a")
            (acq2.worktree_path / "note.txt").write_text("evidence-503\n", encoding="utf-8")
            partial_503 = archive_root / "issue-503-20261219T000000Z-mid"
            partial_503.mkdir()
            shutil.move(str(acq2.worktree_path), str(partial_503 / "worktree"))
            shutil.move(str(rt / "git_meta" / "issue-503"), str(partial_503 / "git_meta"))
            (partial_503 / "archive_manifest.json").write_text(
                json.dumps({"issue_number": 503, "status": "archiving"}),
                encoding="utf-8",
            )
            (archive_root / ".active-archive-issue-503.json").write_text(
                json.dumps({"issue_number": 503, "archive_dir": str(partial_503)}),
                encoding="utf-8",
            )

            acq3 = acquire_issue_worktree(host_repo, wt_root, issue_number=503, base_branch="main", run_id="r-b")
            self.assertEqual(acq3.action, "archived_and_created")
            self.assertEqual(acq3.archived_path, partial_503.resolve())
            self.assertEqual((partial_503 / "worktree" / "note.txt").read_text(encoding="utf-8"), "evidence-503\n")
            self.assertTrue((acq3.worktree_path / "app.py").is_file())
            self.assertFalse((acq3.worktree_path / "note.txt").exists())

            # 4. Existing archive name collision creates suffixed directory without overwriting prior archive
            existing_1 = archive_issue_worktree(wt_root, issue_number=503, reason="same_reason")
            (existing_1 / "marker.txt").write_text("first-archive", encoding="utf-8")
            acq4 = acquire_issue_worktree(host_repo, wt_root, issue_number=503, base_branch="main", run_id="r-c")
            existing_2 = archive_issue_worktree(wt_root, issue_number=503, reason="same_reason")
            self.assertNotEqual(existing_1, existing_2)
            self.assertEqual((existing_1 / "marker.txt").read_text(encoding="utf-8"), "first-archive")

    def test_adversarial_archive_traversal_symlink_git_and_multiprocess_flock(self) -> None:
        import json
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host_repo, _ = self._make_host_repo_with_bare_remote(root)
            rt = root / "runtime"
            wt_root = rt / "worktrees"
            arch_root = rt / "archived_worktrees"
            arch_root.mkdir(parents=True)

            # 1. Path traversal or symlink in .active-archive-issue-N.json MUST fail closed
            outside = root / "outside_escape"
            outside.mkdir()
            (arch_root / ".active-archive-issue-601.json").write_text(
                json.dumps({"issue_number": 601, "archive_dir": str(outside)}),
                encoding="utf-8",
            )
            with self.assertRaises(WorktreeStateError):
                acquire_issue_worktree(host_repo, wt_root, issue_number=601, base_branch="main", run_id="r1")

            sym_arch = arch_root / "sym_dest"
            sym_arch.symlink_to(outside)
            (arch_root / ".active-archive-issue-601.json").write_text(
                json.dumps({"issue_number": 601, "archive_dir": str(sym_arch)}),
                encoding="utf-8",
            )
            with self.assertRaises(WorktreeStateError):
                archive_issue_worktree(wt_root, issue_number=601, reason="sym_arch")
            (arch_root / ".active-archive-issue-601.json").unlink()
            sym_arch.unlink()

            # 2. Real multi-process fcntl.flock acquisition across 3 concurrent child OS processes
            repo_src = str(Path(__file__).resolve().parent.parent / "src")
            worker_code = (
                "import json, pathlib; "
                "from noxx.git_ops import acquire_issue_worktree; "
                f"acq = acquire_issue_worktree(pathlib.Path({str(host_repo)!r}), pathlib.Path({str(wt_root)!r}), "
                "issue_number=602, base_branch='main', run_id='mp-run'); "
                "print(acq.action)"
            )
            env = {**os.environ, "PYTHONPATH": repo_src}
            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", worker_code],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for _ in range(3)
            ]
            actions = []
            for proc in procs:
                out, err = proc.communicate(timeout=20)
                self.assertEqual(proc.returncode, 0, msg=err)
                actions.append(out.strip())
            self.assertEqual(sorted(actions), ["created", "reused", "reused"])

            # 3. validate_active_worktree_path rejects symlinked .git pointer inside active worktree
            ws_602 = wt_root / "issue-602"
            dot_git = ws_602 / ".git"
            dot_git.unlink()
            dot_git.symlink_to(outside)
            with self.assertRaises(WorktreeStateError):
                validate_active_worktree_path(
                    ws_602,
                    worktrees_dir=wt_root,
                    issue_number=602,
                    target_repo_dir=host_repo,
                    run_id="mp-run",
                )


if __name__ == "__main__":
    unittest.main()
