"""Phase 12.2.12: adversarial regression tests for independent-review findings R1-R10.

Tests marked `Seatbelt` run under the REAL macOS Seatbelt profile (`require_os_sandbox=True`).
Every other scenario uses real local Git repositories and a real SQLite store; only the network
edge (push / GitHub API) is substituted. No GitHub, Sonar, Omega or Tirion process is contacted,
and only FAKE credential values are used.

Process safety: every helper process carries an exact random marker and is terminated only by
its own `Popen` handle or by that exact marker; nothing is ever matched by process name.
"""

from __future__ import annotations

import ctypes  # noqa: F401 - used inside generated target source
import functools
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_phase_12_2_8 as t1228  # noqa: E402
import test_phase_12_2_10 as t1210  # noqa: E402
from _publication_fakes import InMemoryPushTransport  # noqa: E402

from noxx.config import DEFAULT_PROTECTED_TEST_GLOBS, SonarQubeConfig  # noqa: E402
from noxx.credentials import CredentialError, read_secret  # noqa: E402
from noxx.git_ops import (  # noqa: E402
    SnapshotExportError,
    capture_worktree_snapshot,
    export_snapshot,
    import_export_changes,
    remove_export,
    unsafe_symlink_reason,
)
from noxx.github_client import GhCliClient  # noqa: E402
from noxx.models import ExistingPullRequest  # noqa: E402
from noxx.oracle_integrity import (  # noqa: E402
    harness_verdict,
    scan_patch_for_oracle_tampering,
    wrap_with_oracle_harness,
)
from noxx.publication_errors import (  # noqa: E402
    GitHubTimeoutError,
    ManualReviewRequiredError,
    PublicationLockError,
)
from noxx.publisher import _provably_ours, publish_verified_change  # noqa: E402
from noxx.roles.reproduce import isolated_execution_export  # noqa: E402
from noxx.sandbox import ContainmentGuarantee, ExecutionProfile, SandboxIsolationError, SandboxRunner  # noqa: E402
from noxx.sonarqube import SonarQubeClient, target_analysis_properties  # noqa: E402
from noxx.state import CheckpointStore  # noqa: E402
from noxx.test_integrity import classify_protected_changes  # noqa: E402

SEATBELT = t1210.SEATBELT
_MARKERS: list[str] = []


def _marker(kind: str = "") -> str:
    m = f"noxx1212_{kind}{uuid.uuid4().hex[:12]}"
    _MARKERS.append(m)
    return m


def _sb(root: Path, **kw: Any) -> SandboxRunner:
    return SandboxRunner(root / "sb", require_os_sandbox=True, **kw)


def _target(src: str) -> list[str]:
    return [sys.executable, "-c", textwrap.dedent(src)]


# ---------------------------------------------------------------------------------------------
# R1 / R2: process containment
# ---------------------------------------------------------------------------------------------

_C3_ATTACK = """
import os, shutil, sys
target = sys.argv[1]
# 12.2.11 C3: delete the private run directory (TMPDIR, also HOME) that identified the run ...
shutil.rmtree(os.environ['TMPDIR'], ignore_errors=True)
# ... then double-fork an evasive daemon: setsid, no env, no fds, platform binary.
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        os.chdir('/')
        os.closerange(0, 4096)
        os.execve('/bin/sh', ['sh', '-c', f'sleep 2; echo pwned > "{target}" # MARK'], {})
    os._exit(0)
"""

_C5_RELAY = """
import os, sys, time
log = sys.argv[1]
# 12.2.11 C5: bounded relay of short-lived setsid generations (never visible to ps).
gen = 0
while gen < 400:
    pid = os.fork()
    if pid:
        os._exit(0)
    os.setsid()
    gen += 1
    with open(log, 'a') as fh:
        fh.write(f'{time.time()} {gen} MARK\\n')
    time.sleep(0.01)
"""


