from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from noxx.git_ops import prepare_issue_worktree
from noxx.sandbox import (
    SENSITIVE_ENV_VARS,
    ExecutionProfile,
    SandboxIsolationError,
    SandboxRunner,
)


class SandboxRunnerTests(unittest.TestCase):
    def test_strips_secrets_and_isolates_home_and_per_run_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox_home = root / "sandbox_home"
            runner = SandboxRunner(sandbox_home, require_os_sandbox=False)

            saved = {k: os.environ.get(k) for k in ("GH_TOKEN", "GITHUB_TOKEN", "SONAR_TOKEN")}
            try:
                os.environ["GH_TOKEN"] = "ghp_secret_test"
                os.environ["GITHUB_TOKEN"] = "ghs_secret_test"
                os.environ["SONAR_TOKEN"] = "squ_secret_test"

                result = runner.run(
                    [
                        sys.executable,
                        "-c",
                        (
                            "import json, os; "
                            "print(json.dumps({"
                            "'home': os.environ.get('HOME'), "
                            "'tmpdir': os.environ.get('TMPDIR'), "
                            "'gh': os.environ.get('GH_TOKEN'), "
                            "'github': os.environ.get('GITHUB_TOKEN'), "
                            "'sonar': os.environ.get('SONAR_TOKEN'), "
                            "'git_cfg': os.environ.get('GIT_CONFIG_GLOBAL')"
                            "}))"
                        ),
                    ],
                    cwd=root,
                )
                self.assertEqual(result.returncode, 0)
                self.assertFalse(result.os_sandboxed)
                self.assertIn(str(sandbox_home.resolve()), result.stdout)
                self.assertIn("runs_tmp", result.stdout)
                self.assertNotIn("ghp_secret_test", result.stdout)
                self.assertNotIn("ghs_secret_test", result.stdout)
                self.assertNotIn("squ_secret_test", result.stdout)

                env = runner.build_clean_env()
                for secret_key in SENSITIVE_ENV_VARS:
                    self.assertNotIn(secret_key, env)
                self.assertEqual(env["GIT_CONFIG_GLOBAL"], "/dev/null")
            finally:
                for key, val in saved.items():
                    if val is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = val

    def test_seatbelt_profile_denies_env_wal_shm_host_tmp_and_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worktree = root / "wt"
            worktree.mkdir()
            dotenv = root / ".env"
            dotenv.write_text("SECRET=1\n", encoding="utf-8")
            dotenv_local = root / ".env.local"
            dotenv_local.write_text("SECRET=2\n", encoding="utf-8")
            state_db = root / "state.db"

            runner = SandboxRunner(
                root / "sandbox_home",
                require_os_sandbox=True,
                allow_network=False,
                denied_read_paths=[state_db, dotenv],
            )
            run_tmp = runner.create_run_tmp_dir()
            profile = runner.build_macos_seatbelt_profile(
                worktree_dir=worktree,
                read_only_paths=[root / "reproducers"],
                run_tmp_dir=run_tmp,
            )
            self.assertIn("(deny default)", profile)
            self.assertIn("(deny network*)", profile)
            self.assertIn("(allow file-map-executable", profile)
            self.assertIn('"/System/Cryptexes"', profile)
            self.assertIn('"/System/Volumes/Preboot/Cryptexes"', profile)
            self.assertIn('"/Library/Apple"', profile)
            self.assertIn('(allow file-read-data (literal "/"))', profile)
            # Host /private/tmp and /private/var/folders must NOT be broadly writable
            self.assertNotIn('(subpath "/private/tmp")', profile)
            self.assertNotIn('(subpath "/private/var/folders")', profile)
            self.assertIn(str(run_tmp), profile)
            # Sensitive credentials, .env*, state.db(-wal|-shm), and .git writes are denied
            self.assertIn(".ssh", profile)
            self.assertIn(".config/gh", profile)
            self.assertIn(".tirion", profile)
            self.assertIn(".aws", profile)
            self.assertIn(".netrc", profile)
            self.assertIn(".git-credentials", profile)
            self.assertIn(str(dotenv.resolve()), profile)
            self.assertIn(str(dotenv_local.resolve()), profile)
            self.assertIn(str(state_db.resolve()), profile)
            self.assertIn(str(state_db.resolve().with_name("state.db-wal")), profile)
            self.assertIn(str(state_db.resolve().with_name("state.db-shm")), profile)
            self.assertIn(r'state\.db(-wal|-shm)?$', profile)
            self.assertIn(r'\.env(\..*)?$', profile)
            self.assertIn(f'(deny file-write* (subpath "{worktree.resolve() / ".git"}"))', profile)

    def test_fails_closed_when_sandbox_binary_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = SandboxRunner(
                root / "sandbox_home",
                require_os_sandbox=True,
                sandbox_exec_binary="/nonexistent/sandbox-exec",
            )
            with self.assertRaises(SandboxIsolationError):
                runner.run([sys.executable, "-c", "print('should never run')"], cwd=root)

    def test_fails_closed_when_sandbox_apply_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_sb = root / "fake-sandbox-exec.py"
            fake_sb.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "sys.stderr.write('sandbox-exec: sandbox_apply: Operation not permitted\\n')\n"
                "sys.exit(71)\n",
                encoding="utf-8",
            )
            fake_sb.chmod(0o755)
            runner = SandboxRunner(
                root / "sandbox_home",
                require_os_sandbox=True,
                sandbox_exec_binary=str(fake_sb),
            )
            with self.assertRaises(SandboxIsolationError):
                runner.run([sys.executable, "-c", "print('should never run')"], cwd=root)

    def test_sandbox_runner_timeout_returns_124_and_cleans_run_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runner = SandboxRunner(root / "sandbox_home", require_os_sandbox=False)
            res = runner.run(
                [sys.executable, "-c", "import time; time.sleep(5)"],
                cwd=root,
                timeout_seconds=1,
                profile=ExecutionProfile.TARGET_CODE,
            )
            self.assertTrue(res.timed_out)
            self.assertEqual(res.returncode, 124)
            self.assertEqual(list(runner.runs_tmp_root.iterdir()), [])

    def test_tirion_profile_allows_isolated_workspace_state_db_only_and_keeps_target_strict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worktree = root / "wt"
            worktree.mkdir()
            runtime_state = root / "runtime" / "state.db"
            sandbox_home = root / "sandbox_home"
            dedicated_tirion_home = root / "tirion_home"
            isolated_tirion_dir = dedicated_tirion_home / ".tirion"
            isolated_tirion_dir.mkdir(parents=True)
            runner = SandboxRunner(
                sandbox_home,
                require_os_sandbox=True,
                tirion_home=dedicated_tirion_home,
                denied_read_paths=[runtime_state],
            )
            self.assertFalse(runner.tirion_home.is_relative_to(runner.sandbox_home))
            run_tmp = runner.create_run_tmp_dir()

            for restricted in (
                ExecutionProfile.TARGET_CODE,
                ExecutionProfile.SONAR_SCANNER,
            ):
                restricted_profile = runner.build_macos_seatbelt_profile(
                    worktree_dir=worktree,
                    run_tmp_dir=run_tmp,
                    profile=restricted,
                    tirion_home_dir=isolated_tirion_dir,
                )
                self.assertNotIn("workspaces/[^/]+/state/state", restricted_profile)
                self.assertIn(
                    f'(subpath "{dedicated_tirion_home.resolve()}")',
                    restricted_profile,
                )

            tirion_profile = runner.build_macos_seatbelt_profile(
                worktree_dir=worktree,
                extra_rw_paths=[dedicated_tirion_home],
                run_tmp_dir=run_tmp,
                allow_network_override=True,
                profile=ExecutionProfile.TIRION,
                tirion_home_dir=isolated_tirion_dir,
            )
            self.assertIn("workspaces/[^/]+/state/state", tirion_profile)
            # Isolated workspace state.db allow rule must precede runtime_dir/state.db deny rule
            allow_idx = tirion_profile.index("workspaces/[^/]+/state/state")
            deny_runtime_idx = tirion_profile.index(str(runtime_state.resolve()))
            self.assertLess(allow_idx, deny_runtime_idx)
            # A tirion_home_dir outside dedicated tirion_home must NEVER be whitelisted
            outside_tirion = root / "outside_host_tirion"
            outside_profile = runner.build_macos_seatbelt_profile(
                worktree_dir=worktree,
                run_tmp_dir=run_tmp,
                profile=ExecutionProfile.TIRION,
                tirion_home_dir=outside_tirion,
            )
            self.assertNotIn("workspaces/[^/]+/state/state", outside_profile)

    def test_non_tirion_profiles_fail_closed_on_nested_or_mounted_tirion_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sandbox_home = root / "sandbox_home"
            with self.assertRaises(SandboxIsolationError):
                SandboxRunner(
                    sandbox_home,
                    require_os_sandbox=False,
                    tirion_home=sandbox_home / "tirion_home",
                )

            dedicated = root / "tirion_home"
            runner = SandboxRunner(
                sandbox_home,
                require_os_sandbox=False,
                tirion_home=dedicated,
            )
            for restricted in (
                ExecutionProfile.TARGET_CODE,
                ExecutionProfile.SONAR_SCANNER,
            ):
                with self.assertRaises(SandboxIsolationError):
                    runner.run(
                        [sys.executable, "-c", "print('no')"],
                        cwd=root,
                        extra_rw_paths=[dedicated],
                        profile=restricted,
                    )
                with self.assertRaises(SandboxIsolationError):
                    runner.run(
                        [sys.executable, "-c", "print('no')"],
                        cwd=root,
                        home_override=dedicated,
                        profile=restricted,
                    )

    def test_sonar_scanner_profile_allows_literal_ancestors_without_broad_read_or_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            worktree = root / "rt" / "worktrees" / "issue-1"
            worktree.mkdir(parents=True)
            sandbox_home = root / "rt" / "sandbox_home"
            sonar_home = sandbox_home / "sonar_home"
            sonar_home.mkdir(parents=True)
            tirion_home = root / "rt" / "tirion_home"
            git_meta = root / "rt" / "git_meta"
            state_db = root / "rt" / "state.db"
            dotenv = root / ".env"

            runner = SandboxRunner(
                sandbox_home,
                require_os_sandbox=True,
                allow_network=False,
                tirion_home=tirion_home,
                denied_read_paths=[state_db, dotenv, git_meta],
            )
            run_tmp = runner.create_run_tmp_dir(prefix="sonar_scanner-")
            profile = runner.build_macos_seatbelt_profile(
                worktree_dir=worktree,
                read_only_paths=[Path("/opt/homebrew/bin")],
                extra_rw_paths=[sonar_home],
                run_tmp_dir=run_tmp,
                allow_network_override=True,
                profile=ExecutionProfile.SONAR_SCANNER,
            )

            cur = Path("/")
            for part in worktree.parts[1:-1]:
                cur = cur / part
                self.assertIn(f'(allow file-read-data (literal "{cur}"))', profile)

            self.assertNotIn('(subpath "/private")', profile)
            self.assertNotIn('(subpath "/private/var")', profile)
            self.assertNotIn('(subpath "/private/var/folders")', profile)
            self.assertNotIn('(subpath "/Users")', profile)
            self.assertNotIn('(allow file-read* (literal "/private"))', profile)
            self.assertNotIn('(allow file-write* (subpath "/private"))', profile)

            self.assertIn(f'(deny file-write* (subpath "{worktree / ".git"}"))', profile)
            self.assertIn(f'(subpath "{tirion_home.resolve()}")', profile)
            self.assertIn(f'(subpath "{git_meta.resolve()}")', profile)
            self.assertIn(f'(subpath "{state_db.resolve()}")', profile)
            self.assertIn(f'(subpath "{dotenv.resolve()}")', profile)
            self.assertIn("(allow network*)", profile)

            target_profile = runner.build_macos_seatbelt_profile(
                worktree_dir=worktree,
                run_tmp_dir=run_tmp,
                profile=ExecutionProfile.TARGET_CODE,
            )
            self.assertIn("(deny network*)", target_profile)
            self.assertNotIn(f'(allow file-read-data (literal "{worktree.parent}"))', target_profile)

    def test_sonar_scanner_allows_single_issue_git_meta_ro_without_hooks_writes_or_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = root / "src_repo"
            src.mkdir()
            (src / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main"], cwd=src, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=src, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=src, check=True)
            subprocess.run(["git", "add", "app.py"], cwd=src, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=src, check=True, capture_output=True)

            rt = root / "rt"
            wt, _, _ = prepare_issue_worktree(src, rt / "worktrees", issue_number=1, base_branch="main")
            gm1 = (rt / "git_meta" / "issue-1").resolve()
            gm2 = (rt / "git_meta" / "issue-2").resolve()
            gm2.mkdir(parents=True)
            (gm2 / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (gm2 / "config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")

            sb_home = rt / "sandbox_home"
            sonar_home = sb_home / "sonar_home"
            sonar_home.mkdir(parents=True)
            runner = SandboxRunner(
                sb_home,
                require_os_sandbox=True,
                allow_network=False,
                tirion_home=rt / "tirion_home",
                denied_read_paths=[rt / "git_meta", src],
            )
            run_tmp = runner.create_run_tmp_dir(prefix="sonar_scanner-")
            scanner_prof = runner.build_macos_seatbelt_profile(
                worktree_dir=wt,
                extra_rw_paths=[sonar_home],
                run_tmp_dir=run_tmp,
                allow_network_override=True,
                profile=ExecutionProfile.SONAR_SCANNER,
            )

            # SONAR_SCANNER gets read-only access to single-issue sanitized metadata after deny_subpaths
            deny_marker = f'(subpath "{(rt / "git_meta").resolve()}")'
            self.assertIn(deny_marker, scanner_prof)
            post_deny = scanner_prof.split(deny_marker, 1)[1]
            self.assertIn(f'(literal "{gm1 / "config"}")', post_deny)
            self.assertIn(f'(literal "{gm1 / "HEAD"}")', post_deny)
            self.assertIn(f'(subpath "{gm1 / "objects"}")', post_deny)
            self.assertIn(f'(subpath "{gm1 / "refs"}")', post_deny)
            self.assertIn(f'(deny file-write* (subpath "{gm1}"))', post_deny)
            self.assertIn(f'(subpath "{gm1 / "hooks"}")', post_deny)
            self.assertIn(f'(subpath "{gm1 / "logs"}")', post_deny)
            self.assertIn(f'(literal "{gm1 / "info" / "attributes"}")', post_deny)
            self.assertNotIn(str(gm2), post_deny)

            # TARGET_CODE and TIRION must NEVER get git_meta exceptions
            for other in (ExecutionProfile.TARGET_CODE, ExecutionProfile.TIRION):
                other_prof = runner.build_macos_seatbelt_profile(
                    worktree_dir=wt,
                    run_tmp_dir=run_tmp,
                    profile=other,
                )
                self.assertNotIn(f'(literal "{gm1 / "config"}")', other_prof)

            # Spoofed .git pointer outside expected git_meta/<name> must be rejected
            (wt / ".git").write_text(f"gitdir: {gm2}\n", encoding="utf-8")
            self.assertIsNone(runner._resolve_scanner_git_meta(wt))

    def test_tirion_mutation_lease_profile_is_scoped_exclusively_to_tirion(self) -> None:
        from noxx.sandbox import _resolve_real_home

        real_home = _resolve_real_home()
        app_support = (real_home / "Library" / "Application Support").resolve()
        tirion_app_support = (app_support / "Tirion").resolve()
        lease_dir = (tirion_app_support / "runtime" / "file-mutation-leases-v1").resolve()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            worktree = root / "wt"
            worktree.mkdir()
            repro = root / "repro" / "test_repro.py"
            repro.parent.mkdir()
            repro.write_text("assert True\n", encoding="utf-8")
            sandbox_home = root / "sandbox_home"
            tirion_home = root / "tirion_home"
            iso_tirion = tirion_home / ".tirion"
            iso_tirion.mkdir(parents=True)
            runtime_state = root / "state.db"

            runner = SandboxRunner(
                sandbox_home,
                require_os_sandbox=True,
                allow_network=False,
                tirion_home=tirion_home,
                denied_read_paths=[runtime_state],
            )
            run_tmp = runner.create_run_tmp_dir(prefix="tirion-lease-")

            tirion_prof = runner.build_macos_seatbelt_profile(
                worktree_dir=worktree,
                extra_rw_paths=[tirion_home],
                run_tmp_dir=run_tmp,
                allow_network_override=True,
                profile=ExecutionProfile.TIRION,
                tirion_home_dir=iso_tirion,
            )

            # Exact literal ancestor traversal down to runtime without broad subpath grants
            for anc in (
                real_home,
                real_home / "Library",
                app_support,
                tirion_app_support,
                lease_dir.parent,
            ):
                self.assertIn(f'(allow file-read-data (literal "{anc}"))', tirion_prof)
                self.assertNotIn(f'(allow file-read* (subpath "{anc}"))', tirion_prof)
                self.assertNotIn(f'(allow file-read* file-write* (subpath "{anc}"))', tirion_prof)

            self.assertNotIn(f'(subpath "{real_home / "Library"}")', tirion_prof)
            self.assertNotIn(f'(subpath "{app_support}")', tirion_prof)
            self.assertIn(
                f'(allow file-write-create (literal "{tirion_app_support}") (literal "{lease_dir.parent}"))',
                tirion_prof,
            )
            self.assertIn(f'(allow file-read* file-write* (subpath "{lease_dir}"))', tirion_prof)
            # Host credentials & Noxx state.db remain denied under TIRION
            self.assertIn(f'(subpath "{real_home / ".ssh"}")', tirion_prof)
            self.assertIn(f'(subpath "{real_home / ".tirion"}")', tirion_prof)
            self.assertIn(f'(subpath "{runtime_state.resolve()}")', tirion_prof)

            # TARGET_CODE (normal and reproducer runs) & SONAR_SCANNER must explicitly deny Tirion lease dir
            for name, profile_kind, ro_arg in (
                ("target", ExecutionProfile.TARGET_CODE, None),
                ("reproducer", ExecutionProfile.TARGET_CODE, [repro]),
                ("scanner", ExecutionProfile.SONAR_SCANNER, None),
            ):
                prof = runner.build_macos_seatbelt_profile(
                    worktree_dir=worktree,
                    read_only_paths=ro_arg,
                    run_tmp_dir=run_tmp,
                    profile=profile_kind,
                    tirion_home_dir=iso_tirion,
                )
                self.assertNotIn(str(lease_dir), prof, msg=name)
                self.assertIn(f'(subpath "{tirion_app_support}")', prof, msg=name)
                self.assertIn(f'(subpath "{tirion_home.resolve()}")', prof, msg=name)

            # Fail closed if a non-TIRION profile attempts to mount the mutation-lease dir
            off_runner = SandboxRunner(
                sandbox_home,
                require_os_sandbox=False,
                tirion_home=tirion_home,
            )
            for restricted in (ExecutionProfile.TARGET_CODE, ExecutionProfile.SONAR_SCANNER):
                with self.assertRaises(SandboxIsolationError):
                    off_runner.run(
                        [sys.executable, "-c", "pass"],
                        cwd=worktree,
                        extra_rw_paths=[lease_dir],
                        profile=restricted,
                    )
                with self.assertRaises(SandboxIsolationError):
                    off_runner.run(
                        [sys.executable, "-c", "pass"],
                        cwd=worktree,
                        read_only_paths=[lease_dir],
                        profile=restricted,
                    )


if __name__ == "__main__":
    unittest.main()