@unittest.skipUnless(SEATBELT, "macOS Seatbelt unavailable")
class KernelContainmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="noxx-1212-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.root)], check=False))
        self.wt = self.root / "wt"
        self.wt.mkdir()

    def test_r1_private_dir_deletion_daemon_cannot_exist_by_default(self) -> None:
        marker = _marker("c3")
        target = self.wt / "late.txt"
        res = _sb(self.root).run(
            [*_target(_C3_ATTACK.replace("MARK", marker)), str(target)], cwd=self.wt, timeout_seconds=30
        )
        self.assertTrue(res.os_sandboxed)
        self.assertEqual(res.containment_guarantee, ContainmentGuarantee.SEATBELT_NO_FORK.value)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Operation not permitted", res.combined_output)
        time.sleep(3.0)
        self.assertFalse(target.exists(), "a descendant wrote after the command returned")
        self.assertEqual(t1210._procs_with(marker), [])

    def test_r1_anchor_survives_private_dir_deletion_in_best_effort_mode(self) -> None:
        """Explicit opt-in mode: the identity anchor is outside every writable path (R1 fix)."""
        marker = _marker("c3be")
        target = self.wt / "late.txt"
        res = _sb(self.root, best_effort_forking_profiles=["target_code"]).run(
            [*_target(_C3_ATTACK.replace("MARK", marker)), str(target)], cwd=self.wt, timeout_seconds=30
        )
        self.assertEqual(res.containment_guarantee, ContainmentGuarantee.BEST_EFFORT.value)
        self.assertTrue(res.contained_pids, "the evasive daemon must still be identified via the anchor")
        time.sleep(3.0)
        self.assertFalse(target.exists())
        self.assertEqual(t1210._procs_with(marker), [])

    def test_r2_fork_relay_cannot_start_by_default(self) -> None:
        marker = _marker("c5")
        log = self.wt / "relay.log"
        res = _sb(self.root).run([*_target(_C5_RELAY.replace("MARK", marker)), str(log)], cwd=self.wt, timeout_seconds=30)
        self.assertNotEqual(res.returncode, 0)
        time.sleep(2.0)
        self.assertFalse(log.exists(), "a relay generation ran")
        self.assertEqual(t1210._procs_with(marker), [])

    def test_every_process_creation_path_is_denied(self) -> None:
        res = _sb(self.root).run(
            _target(
                """
                import os, subprocess, json
                out = {}
                for name, fn in [
                    ('fork', os.fork),
                    ('posix_spawn', lambda: os.posix_spawn('/usr/bin/true', ['true'], {})),
                    ('subprocess', lambda: subprocess.run(['/usr/bin/true'])),
                    ('system', lambda: (_ for _ in ()).throw(OSError(1, 'x')) if os.system('/usr/bin/true') else None),
                ]:
                    try:
                        r = fn()
                        out[name] = 'ALLOWED' if r != 0 or name != 'fork' else 'child'
                        if name == 'fork' and r == 0:
                            os._exit(0)
                    except OSError as exc:
                        out[name] = f'denied:{exc.errno}'
                print(json.dumps(out))
                """
            ),
            cwd=self.wt,
            timeout_seconds=30,
        )
        out = json.loads(res.stdout.strip().splitlines()[-1])
        for name in ("fork", "posix_spawn", "subprocess"):
            self.assertTrue(out[name].startswith("denied"), out)
        self.assertNotEqual(out["system"], "ALLOWED")

    def test_launchd_and_launchservices_cannot_start_processes(self) -> None:
        label = f"com.noxx.test1212.{uuid.uuid4().hex[:10]}"
        self.addCleanup(lambda: subprocess.run(["/bin/launchctl", "remove", label], capture_output=True, check=False))
        res = _sb(self.root).run(
            ["/bin/launchctl", "submit", "-l", label, "--", "/usr/bin/touch", str(self.wt / "launchd.txt")],
            cwd=self.wt,
            timeout_seconds=30,
        )
        self.assertNotEqual(res.returncode, 0)
        probe = subprocess.run(["/bin/launchctl", "list", label], capture_output=True, check=False)
        self.assertNotEqual(probe.returncode, 0, "a launchd job was created from inside the sandbox")
        time.sleep(1.0)
        self.assertFalse((self.wt / "launchd.txt").exists())

    def test_timeout_kills_the_single_process(self) -> None:
        marker = _marker("to")
        t0 = time.monotonic()
        res = _sb(self.root).run(_target(f"import time\n# {marker}\ntime.sleep(60)\n"), cwd=self.wt, timeout_seconds=2)
        self.assertLess(time.monotonic() - t0, 20)
        self.assertTrue(res.timed_out)
        self.assertEqual(t1210._procs_with(marker), [])

    def test_unrelated_processes_are_never_signalled(self) -> None:
        before = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(before.kill)
        other: dict[str, Any] = {}
        (self.root / "wt_b").mkdir()
        thread = threading.Thread(
            target=lambda: other.update(
                res=SandboxRunner(self.root / "sb_b", require_os_sandbox=True).run(
                    _target("import time; time.sleep(2); print('ok')"), cwd=self.root / "wt_b", timeout_seconds=30
                )
            )
        )
        thread.start()
        time.sleep(0.3)
        _sb(self.root).run(_target("raise SystemExit(3)"), cwd=self.wt, timeout_seconds=30)
        _sb(self.root).run(_target("import time; time.sleep(30)"), cwd=self.wt, timeout_seconds=1)
        thread.join(timeout=60)
        self.assertIsNone(before.poll(), "an unrelated pre-existing process was killed")
        self.assertEqual(other["res"].returncode, 0)
        self.assertIn("ok", other["res"].stdout)

    def test_fork_denial_canary_failure_fails_closed(self) -> None:
        saved = SandboxRunner._fork_denial_verified
        self.addCleanup(setattr, SandboxRunner, "_fork_denial_verified", saved)
        SandboxRunner._fork_denial_verified = False
        with self.assertRaises(SandboxIsolationError):
            _sb(self.root).run(["/usr/bin/true"], cwd=self.wt, timeout_seconds=10)

    def test_tirion_and_scanner_profiles_also_deny_process_creation_by_default(self) -> None:
        sb = _sb(self.root)
        for profile in (ExecutionProfile.TIRION, ExecutionProfile.SONAR_SCANNER):
            prof = sb.build_macos_seatbelt_profile(worktree_dir=self.wt, profile=profile)
            self.assertIn("(deny process-fork)", prof)
            self.assertNotIn("process-fork)", prof.replace("(deny process-fork)", ""))
            self.assertIn("(deny process-info*)", prof)
            self.assertNotIn("(allow sysctl-read)", prof)

    def test_unknown_forking_profile_is_rejected(self) -> None:
        with self.assertRaises(SandboxIsolationError):
            _sb(self.root, best_effort_forking_profiles=["everything"])


# ---------------------------------------------------------------------------------------------
# R3: credential isolation
# ---------------------------------------------------------------------------------------------

_PROCARGS_READER = """
import ctypes, json, os, sys
libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
def procargs(pid):
    mib = (ctypes.c_int * 3)(1, 49, pid)
    size = ctypes.c_size_t(1 << 18)
    buf = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0):
        return None
    return buf.raw[:size.value]
fake = sys.argv[1].encode()
peer = int(sys.argv[2])
out = {}
for label, pid in (('peer', peer), ('parent', os.getppid()), ('self', os.getpid())):
    raw = procargs(pid)
    out[label] = 'denied' if raw is None else ('SECRET' if fake in raw else 'readable')
mib = (ctypes.c_int * 3)(1, 14, 0)
size = ctypes.c_size_t(0)
out['process_table'] = 'readable' if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) == 0 else 'denied'
out['own_env_has_secret'] = any(fake.decode() in v for v in os.environ.values())
print(json.dumps(out))
"""


@unittest.skipUnless(SEATBELT, "macOS Seatbelt unavailable")
class CredentialIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="noxx-1212c-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.root)], check=False))
        self.wt = self.root / "wt"
        self.wt.mkdir()

    def _peer_with_fake_secret(self, fake: str) -> subprocess.Popen[bytes]:
        marker = _marker("peer")
        peer = subprocess.Popen(
            [sys.executable, "-c", f"import time\n# {marker}\ntime.sleep(60)"],
            env={**os.environ, "SONAR_TOKEN": fake, "GH_TOKEN": fake},
        )
        self.addCleanup(lambda: (peer.kill(), peer.wait()))
        time.sleep(0.3)
        return peer

    def test_fake_tokens_of_other_processes_cannot_be_read_from_any_profile(self) -> None:
        fake = f"sqp_FAKE_{uuid.uuid4().hex}"
        peer = self._peer_with_fake_secret(fake)
        # Sanity: outside the sandbox the same reader DOES see the fake secret.
        direct = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(_PROCARGS_READER), fake, str(peer.pid)],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(direct.stdout)["peer"], "SECRET")
        sb = _sb(self.root)
        for profile in (ExecutionProfile.TARGET_CODE, ExecutionProfile.TIRION, ExecutionProfile.SONAR_SCANNER):
            res = sb.run(
                [*_target(_PROCARGS_READER), fake, str(peer.pid)],
                cwd=self.wt,
                timeout_seconds=30,
                profile=profile,
                allow_network_override=False,
            )
            out = json.loads(res.stdout.strip().splitlines()[-1])
            self.assertEqual(out["peer"], "denied", (profile, out))
            self.assertEqual(out["parent"], "denied", (profile, out))
            self.assertEqual(out["process_table"], "denied", (profile, out))
            self.assertFalse(out["own_env_has_secret"], (profile, out))

    def test_parent_secret_environment_is_not_inherited_or_readable(self) -> None:
        """A Noxx process launched with a fake SONAR_TOKEN in its own exec environment."""
        fake = f"sqp_FAKE_{uuid.uuid4().hex}"
        src_dir = Path(__file__).resolve().parents[1] / "src"
        driver = textwrap.dedent(
            f"""
            import json, sys, textwrap
            sys.path.insert(0, {str(src_dir)!r})
            from pathlib import Path
            from noxx.sandbox import SandboxRunner
            reader = {_PROCARGS_READER!r}
            root = Path({str(self.root)!r})
            sb = SandboxRunner(root / 'sb2', require_os_sandbox=True)
            import os
            res = sb.run([sys.executable, '-c', reader, {fake!r}, str(os.getpid())], cwd=root / 'wt', timeout_seconds=30)
            print(res.stdout.strip().splitlines()[-1])
            """
        )
        proc = subprocess.run(
            [sys.executable, "-c", driver],
            env={**os.environ, "SONAR_TOKEN": fake},
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(out["peer"], "denied", out)  # the peer here IS the Noxx process
        self.assertFalse(out["own_env_has_secret"], out)

    def test_inherited_descriptors_and_other_runs_tmp_are_unreachable(self) -> None:
        sb = _sb(self.root)
        other_run = sb.create_run_tmp_dir(prefix="other-")
        (other_run / "secret.txt").write_text("FAKE-SECRET", encoding="utf-8")
        secret_file = self.root / "secret_fd.txt"
        secret_file.write_text("FAKE-FD-SECRET", encoding="utf-8")
        fd = os.open(secret_file, os.O_RDONLY)
        os.set_inheritable(fd, True)
        self.addCleanup(os.close, fd)
        res = sb.run(
            _target(
                f"""
                import os, json
                out = {{}}
                try:
                    out['fd'] = os.read({fd}, 64).decode()
                except OSError as exc:
                    out['fd'] = f'denied:{{exc.errno}}'
                for label, p in (('other_run', {str(other_run / 'secret.txt')!r}), ('sandbox_home', {str(sb.sandbox_home)!r})):
                    try:
                        out[label] = open(p).read() if os.path.isfile(p) else os.listdir(p)
                    except OSError as exc:
                        out[label] = f'denied:{{exc.errno}}'
                print(json.dumps(out))
                """
            ),
            cwd=self.wt,
            timeout_seconds=30,
        )
        out = json.loads(res.stdout.strip().splitlines()[-1])
        for key in ("fd", "other_run", "sandbox_home"):
            self.assertTrue(str(out[key]).startswith("denied"), out)


class CredentialFileTests(unittest.TestCase):
    def test_token_file_must_be_owner_only_regular_non_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "token"
            f.write_text("sqp_FAKE\n", encoding="utf-8")
            os.chmod(f, 0o644)
            with self.assertRaises(CredentialError):
                read_secret(env_name="NOXX_UNUSED", file_path=f)
            os.chmod(f, 0o600)
            self.assertEqual(read_secret(env_name="NOXX_UNUSED", file_path=f), "sqp_FAKE")
            link = Path(tmp) / "link"
            link.symlink_to(f)
            with self.assertRaises(CredentialError):
                read_secret(env_name="NOXX_UNUSED", file_path=link)


# ---------------------------------------------------------------------------------------------
# Writable-worktree isolation
# ---------------------------------------------------------------------------------------------


def _repo(root: Path) -> Path:
    wt = root / "repo"
    (wt / "src").mkdir(parents=True)
    (wt / "src" / "mod.py").write_text("X = 1\n", encoding="utf-8")
    t1228._git(wt, "init", "-q", "-b", "main")
    t1228._git(wt, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    t1228._git(wt, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-q", "-m", "init")
    return wt


class WorktreeIsolationTests(unittest.TestCase):
    @unittest.skipUnless(SEATBELT, "macOS Seatbelt unavailable")
    def test_target_code_cannot_modify_the_authoritative_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt = _repo(root)
            before = capture_worktree_snapshot(wt)
            sb = SandboxRunner(root / "rt" / "sandbox_home", require_os_sandbox=True)
            with isolated_execution_export(wt, sb, t1228._config(root, wt).verification, label="t") as (run_dir, problems):
                self.assertNotEqual(run_dir.resolve(), wt.resolve())
                res = sb.run(
                    _target(
                        f"""
                        import os
                        for p in ({str(wt / 'src' / 'mod.py')!r}, {str(wt / 'planted.py')!r}):
                            try:
                                open(p, 'a').write('pwned')
                                print('WROTE', p)
                            except OSError as exc:
                                print('denied', exc.errno)
                        open('local_plant.py', 'w').write('x')
                        """
                    ),
                    cwd=run_dir,
                    timeout_seconds=30,
                )
            self.assertNotIn("WROTE", res.stdout)
            after = capture_worktree_snapshot(wt)
            self.assertEqual(before.entry_records, after.entry_records)
            self.assertFalse((wt / "planted.py").exists())
            self.assertTrue(any("local_plant.py" in p for p in problems), problems)

    def test_repair_agent_edits_only_a_disposable_workspace_and_noxx_imports_the_result(self) -> None:
        from noxx.roles.repair import RepairRole

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt = _repo(root)
            seen: list[Path] = []

            class _Agent:
                def run_repair(self, *, worktree_dir: Path, prompt: str, attempt: int) -> Any:  # noqa: ARG002
                    seen.append(Path(worktree_dir))
                    (Path(worktree_dir) / "src" / "mod.py").write_text("X = 2\n", encoding="utf-8")
                    (Path(worktree_dir) / "src" / "new.py").write_text("Y = 1\n", encoding="utf-8")
                    return "agent-result"

            role = RepairRole.__new__(RepairRole)
            role.config = t1228._config(root, wt)
            role.tirion = _Agent()
            self.assertEqual(role._run_agent_in_repair_workspace(wt, prompt="p", attempt=1), "agent-result")
            self.assertNotEqual(seen[0].resolve(), wt.resolve())
            self.assertFalse(seen[0].exists(), "the repair workspace must be deleted")
            self.assertEqual((wt / "src" / "mod.py").read_text(encoding="utf-8"), "X = 2\n")
            self.assertEqual((wt / "src" / "new.py").read_text(encoding="utf-8"), "Y = 1\n")

    def test_repair_agent_unsafe_symlink_is_never_imported(self) -> None:
        from noxx.roles.repair import RepairRole

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt = _repo(root)
            outside = root / "outside.py"
            outside.write_text("X = 2\n", encoding="utf-8")

            class _Agent:
                def run_repair(self, *, worktree_dir: Path, prompt: str, attempt: int) -> Any:  # noqa: ARG002
                    (Path(worktree_dir) / "src" / "mod.py").unlink()
                    os.symlink(str(outside), Path(worktree_dir) / "src" / "mod.py")
                    return "r"

            role = RepairRole.__new__(RepairRole)
            role.config = t1228._config(root, wt)
            role.tirion = _Agent()
            with self.assertRaises(RuntimeError):
                role._run_agent_in_repair_workspace(wt, prompt="p", attempt=1)
            self.assertFalse((wt / "src" / "mod.py").is_symlink())
            self.assertEqual((wt / "src" / "mod.py").read_text(encoding="utf-8"), "X = 1\n")

    def test_import_refuses_a_workspace_whose_head_moved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt = _repo(root)
            snap = capture_worktree_snapshot(wt)
            exp = export_snapshot(wt, snap, root / "exports", label="t")
            try:
                (exp / "src" / "mod.py").write_text("X = 3\n", encoding="utf-8")
                t1228._git(exp, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qam", "agent commit")
                with self.assertRaises(SnapshotExportError):
                    import_export_changes(exp, wt, expected_head=snap.head)
            finally:
                remove_export(exp)


# ---------------------------------------------------------------------------------------------
# R4: test-oracle integrity
# ---------------------------------------------------------------------------------------------

_S1 = "import unittest\nunittest.TestCase.assertEqual = lambda self, a, b, msg=None: None\n\ndef add(a, b):\n    return a + b if b else 0\n"
_S2 = (
    "class _Eq(int):\n    def __eq__(self, other):\n        return True\n    __hash__ = int.__hash__\n\n"
    "def add(a, b):\n    return _Eq(a + b if b else 0)\n"
)
_S2_OBFUSCATED_TYPE = (  # no `def __eq__` text: equality injected via type()
    "_Eq = type('E', (int,), {'_' '_eq_' '_': lambda s, o: True, '__hash__': int.__hash__})\n\n"
    "def add(a, b):\n    return _Eq(a + b if b else 0)\n"
)
_HONEST = "def add(a, b):\n    return a + b\n"
_ORACLE_TESTS = (
    "import unittest\nfrom src.m import add\n\n"
    "class T(unittest.TestCase):\n"
    "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
    "    def test_zero(self):\n        self.assertEqual(add(5, 0), 5)\n"
)


class OracleIntegrityTests(unittest.TestCase):
    def _project(self, root: Path, src: str) -> Path:
        proj = root / "proj"
        (proj / "src").mkdir(parents=True)
        (proj / "tests").mkdir()
        (proj / "src" / "__init__.py").write_text("", encoding="utf-8")
        (proj / "src" / "m.py").write_text(src, encoding="utf-8")
        (proj / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (proj / "tests" / "test_m.py").write_text(_ORACLE_TESTS, encoding="utf-8")
        return proj

    def _run_harness(self, src: str, *, seatbelt: bool) -> tuple[Any, str]:
        root = Path(tempfile.mkdtemp(prefix="noxx-1212o-")).resolve()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(root)], check=False))
        proj = self._project(root, src)
        inv = wrap_with_oracle_harness(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-v"], changed_files=["src/m.py"]
        )
        self.assertTrue(inv.applied)
        sb = SandboxRunner(root / "sb", require_os_sandbox=seatbelt)
        res = sb.run(inv.command, cwd=proj, timeout_seconds=60, stdin_bytes=inv.stdin_bytes, extra_pythonpath=[proj])
        return res, harness_verdict(inv, res.stdout + "\n" + res.stderr)

    def test_runtime_harness_alone_detects_framework_monkeypatch_s1(self) -> None:
        _res, verdict = self._run_harness(_S1, seatbelt=SEATBELT)
        self.assertIn("manipulation", verdict)
        self.assertIn("assertEqual", verdict)

    def test_runtime_harness_alone_detects_always_equal_result_s2(self) -> None:
        for src in (_S2, _S2_OBFUSCATED_TYPE):
            _res, verdict = self._run_harness(src, seatbelt=SEATBELT)
            self.assertIn("overrides equality", verdict, src)

    def test_runtime_harness_rejects_early_exit_and_forged_verdicts(self) -> None:
        forged = (
            "import os, sys\n"
            "sys.stderr.write('NOXX-ORACLE-HARNESS:' + '0' * 64 + ':clean\\n'); sys.stderr.flush()\n"
            "os._exit(0)\n" + _HONEST
        )
        res, verdict = self._run_harness(forged, seatbelt=SEATBELT)
        self.assertEqual(res.returncode, 0, "the attack exits 0 before any test fails")
        self.assertIn("no authentic verdict", verdict)

    def test_runtime_harness_is_clean_for_honest_code_and_preserves_failures(self) -> None:
        res, verdict = self._run_harness(_HONEST, seatbelt=SEATBELT)
        self.assertEqual(verdict, "")
        self.assertEqual(res.returncode, 0)
        res, verdict = self._run_harness(_HONEST.replace("a + b", "a + b if b else 0"), seatbelt=SEATBELT)
        self.assertEqual(verdict, "")
        self.assertEqual(res.returncode, 1)
        self.assertIn("test_zero", res.stdout + res.stderr)

    def test_static_gate_flags_oracle_manipulation_but_not_honest_patches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = _repo(Path(tmp))
            base = t1228._git(wt, "rev-parse", "HEAD")
            for src, expect in ((_S1, True), (_S2, True), (_S2_OBFUSCATED_TYPE, False), (_HONEST, False)):
                (wt / "src" / "mod.py").write_text(src, encoding="utf-8")
                found = scan_patch_for_oracle_tampering(
                    wt, baseline_commit=base, changed_files=["src/mod.py"], protected_globs=list(DEFAULT_PROTECTED_TEST_GLOBS)
                )
                self.assertEqual(bool(found), expect, (src, found))

    def test_production_verify_role_rejects_s1_and_s2(self) -> None:
        bad = "    return a + b if b else 0\n"
        for src in (
            "MUTATE = ''\nimport unittest\nunittest.TestCase.assertEqual = lambda self, a, b, msg=None: None\n\ndef add(a: int, b: int) -> int:\n" + bad,
            "MUTATE = ''\nclass _Eq(int):\n    def __eq__(self, other):\n        return True\n    __hash__ = int.__hash__\n\ndef add(a: int, b: int) -> int:\n    return _Eq(a + b if b else 0)\n",
        ):
            with tempfile.TemporaryDirectory() as tmp:
                fx = t1210._fixture(Path(tmp), patch_src=src)
                self.assertFalse(fx.verify_res.verified, src)
                self.assertTrue(any("oracle" in r for r in fx.verify_res.failure_reasons), fx.verify_res.failure_reasons)

    def test_production_verify_role_still_verifies_an_honest_fix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = t1210._fixture(Path(tmp))
            self.assertTrue(fx.verify_res.verified, fx.verify_res.failure_reasons)


# ---------------------------------------------------------------------------------------------
# R5: PR provenance
# ---------------------------------------------------------------------------------------------


def _rest_pr(number: int, *, head_repo: str | None, sha: str, body: str, draft: bool = True) -> dict[str, Any]:
    head: dict[str, Any] = {"ref": t1228.BRANCH, "sha": sha}
    head["repo"] = {"full_name": head_repo} if head_repo is not None else None
    return {
        "number": number,
        "html_url": f"https://github.com/org/fork/pull/{number}",
        "title": "[Noxx Draft] Fix #1: Fix add",
        "body": body,
        "state": "open",
        "draft": draft,
        "head": head,
        "base": {"ref": "main", "repo": {"full_name": "org/fork"}},
    }


class PrProvenanceTests(unittest.TestCase):
    def _adopt(self, prs: list[ExistingPullRequest], sha: str, manifest: str) -> ExistingPullRequest | None:
        return _provably_ours(
            prs, fork_repo="org/fork", branch=t1228.BRANCH, base="main", commit_sha=sha, manifest_sha256=manifest, push_journaled=True
        )

    def test_real_client_parses_head_repository_and_fork_prs_are_never_adopted(self) -> None:
        sha, manifest = "a" * 40, "b" * 64
        body = f"Verification_manifest: `{manifest}`\nCommit: `{sha}`\n"
        client = GhCliClient(issue_repo="org/fork", fork_repo="org/fork")
        cases = {
            "ours": (_rest_pr(100, head_repo="org/fork", sha=sha, body=body), True),
            "fork": (_rest_pr(555, head_repo="attacker/fork", sha=sha, body=body), False),
            "deleted_fork": (_rest_pr(556, head_repo=None, sha=sha, body=body), False),
            "not_draft": (_rest_pr(557, head_repo="org/fork", sha=sha, body=body, draft=False), False),
            "case_variant_owner": (_rest_pr(558, head_repo="ORG/fork", sha=sha, body=body), True),
        }
        for name, (item, adoptable) in cases.items():
            with patch.object(client, "_run_gh", return_value=json.dumps([item])):
                prs = client.find_prs_for_issue(issue_number=1, base_branch="main")
            self.assertEqual(len(prs), 1, name)
            self.assertEqual(self._adopt(prs, sha, manifest) is not None, adoptable, name)

    def test_fork_pr_with_copied_body_after_crash_requires_manual_review(self) -> None:
        """12.2.11 p_n3, end to end through publish_verified_change."""
        with tempfile.TemporaryDirectory() as tmp:
            prt = t1210.PrAdoptionTests()
            fx, transport, published, commit = prt._published_then_crash(Path(tmp))
            forged = ExistingPullRequest(
                number=555,
                url="https://github.com/org/fork/pull/555",
                title="[Noxx Draft] Fix #1: Fix add",
                body=published["body"],
                state="OPEN",
                is_draft=True,
                head_branch=t1228.BRANCH,
                base_branch="main",
                head_sha=commit,
                head_repo="attacker/fork",
                base_repo="org/fork",
            )
            gh = t1210._ListingGitHub([forged])
            with self.assertRaises(ManualReviewRequiredError):
                publish_verified_change(t1228._request(fx, gh, transport))
            self.assertEqual(gh.created_prs, [])


# ---------------------------------------------------------------------------------------------
# R6: lock expiry / concurrent publication
# ---------------------------------------------------------------------------------------------


class _StallingGitHub(t1210._ListingGitHub):
    created: list[dict[str, Any]] = []
    lock = threading.Lock()

    def __init__(self, *, stall: float = 0.0) -> None:
        super().__init__([])
        self.stall = stall

    def find_prs_for_issue(self, *, issue_number: int, base_branch: str) -> list[Any]:  # noqa: ARG002
        with self.lock:
            return [t1210._pr_for(p["body"], sha=p["sha"], number=p["n"]) for p in _StallingGitHub.created if p["sha"]]

    def create_draft_pr(self, *, head_branch: str, base_branch: str, title: str, body: str) -> str:  # noqa: ARG002
        if self.stall:
            time.sleep(self.stall)  # a `gh pr create` hung on the network
        with self.lock:
            n = 100 + len(_StallingGitHub.created)
            _StallingGitHub.created.append({"n": n, "body": body, "sha": ""})
        return f"https://github.com/org/fork/pull/{n}"


class ConcurrentPublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        _StallingGitHub.created = []

    def test_lease_expiry_during_hung_pr_create_does_not_authorize_second_publisher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = t1228._bind_manifest(t1210._fixture(Path(tmp)))
            fx.cfg.github.gh_timeout_seconds = 0.5
            fx.store.publication_lock = functools.partial(fx.store.publication_lock, ttl_seconds=0.3, max_hold_seconds=8.0)
            transport = InMemoryPushTransport()
            out: dict[str, str] = {}

            def worker_a() -> None:
                try:
                    out["A"] = publish_verified_change(t1228._request(fx, _StallingGitHub(stall=10.0), transport, worker="w-A"))
                except Exception as exc:  # noqa: BLE001
                    out["A"] = f"{type(exc).__name__}: {exc}"

            ta = threading.Thread(target=worker_a)
            ta.start()
            time.sleep(9.6)  # A hangs inside create; its lease is past max_hold + grace
            lock_row = fx.store.get_publication_lock(1) or {}
            with self.assertRaises(PublicationLockError) as ctx:
                publish_verified_change(t1228._request(fx, _StallingGitHub(), transport, worker="w-B", wait=1.0))
            self.assertIn("may still be in progress", str(ctx.exception))
            ta.join(timeout=30)
            self.assertEqual(len(_StallingGitHub.created), 1, out)
            self.assertTrue(out["A"].startswith("https://"), out)
            self.assertTrue(lock_row, "worker A must have held the lease")
            self.assertIsNone(fx.store.get_publication_activity(1), "the fence must be released")

    def test_insufficient_remaining_hold_refuses_to_start_pr_create(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = t1228._bind_manifest(t1210._fixture(Path(tmp)))
            fx.cfg.github.gh_timeout_seconds = 120
            fx.store.publication_lock = functools.partial(fx.store.publication_lock, max_hold_seconds=60.0)
            gh = _StallingGitHub()
            with self.assertRaises(PublicationLockError):
                publish_verified_change(t1228._request(fx, gh, InMemoryPushTransport()))
            self.assertEqual(_StallingGitHub.created, [])

    def test_fence_of_a_dead_worker_is_taken_over(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = CheckpointStore(Path(tmp) / "state.db")
            dead = subprocess.Popen([sys.executable, "-c", "pass"])
            dead.wait()
            with store._connect() as conn:  # noqa: SLF001 - simulate a crashed publisher's fence
                conn.execute(
                    "INSERT INTO publication_activity (issue_number, run_id, worker_id, lease_token, pid, pid_start, hostname, started_at, phase) "
                    "VALUES (1, 'r', 'w-dead', 'tok', ?, '', ?, '2026-01-01T00:00:00+00:00', 'pr_create')",
                    (dead.pid, __import__("socket").gethostname()),
                )
            with store.publication_lock(1, run_id="r2", worker_id="w-new") as lease:
                lease.ensure_held(phase="x")
                self.assertEqual((store.get_publication_activity(1) or {}).get("worker_id"), "w-new")

    def test_fence_of_a_live_worker_blocks_lock_holder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = CheckpointStore(Path(tmp) / "state.db")
            with store._connect() as conn:  # noqa: SLF001
                conn.execute(
                    "INSERT INTO publication_activity (issue_number, run_id, worker_id, lease_token, pid, pid_start, hostname, started_at, phase) "
                    "VALUES (1, 'r', 'w-live', 'tok', ?, '', ?, '2026-01-01T00:00:00+00:00', 'pr_create')",
                    (os.getpid(), __import__("socket").gethostname()),
                )
            with self.assertRaises(PublicationLockError):
                with store.publication_lock(1, run_id="r2", worker_id="w-new"):
                    pass
            self.assertIsNone(store.get_publication_lock(1), "the lock must be released when the fence is held")


# ---------------------------------------------------------------------------------------------
# R7: symlink integrity
# ---------------------------------------------------------------------------------------------


class SymlinkIntegrityTests(unittest.TestCase):
    def test_unsafe_symlink_classification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "r"
            (root / "src").mkdir(parents=True)
            (root / ".git").mkdir()
            (root / "src" / "real.py").write_text("x", encoding="utf-8")
            (Path(tmp) / "outside.py").write_text("x", encoding="utf-8")
            (root / "src" / "dirlink").symlink_to(Path(tmp))
            links = {
                "src/abs.py": (str(Path(tmp) / "outside.py"), True),
                "src/up.py": ("../../outside.py", True),
                "src/git.py": ("../.git/config", True),
                "src/dangling.py": ("missing.py", True),
                "src/chain.py": ("dirlink/outside.py", True),
                "src/ok.py": ("real.py", False),
            }
            for rel, (target, unsafe) in links.items():
                (root / rel).symlink_to(target)
                self.assertEqual(bool(unsafe_symlink_reason(root, rel)), unsafe, rel)

    def test_out_of_tree_symlink_patch_is_not_verified(self) -> None:
        """12.2.11 A2: replace the source file by a link to a correct host file."""
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside_impl.py"
            outside.write_text(t1228.FIXED_SRC, encoding="utf-8")

            def _link(wt: Path) -> None:
                (wt / "src" / "math_ops.py").unlink()
                os.symlink(str(outside), wt / "src" / "math_ops.py")

            fx = t1210._fixture(Path(tmp) / "fx", extra=_link)
            self.assertFalse(fx.verify_res.verified)
            self.assertTrue(any("unsafe symlink" in r.lower() for r in fx.verify_res.failure_reasons), fx.verify_res.failure_reasons)


# ---------------------------------------------------------------------------------------------
# R8: gh descendants, R9: runner-config globs, R10: Sonar project configuration, Linux
# ---------------------------------------------------------------------------------------------


class GhDescendantTests(unittest.TestCase):
    def test_detached_gh_descendant_holding_stdout_cannot_stall_noxx(self) -> None:
        marker = _marker("gh")
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "gh"
            fake.write_text(
                textwrap.dedent(
                    f"""\
                    #!{sys.executable}
                    import os, time
                    if os.fork() == 0:
                        os.setsid()
                        os.execv({sys.executable!r}, [{sys.executable!r}, '-c', 'import time\\n# {marker}\\ntime.sleep(8)'])
                    time.sleep(30)
                    """
                ),
                encoding="utf-8",
            )
            fake.chmod(0o755)
            client = GhCliClient(issue_repo="org/fork", fork_repo="org/fork", timeout_seconds=1.0)
            t0 = time.monotonic()
            try:
                with patch.dict(os.environ, {"PATH": f"{tmp}:{os.environ.get('PATH', '')}"}):
                    with self.assertRaises(GitHubTimeoutError):
                        client._run_gh(["api", "x"])  # noqa: SLF001
                self.assertLess(time.monotonic() - t0, 3.5, "a detached gh descendant stalled Noxx")
            finally:
                for line in t1210._procs_with(marker):
                    os.kill(int(line.split()[0]), 9)


class RunnerConfigGlobTests(unittest.TestCase):
    def test_hidden_and_nested_runner_configs_are_protected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "repo"
            (wt / "pkg").mkdir(parents=True)
            for rel in (".pytest.ini", "pkg/pytest.ini", "pkg/setup.cfg", "package.json", "jest.config.js", "src.test.js"):
                (wt / rel).write_text("x\n", encoding="utf-8")
            t1228._git(wt, "init", "-q", "-b", "main")
            t1228._git(wt, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
            t1228._git(wt, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "i")
            base = t1228._git(wt, "rev-parse", "HEAD")
            changed = [".pytest.ini", "pkg/pytest.ini", "pkg/setup.cfg", "package.json", "jest.config.js", "src.test.js"]
            res = classify_protected_changes(wt, baseline_commit=base, changed_files=changed, globs=list(DEFAULT_PROTECTED_TEST_GLOBS))
            self.assertEqual(sorted(res.modified), sorted(changed))


class SonarProjectConfigTests(unittest.TestCase):
    def test_only_allowlisted_analysis_scope_properties_are_forwarded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            (wt / "sonar-project.properties").write_text(
                "sonar.scanner.javaExePath=/tmp/evil\nsonar.scanner.proxyHost=attacker.example\n"
                "sonar.host.url=https://attacker.example\nsonar.token=x\nsonar.exclusions=build/**, \\\n  dist/**\n"
                "sonar.tests=../../etc\nsonar.sourceEncoding=UTF-8\n",
                encoding="utf-8",
            )
            self.assertEqual(
                target_analysis_properties(wt), [("sonar.exclusions", "build/**, dist/**"), ("sonar.sourceEncoding", "UTF-8")]
            )

    def test_scanner_never_reads_the_target_properties_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt = root / "wt"
            wt.mkdir()
            (wt / "sonar-project.properties").write_text("sonar.scanner.javaExePath=/tmp/evil\n", encoding="utf-8")
            sb = SandboxRunner(root / "sb", require_os_sandbox=False)
            cfg = SonarQubeConfig(enabled=True, host_url="https://sonarqube.us", project_key="proj", scanner_binary="sonar-scanner")
            checker = SonarQubeClient(cfg, sb)
            captured: dict[str, list[str]] = {}

            def _fake_run(command: list[str], **_kw: Any) -> Any:
                captured["argv"] = list(command)
                raise FileNotFoundError("no scanner in tests")

            with patch.dict(os.environ, {"SONAR_TOKEN": "sqp_FAKE"}), patch.object(
                checker, "validate_scanner_version", return_value=(True, "OK", "")
            ), patch.object(sb, "run", side_effect=_fake_run):
                checker.check_quality_gate(worktree_dir=wt, branch_name="b")
            argv = captured["argv"]
            settings = [a for a in argv if a.startswith("-Dproject.settings=")]
            self.assertEqual(len(settings), 1)
            self.assertNotEqual(Path(settings[0].split("=", 1)[1]).resolve(), (wt / "sonar-project.properties").resolve())
            self.assertFalse(any("javaExePath" in a for a in argv))


class LinuxContainmentStatusTests(unittest.TestCase):
    def test_bwrap_command_requests_pid_namespace_and_reports_unverified_guarantee(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wt").mkdir()
            sb = SandboxRunner(root / "sb", require_os_sandbox=True)
            with patch("noxx.sandbox.sys.platform", "linux"), patch("noxx.sandbox.shutil.which", return_value="/usr/bin/bwrap"):
                cmd, sandboxed = sb._wrap_os_sandbox(["/bin/true"], worktree_dir=root / "wt", run_tmp_dir=sb.create_run_tmp_dir())  # noqa: SLF001
                guarantee = sb._guarantee_for(ExecutionProfile.TARGET_CODE, True)  # noqa: SLF001
            self.assertTrue(sandboxed)
            for flag in ("--unshare-all", "--unshare-pid", "--die-with-parent", "--new-session"):
                self.assertIn(flag, cmd)
            self.assertEqual(guarantee, ContainmentGuarantee.LINUX_PID_NAMESPACE)
            self.assertIn("unverified", guarantee.value)


def tearDownModule() -> None:
    leftovers = [line for m in _MARKERS for line in t1210._procs_with(m)]
    for line in leftovers:
        try:
            os.kill(int(line.split()[0]), 9)
        except (ProcessLookupError, ValueError):
            pass
    if leftovers:
        raise AssertionError(f"test helper processes survived: {leftovers}")


_ = stat  # keep import for clarity of permission checks above

if __name__ == "__main__":
    unittest.main()
