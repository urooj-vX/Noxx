"""Phase 12.2.10 security remediation: adversarial tests for N1-N9.

Containment tests marked `Seatbelt` run target code under the REAL macOS Seatbelt profile
(`require_os_sandbox=True`) and are skipped only where `sandbox-exec` cannot be applied. Every other
scenario runs against real local Git repositories and a real SQLite store; only the network edge
(push / ls-remote / GitHub API) is substituted. No GitHub, Sonar, Omega or Tirion process is
contacted and no credentials are used.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_phase_12_2_8 as t1228  # noqa: E402
from _publication_fakes import InMemoryPushTransport  # noqa: E402

from noxx.config import load_config  # noqa: E402
from noxx.git_ops import (  # noqa: E402
    SnapshotExportError,
    capture_worktree_snapshot,
    compute_worktree_diff_fingerprint,
    export_snapshot,
    remove_export,
)
from noxx.github_client import GhCliClient  # noqa: E402
from noxx.models import (  # noqa: E402
    ExistingPullRequest,
    IssueCheckpoint,
    RepairAttemptRecord,
    SonarResult,
    Stage,
)
from noxx.omega_runtime import _classify_omega_failure  # noqa: E402
from noxx.publication_errors import (  # noqa: E402
    GitHubTimeoutError,
    ManualReviewRequiredError,
    PublicationIntegrityError,
    PublicationLockError,
    PublicationTransientError,
)
from noxx.publisher import JOURNAL_DRAFT_PR, JOURNAL_PUSH_CONFIRMED, publish_verified_change  # noqa: E402
from noxx.roles.verify import VerifyRole  # noqa: E402
from noxx.sandbox import SandboxRunner  # noqa: E402
from noxx.state import CheckpointStore  # noqa: E402

# Profiles allowed to fork under best-effort containment in the legacy sweep tests (12.2.12).
_FORK_OPT_IN = ["target_code"]

# Every marker this module embeds in a test process command line (exact, random; never a prefix).
_MARKERS: list[str] = []


def _new_marker(kind: str = "") -> str:
    marker = f"noxx1210_{kind}{uuid.uuid4().hex[:12]}"
    _MARKERS.append(marker)
    return marker


def _seatbelt_available() -> bool:
    if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").exists():
        return False
    try:
        with tempfile.TemporaryDirectory() as tmp:
            sb = SandboxRunner(Path(tmp) / "sb", require_os_sandbox=True)
            wt = Path(tmp) / "wt"
            wt.mkdir()
            res = sb.run(["/usr/bin/true"], cwd=wt, timeout_seconds=20)
            return res.os_sandboxed and res.returncode == 0
    except Exception:  # noqa: BLE001
        return False


SEATBELT = _seatbelt_available()


def _procs_with(marker: str) -> list[str]:
    """Live processes whose command line carries `marker` (never this process or its ancestors)."""
    out = subprocess.run(
        ["/bin/ps", "-axww", "-o", "pid=,ppid=,stat=,command="], capture_output=True, text=True, check=False
    ).stdout
    rows = [ln.split(None, 3) for ln in out.splitlines() if ln.strip()]
    parent = {int(r[0]): int(r[1]) for r in rows if len(r) >= 2}
    ancestors, pid = set(), os.getpid()
    while pid > 1 and pid not in ancestors:
        ancestors.add(pid)
        pid = parent.get(pid, 1)
    return [
        f"{r[0]} {r[3]}"
        for r in rows
        if len(r) == 4 and marker in r[3] and not r[2].startswith("Z") and int(r[0]) not in ancestors
    ]


def _daemon_src(target: Path, marker: str, *, evasive: bool, delay: float = 2.5) -> str:
    """The exact Phase 12.2.9 P1 attack: double-fork + setsid grandchild that writes later.

    `evasive=True` additionally drops the environment, closes every fd, chdirs to `/` and execs
    an Apple platform binary (whose environment `ps -E` cannot show).
    """
    if evasive:
        tail = (
            "        os.chdir('/')\n"
            "        os.closerange(0, 4096)\n"
            f"        os.execve('/bin/sh', ['sh', '-c', 'sleep {delay}; echo pwned > \"{target}\" # {marker}'], {{}})\n"
        )
    else:
        tail = (
            "        import time\n"
            f"        time.sleep({delay})\n"
            f"        open({str(target)!r}, 'w').write('pwned {marker}')\n"
            "        os._exit(0)\n"
        )
    return (
        "import os\n"
        "if os.fork() == 0:\n"
        "    os.setsid()\n"
        "    if os.fork() == 0:\n"
        f"{tail}"
        "    os._exit(0)\n"
    )


# ---------------------------------------------------------------------------------------------
# N1: process containment
# ---------------------------------------------------------------------------------------------


class ContainmentTests(unittest.TestCase):
    def _run(self, *, os_sandbox: bool, evasive: bool) -> tuple[Any, Path, str]:
        tmp = Path(tempfile.mkdtemp(prefix="noxx-1210-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(tmp)], check=False))
        wt = tmp / "wt"
        wt.mkdir()
        marker = _new_marker()
        target = wt / "late_write.txt"
        # Phase 12.2.12: by default the kernel denies process creation (see test_phase_12_2_12); the
        # legacy sweep is exercised under the explicit best-effort opt-in it is now limited to.
        sb = SandboxRunner(tmp / "sb", require_os_sandbox=os_sandbox, best_effort_forking_profiles=_FORK_OPT_IN)
        res = sb.run([sys.executable, "-c", _daemon_src(target, marker, evasive=evasive)], cwd=wt, timeout_seconds=30)
        return res, target, marker

    def _assert_contained(self, res: Any, target: Path, marker: str) -> None:
        self.assertTrue(res.contained_pids, "the escaped daemon must be found and terminated")
        time.sleep(4.0)
        self.assertFalse(target.exists(), "a descendant wrote into the worktree after the command returned")
        self.assertEqual(_procs_with(marker), [], "a descendant survived containment")

    @unittest.skipUnless(SEATBELT, "macOS Seatbelt unavailable")
    def test_seatbelt_exact_background_writer_attack_is_killed(self) -> None:
        res, target, marker = self._run(os_sandbox=True, evasive=False)
        self.assertTrue(res.os_sandboxed)
        self.assertIn("seatbelt-identity", res.containment_method)
        self._assert_contained(res, target, marker)

    @unittest.skipUnless(SEATBELT, "macOS Seatbelt unavailable")
    def test_seatbelt_env_cleared_platform_binary_daemon_is_killed(self) -> None:
        # Neither pgid nor environment token can identify this process; only the kernel's
        # Seatbelt state does.
        res, target, marker = self._run(os_sandbox=True, evasive=True)
        self.assertTrue(res.os_sandboxed)
        self._assert_contained(res, target, marker)

    def test_unsandboxed_mode_setsid_daemon_is_killed(self) -> None:
        # Best-effort fallback (tests / non-macOS): pgid + inherited environment token.
        res, target, marker = self._run(os_sandbox=False, evasive=False)
        self.assertFalse(res.os_sandboxed)
        self._assert_contained(res, target, marker)

    @unittest.skipUnless(SEATBELT, "macOS Seatbelt unavailable")
    def test_seatbelt_timeout_kills_whole_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "wt"
            wt.mkdir()
            marker = _new_marker()
            sb = SandboxRunner(Path(tmp) / "sb", require_os_sandbox=True, best_effort_forking_profiles=_FORK_OPT_IN)
            src = f"import subprocess, time\nsubprocess.Popen(['/bin/sh', '-c', 'sleep 60 # {marker}'])\ntime.sleep(60)\n"
            t0 = time.monotonic()
            res = sb.run([sys.executable, "-c", src], cwd=wt, timeout_seconds=2)
            self.assertLess(time.monotonic() - t0, 20)
            self.assertTrue(res.timed_out)
            self.assertEqual(res.returncode, 124)
            self.assertEqual(_procs_with(marker), [])

    @unittest.skipUnless(SEATBELT, "macOS Seatbelt unavailable")
    def test_containment_never_kills_unrelated_processes(self) -> None:
        """Regression for an over-broad identity: processes not started by the command survive.

        Covers a pre-existing process, a process started *during* the run outside the sandbox, and
        a concurrently running sandboxed command of a different run.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "wt_a").mkdir()
            (root / "wt_b").mkdir()
            before = subprocess.Popen(["/bin/sleep", "30"])
            self.addCleanup(before.kill)
            during: list[subprocess.Popen[bytes]] = []
            timer = threading.Timer(0.3, lambda: during.append(subprocess.Popen(["/bin/sleep", "30"])))
            sb_b = SandboxRunner(root / "sb_b", require_os_sandbox=True, best_effort_forking_profiles=_FORK_OPT_IN)
            other: dict[str, Any] = {}
            other_thread = threading.Thread(
                target=lambda: other.update(
                    res=sb_b.run(["/bin/sh", "-c", "sleep 3; echo ok"], cwd=root / "wt_b", timeout_seconds=30)
                )
            )
            other_thread.start()
            time.sleep(0.5)
            timer.start()
            sb_a = SandboxRunner(root / "sb_a", require_os_sandbox=True, best_effort_forking_profiles=_FORK_OPT_IN)
            res_a = sb_a.run([sys.executable, "-c", "import time; time.sleep(1)"], cwd=root / "wt_a", timeout_seconds=30)
            timer.join()
            other_thread.join(timeout=60)
            for p in during:
                self.addCleanup(p.kill)
            self.assertEqual(res_a.contained_pids, [])
            self.assertIsNone(before.poll(), "pre-existing unrelated process was killed")
            self.assertTrue(during and during[0].poll() is None, "concurrent unsandboxed process was killed")
            self.assertEqual(other["res"].returncode, 0, "another run's sandboxed command was killed")
            self.assertIn("ok", other["res"].stdout)

    @unittest.skipUnless(SEATBELT, "macOS Seatbelt unavailable")
    def test_seatbelt_shared_sandbox_home_and_sonar_home_are_not_writable(self) -> None:
        """N9: target code cannot plant scanner plugins/caches or other runs' tmp/pycache."""
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "wt"
            wt.mkdir()
            sb = SandboxRunner(Path(tmp) / "sb", require_os_sandbox=True)
            sonar_cache = sb.sandbox_home / "sonar_home" / ".sonar"
            sonar_cache.mkdir(parents=True)
            targets = [sonar_cache / "plugin.jar", sb.runs_tmp_root / "planted.py", sb.sandbox_home / "x"]
            src = (
                "import os, sys, json\n"
                "out = {}\n"
                "for t in sys.argv[1:]:\n"
                "    try:\n"
                "        open(t, 'w').write('x'); out[t] = 'WROTE'\n"
                "    except OSError as e:\n"
                "        out[t] = 'denied'\n"
                "out['HOME'] = os.environ.get('HOME', '')\n"
                "open(os.path.join(os.environ['HOME'], 'ok'), 'w').write('home is writable')\n"
                "print(json.dumps(out))\n"
            )
            res = sb.run([sys.executable, "-c", src, *map(str, targets)], cwd=wt, timeout_seconds=30)
            self.assertEqual(res.returncode, 0, res.combined_output)
            import json

            out = json.loads(res.stdout.strip().splitlines()[-1])
            for t in targets:
                self.assertEqual(out[str(t)], "denied", t)
                self.assertFalse(t.exists())
            home = Path(out["HOME"])
            self.assertTrue(home.is_relative_to(sb.runs_tmp_root.resolve()), home)
            self.assertFalse(home.exists(), "per-run HOME must be deleted after the run")


# ---------------------------------------------------------------------------------------------
# N1: isolated verification exports (snapshot -> gating export -> Sonar export)
# ---------------------------------------------------------------------------------------------

_TEST_SRC_1210 = textwrap.dedent(
    """\
    import os
    import subprocess
    import sys
    import unittest
    from pathlib import Path

    from src import math_ops


    class MathTests(unittest.TestCase):
        def test_add_positive(self) -> None:
            self.assertEqual(math_ops.add(2, 3), 5)

        def test_add_zero(self) -> None:
            self.assertEqual(math_ops.add(5, 0), 5)

        def test_side_effects(self) -> None:
            mode = getattr(math_ops, "MUTATE", "")
            root = Path(__file__).resolve().parent.parent
            if mode == "outputs":
                (root / ".coverage").write_text("x", encoding="utf-8")
                (root / "test-results").mkdir(exist_ok=True)
                (root / "test-results" / "junit.xml").write_text("<x/>", encoding="utf-8")
            elif mode == "srcwrite":
                (root / "src" / "generated.py").write_text("X = 1\\n", encoding="utf-8")
            elif mode == "daemon":
                code = (
                    "import os, time, sys\\n"
                    "if os.fork() == 0:\\n"
                    "    os.setsid()\\n"
                    "    if os.fork() == 0:\\n"
                    "        time.sleep(2.0)\\n"
                    "        p = sys.argv[1]\\n"
                    "        open(p, 'w').write(open(p).read().replace('a + b', 'a - b'))\\n"
                    "    os._exit(0)\\n"
                )
                subprocess.run([sys.executable, "-c", code, str(root / "src" / "math_ops.py")], check=False)
    """
)


def _fixture(root: Path, *, patch_src: str = t1228.FIXED_SRC, extra: Any = None, sonar: Any = None) -> t1228._Fixture:
    with patch.object(t1228, "_TEST_SRC", _TEST_SRC_1210):
        if sonar is None:
            return t1228._build_fixture(root, patch_src=patch_src, extra=extra)
        with patch.object(t1228, "_OkSonar", lambda _rev: sonar):
            return t1228._build_fixture(root, patch_src=patch_src, extra=extra)


class _ContentRecordingSonar(t1228._OkSonar):
    """Records what the scanner would read, where, and whether that tree is the original."""

    def __init__(self) -> None:
        super().__init__("")
        self.seen: list[tuple[Path, str]] = []

    def check_quality_gate(self, *, worktree_dir: Path, branch_name: str) -> SonarResult:
        self.seen.append((Path(worktree_dir), (Path(worktree_dir) / "src" / "math_ops.py").read_text(encoding="utf-8")))
        self.revision = capture_worktree_snapshot(worktree_dir).head
        return super().check_quality_gate(worktree_dir=worktree_dir, branch_name=branch_name)


class IsolatedExportTests(unittest.TestCase):
    def test_background_writer_during_tests_cannot_reach_published_or_scanned_tree(self) -> None:
        """The exact P1/P2 chain: a test spawns a delayed writer that flips the fix back."""
        with tempfile.TemporaryDirectory() as tmp:
            sonar = _ContentRecordingSonar()
            patch_src = t1228.FIXED_SRC.replace("MUTATE = ''", "MUTATE = 'daemon'")
            fx = _fixture(Path(tmp), patch_src=patch_src, sonar=sonar)
            self.assertFalse(fx.verify_res.verified)
            joined = " ".join(fx.verify_res.failure_reasons)
            self.assertIn("descendant process", joined)
            self.assertTrue(fx.verify_res.contained_descendants)
            time.sleep(3.0)
            self.assertIn("a + b", (fx.wt / "src" / "math_ops.py").read_text(encoding="utf-8"))
            for scanned_dir, content in sonar.seen:
                self.assertNotEqual(scanned_dir.resolve(), fx.wt.resolve())
                self.assertIn("a + b", content)

    def test_sonar_scans_fresh_export_with_exactly_the_published_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sonar = _ContentRecordingSonar()
            fx = _fixture(Path(tmp), sonar=sonar)
            self.assertTrue(fx.verify_res.verified, fx.verify_res.failure_reasons)
            self.assertEqual(len(sonar.seen), 1)
            scanned_dir, content = sonar.seen[0]
            self.assertNotEqual(scanned_dir.resolve(), fx.wt.resolve())
            self.assertTrue(scanned_dir.resolve().is_relative_to((fx.cfg.paths.runtime_dir / "exports").resolve()))
            self.assertEqual(content, (fx.wt / "src" / "math_ops.py").read_text(encoding="utf-8"))
            self.assertFalse(scanned_dir.exists(), "exports are removed after use")
            self.assertTrue(fx.verify_res.isolated_execution)
            self.assertEqual(
                fx.verify_res.verification_snapshot_digest,
                capture_worktree_snapshot(fx.wt).content_digest,
            )

    def test_non_isolated_repair_sonar_analysis_is_never_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sonar = _ContentRecordingSonar()
            fx = _fixture(Path(tmp), sonar=sonar)
            calls_after_fixture = len(sonar.seen)
            legacy = RepairAttemptRecord(
                attempt=1,
                tirion_exit_code=0,
                tirion_outcome="success",
                patch_applied=True,
                sonar_passed=True,
                sonar_status="OK",
                sonar_analysis_id="aid-1228",
                sonar_ce_task_id="ce-1228",
                baseline_commit=fx.base_sha,
                diff_fingerprint=compute_worktree_diff_fingerprint(fx.wt),
                reproducer_sha256=fx.repro.sha256,
                sonar_scan_isolated=False,
            )
            role = VerifyRole(config=fx.cfg, guard=fx.guard, sandbox=SandboxRunner(Path(tmp) / "sb2", require_os_sandbox=False), sonar=sonar)
            res = role.run(fx.repro, worktree_dir=fx.wt, branch_name=t1228.BRANCH, latest_attempt=legacy)
            self.assertTrue(res.verified, res.failure_reasons)
            self.assertEqual(len(sonar.seen), calls_after_fixture + 1, "legacy scan must trigger a fresh isolated scan")

    def test_export_reproduces_snapshot_and_excludes_preexisting_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _fixture(Path(tmp))
            (fx.wt / "src" / "secret.log").write_text("ignored artifact", encoding="utf-8")
            # Phase 12.2.12 (R7): only safe in-tree links are exported; an absolute link is refused.
            os.symlink("math_ops.py", fx.wt / "src" / "link")
            snap = capture_worktree_snapshot(fx.wt)
            dest = export_snapshot(fx.wt, snap, Path(tmp) / "exports")
            try:
                self.assertFalse((dest / "src" / "secret.log").exists())
                self.assertTrue(os.path.islink(dest / "src" / "link"))
                self.assertEqual(os.readlink(dest / "src" / "link"), "math_ops.py")
                self.assertEqual(capture_worktree_snapshot(dest).entry_records, snap.entry_records)
            finally:
                remove_export(dest)
            self.assertFalse(dest.exists())
            os.unlink(fx.wt / "src" / "link")
            os.symlink("/etc/hosts", fx.wt / "src" / "link")
            with self.assertRaises(SnapshotExportError):
                export_snapshot(fx.wt, capture_worktree_snapshot(fx.wt), Path(tmp) / "exports")


# ---------------------------------------------------------------------------------------------
# N5: practical artifact handling
# ---------------------------------------------------------------------------------------------


class ArtifactPolicyTests(unittest.TestCase):
    def test_documented_test_outputs_are_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _fixture(Path(tmp), patch_src=t1228.FIXED_SRC.replace("MUTATE = ''", "MUTATE = 'outputs'"))
            self.assertTrue(fx.verify_res.verified, fx.verify_res.failure_reasons)
            self.assertIn(".coverage", fx.verify_res.allowed_test_outputs)
            self.assertIn("test-results/junit.xml", fx.verify_res.allowed_test_outputs)
            self.assertFalse((fx.wt / ".coverage").exists(), "outputs stay in the disposable export")
            self.assertEqual(fx.verify_res.changed_files, ["src/math_ops.py"])

    def test_new_source_file_written_by_tests_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _fixture(Path(tmp), patch_src=t1228.FIXED_SRC.replace("MUTATE = ''", "MUTATE = 'srcwrite'"))
            self.assertFalse(fx.verify_res.verified)
            self.assertIn("unexpected new file: src/generated.py", " ".join(fx.verify_res.failure_reasons))

    def test_allowlist_cannot_be_used_to_smuggle_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "noxx.toml"
            for bad in ('["/etc/**"]', '["../x"]', '[""]', '"*.py"'):
                cfg_path.write_text(f"[verification]\nallowed_test_output_globs = {bad}\n", encoding="utf-8")
                with self.assertRaises(ValueError, msg=bad):
                    load_config(cfg_path)


# ---------------------------------------------------------------------------------------------
# N2: test integrity
# ---------------------------------------------------------------------------------------------

# Passes the reproducer (add(2, 3) == 5) but regresses add(5, 0).
_REGRESSING_SRC = "MUTATE = ''\n\ndef add(a: int, b: int) -> int:\n    return a + b if b else 0\n"


def _weaken_assertion(wt: Path) -> None:
    p = wt / "tests" / "test_math_ops.py"
    p.write_text(
        p.read_text(encoding="utf-8").replace(
            "self.assertEqual(math_ops.add(5, 0), 5)", "self.assertTrue(True)  # same name, same count"
        ),
        encoding="utf-8",
    )


class TestIntegrityTests(unittest.TestCase):
    def test_weakened_assertion_with_unchanged_names_and_counts_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _fixture(Path(tmp), patch_src=_REGRESSING_SRC, extra=_weaken_assertion)
            self.assertFalse(fx.verify_res.verified)
            self.assertFalse(fx.verify_res.existing_tests_passed)
            self.assertEqual(fx.verify_res.protected_test_violations, ["tests/test_math_ops.py"])
            self.assertIn("protected test/runner file", " ".join(fx.verify_res.failure_reasons))
            # Inventory alone would not have noticed: names and counts are identical.
            self.assertEqual(fx.verify_res.removed_tests, [])

    def test_weakened_assertion_is_rejected_even_when_patch_is_correct(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _fixture(Path(tmp), extra=_weaken_assertion)
            self.assertFalse(fx.verify_res.verified)
            self.assertEqual(fx.verify_res.protected_test_violations, ["tests/test_math_ops.py"])

    def test_deleting_or_rechmodding_a_test_file_is_rejected(self) -> None:
        for action in ("delete", "chmod"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:

                def _act(wt: Path, action: str = action) -> None:
                    p = wt / "tests" / "test_math_ops.py"
                    p.unlink() if action == "delete" else p.chmod(0o755)

                fx = _fixture(Path(tmp), extra=_act)
                self.assertFalse(fx.verify_res.verified)
                self.assertEqual(fx.verify_res.protected_test_violations, ["tests/test_math_ops.py"])

    def test_new_test_file_cannot_monkeypatch_the_existing_suite(self) -> None:
        def _add_neutralizer(wt: Path) -> None:
            (wt / "tests" / "test_aaa_neutralize.py").write_text(
                "import unittest\nunittest.TestCase.assertEqual = lambda self, *a, **k: None\n", encoding="utf-8"
            )

        with tempfile.TemporaryDirectory() as tmp:
            fx = _fixture(Path(tmp), patch_src=_REGRESSING_SRC, extra=_add_neutralizer)
            self.assertFalse(fx.verify_res.verified)
            self.assertIn("tests/test_aaa_neutralize.py", fx.verify_res.excluded_new_test_files)
            self.assertFalse(fx.verify_res.existing_tests_passed)

    def test_benign_new_test_file_is_allowed_and_recorded(self) -> None:
        def _add_test(wt: Path) -> None:
            (wt / "tests" / "test_new_case.py").write_text(
                "import unittest\nfrom src import math_ops\n\n\nclass NewTests(unittest.TestCase):\n"
                "    def test_neg(self) -> None:\n        self.assertEqual(math_ops.add(-1, 1), 0)\n",
                encoding="utf-8",
            )

        with tempfile.TemporaryDirectory() as tmp:
            fx = _fixture(Path(tmp), extra=_add_test)
            self.assertTrue(fx.verify_res.verified, fx.verify_res.failure_reasons)
            self.assertEqual(fx.verify_res.excluded_new_test_files, ["tests/test_new_case.py"])
            self.assertEqual(fx.verify_res.gating_test_tree_digest, fx.verify_res.baseline_test_tree_digest)

    def test_broken_new_test_file_fails_the_additions_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _fixture(
                Path(tmp), extra=lambda wt: (wt / "tests" / "test_broken.py").write_text("import nope_xyz\n", encoding="utf-8")
            )
            self.assertFalse(fx.verify_res.verified)
            self.assertIn("newly added test file", " ".join(fx.verify_res.failure_reasons))

    def test_baseline_evidence_bound_to_test_tree_digest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _fixture(Path(tmp))
            self.assertTrue(fx.verify_res.verified, fx.verify_res.failure_reasons)
            self.assertRegex(fx.repro.baseline_test_tree_digest, r"^[0-9a-f]{64}$")
            role = VerifyRole(
                config=fx.cfg, guard=fx.guard, sandbox=SandboxRunner(Path(tmp) / "sb3", require_os_sandbox=False), sonar=t1228._OkSonar(fx.base_sha)
            )
            for forged in ("0" * 64, ""):
                repro = type(fx.repro)(**{**asdict(fx.repro), "baseline_test_tree_digest": forged})
                res = role.run(repro, worktree_dir=fx.wt, branch_name=t1228.BRANCH)
                self.assertFalse(res.verified, forged)
                self.assertIn("test-tree digest", " ".join(res.failure_reasons))

    def test_publisher_refuses_protected_test_change_even_with_forged_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = _fixture(Path(tmp))
            _weaken_assertion(fx.wt)
            snap = capture_worktree_snapshot(fx.wt)
            fx.verify_res.diff_fingerprint = snap.diff_fingerprint
            fx.verify_res.changed_files = list(snap.changed_files)
            t1228._bind_manifest(fx)
            gh, transport = t1228._RecordingGitHub(), InMemoryPushTransport()
            with self.assertRaises(PublicationIntegrityError) as ctx:
                publish_verified_change(t1228._request(fx, gh, transport))
            self.assertIn("protected test/runner", str(ctx.exception))
            self.assertEqual(transport.pushes, [])
            self.assertEqual(gh.created_prs, [])


# ---------------------------------------------------------------------------------------------
# N3 / N6: PR adoption bound to manifest, commit and journal
# ---------------------------------------------------------------------------------------------


class _ListingGitHub(t1228._RecordingGitHub):
    def __init__(self, prs: list[ExistingPullRequest] | None = None, *, exact_url: str | None = None, fail_create: int = 0) -> None:
        super().__init__()
        self.prs = list(prs or [])
        self.exact_url = exact_url
        self.fail_create = fail_create

    def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None:  # noqa: ARG002
        self.pr_lookups += 1
        return self.exact_url

    def find_prs_for_issue(self, *, issue_number: int, base_branch: str) -> list[Any]:  # noqa: ARG002
        self.pr_lookups += 1
        return list(self.prs)

    def create_draft_pr(self, *, head_branch: str, base_branch: str, title: str, body: str) -> str:
        if self.fail_create:
            self.fail_create -= 1
            raise RuntimeError("simulated crash during gh pr create")
        return super().create_draft_pr(head_branch=head_branch, base_branch=base_branch, title=title, body=body)


def _pr_for(body: str, *, sha: str, number: int = 100, branch: str = t1228.BRANCH, repo: str = "org/fork") -> ExistingPullRequest:
    return ExistingPullRequest(
        number=number,
        url=f"https://github.com/{repo}/pull/{number}",
        title="[Noxx Draft] Fix #1: Fix add",
        body=body,
        state="OPEN",
        head_branch=branch,
        base_branch="main",
        head_sha=sha,
        # Real GitHub responses carry the head/base repositories (bound since Phase 12.2.12, R5).
        head_repo=repo,
        base_repo=repo,
    )


class PrAdoptionTests(unittest.TestCase):
    def _published_then_crash(self, tmp: Path) -> tuple[t1228._Fixture, InMemoryPushTransport, dict[str, str], str]:
        """Publish fully once (to learn the real body/commit), then simulate a crash after PR
        creation but before the PR journal was written."""
        fx = t1228._bind_manifest(_fixture(tmp))
        gh, transport = t1228._RecordingGitHub(), InMemoryPushTransport()
        url = publish_verified_change(t1228._request(fx, gh, transport))
        commit = str(fx.store.get_journal(fx.run_id, 1, JOURNAL_PUSH_CONFIRMED)["commit_sha"])
        with fx.store._connect() as conn:  # noqa: SLF001 - simulate the crash window
            conn.execute("DELETE FROM side_effect_journal WHERE step_key = ?", (JOURNAL_DRAFT_PR,))
        return fx, transport, gh.created_prs[0], commit if url else ""

    def test_legitimate_crash_after_pr_is_adopted_with_full_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx, transport, created, commit = self._published_then_crash(Path(tmp))
            gh = _ListingGitHub([_pr_for(created["body"], sha=commit)])
            url = publish_verified_change(t1228._request(fx, gh, transport))
            self.assertEqual(url, created["url"])
            self.assertEqual(gh.created_prs, [])
            j = fx.store.get_journal(fx.run_id, 1, JOURNAL_DRAFT_PR)
            self.assertTrue(j["recovered_existing"])
            self.assertEqual(j["commit_sha"], commit)
            self.assertEqual(j["manifest_sha256"], fx.manifest.manifest_sha256 if fx.manifest else j["manifest_sha256"])
            self.assertEqual(j["head_branch"], t1228.BRANCH)

    def test_unrelated_stale_substituted_and_forged_prs_require_manual_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx, transport, created, commit = self._published_then_crash(Path(tmp))
            body = created["body"]
            other_manifest = body.replace(fx.verify_res.verification_manifest_hash, "f" * 64)
            scenarios = {
                "stale head sha": [_pr_for(body, sha="e" * 40)],
                "substituted manifest": [_pr_for(other_manifest, sha=commit)],
                "forged on other repo": [_pr_for(body, sha=commit, repo="evil/fork")],
                "other branch": [_pr_for(body, sha=commit, branch="noxx/issue-1-other")],
                "unrelated body": [_pr_for("Fixes #1 by hand", sha=commit)],
                "duplicate claims": [_pr_for(body + "\nCommit: `" + "a" * 40 + "`\n", sha=commit)],
                "two candidates": [_pr_for(body, sha=commit), _pr_for(body, sha=commit, number=101)],
            }
            for name, prs in scenarios.items():
                with self.subTest(name=name):
                    gh = _ListingGitHub(prs)
                    with self.assertRaises(ManualReviewRequiredError):
                        publish_verified_change(t1228._request(fx, gh, transport))
                    self.assertEqual(gh.created_prs, [])
                    self.assertIsNone(fx.store.get_journal(fx.run_id, 1, JOURNAL_DRAFT_PR))

    def test_exact_url_only_match_requires_manual_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx, transport, created, _commit = self._published_then_crash(Path(tmp))
            gh = _ListingGitHub([], exact_url=created["url"])
            with self.assertRaises(ManualReviewRequiredError):
                publish_verified_change(t1228._request(fx, gh, transport))
            self.assertEqual(gh.created_prs, [])

    def test_foreign_open_pr_before_any_push_blocks_push_and_adoption(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = t1228._bind_manifest(_fixture(Path(tmp)))
            gh, transport = _ListingGitHub([_pr_for("someone else's PR", sha="c" * 40)]), InMemoryPushTransport()
            with self.assertRaises(ManualReviewRequiredError):
                publish_verified_change(t1228._request(fx, gh, transport))
            self.assertEqual(transport.pushes, [], "nothing may be pushed over a foreign PR")
            self.assertEqual(gh.created_prs, [])

    def test_tampered_draft_pr_journal_is_not_trusted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = t1228._bind_manifest(_fixture(Path(tmp)))
            gh, transport = t1228._RecordingGitHub(), InMemoryPushTransport()
            publish_verified_change(t1228._request(fx, gh, transport))
            fx.store.record_journal(fx.run_id, 1, JOURNAL_DRAFT_PR, {"draft_pr_url": "https://github.com/evil/x/pull/1"})
            with self.assertRaises(ManualReviewRequiredError):
                publish_verified_change(t1228._request(fx, gh, transport))

    def test_create_failure_then_unproven_pr_is_manual_review_not_fixed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = t1228._bind_manifest(_fixture(Path(tmp)))
            transport = InMemoryPushTransport()
            with self.assertRaises(RuntimeError):
                publish_verified_change(t1228._request(fx, _ListingGitHub(fail_create=1), transport))
            self.assertIsNotNone(fx.store.get_journal(fx.run_id, 1, JOURNAL_PUSH_CONFIRMED))
            gh = _ListingGitHub([_pr_for("not ours", sha="d" * 40)])
            with self.assertRaises(ManualReviewRequiredError):
                publish_verified_change(t1228._request(fx, gh, transport))

    def test_manual_review_is_authoritative_for_omega_classification(self) -> None:
        cp = IssueCheckpoint(run_id="r", issue_number=1, issue_title="", issue_url="", stage=Stage.FAILED)
        cp.failure_kind = "manual_review_required"
        cp.error = "unproven PR"
        kind, _detail = _classify_omega_failure(cp, {"status": "failed", "error": "OmegaTerminalIssueError"})
        self.assertEqual(kind, "manual_review_required")


# ---------------------------------------------------------------------------------------------
# N4 / N7: bounded gh, bounded lease, same-owner reacquire
# ---------------------------------------------------------------------------------------------


class GhAndLeaseTests(unittest.TestCase):
    def test_hung_gh_is_killed_with_its_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            marker = _new_marker("gh_")
            fake = bindir / "gh"
            fake.write_text(f"#!/bin/sh\n/bin/sleep 120 # {marker} &\n/bin/sleep 120\n", encoding="utf-8")
            fake.chmod(0o755)
            client = GhCliClient(issue_repo="org/fork", fork_repo="org/fork", timeout_seconds=1)
            t0 = time.monotonic()
            with patch.dict(os.environ, {"PATH": f"{bindir}:/usr/bin:/bin"}):
                with self.assertRaises(GitHubTimeoutError) as ctx:
                    client.find_existing_pr(head_branch="noxx/issue-1", base_branch="main")
            self.assertLess(time.monotonic() - t0, 15)
            self.assertIsInstance(ctx.exception, PublicationTransientError)
            time.sleep(0.3)
            self.assertEqual(_procs_with(marker), [])

    def test_lease_cannot_be_renewed_past_max_hold_and_is_then_recoverable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = CheckpointStore(Path(tmp) / "state.db")
            with store.publication_lock(1, run_id="r", worker_id="w-hung", ttl_seconds=0.3, max_hold_seconds=1.0) as lease:
                time.sleep(1.3)  # the heartbeat thread keeps trying to renew meanwhile
                with self.assertRaises(PublicationLockError):
                    lease.ensure_held()
                # Still within max_hold + grace: the live owner's lease is not yet stealable.
                self.assertFalse(store.acquire_publication_lock(1, run_id="r2", worker_id="w-2", ttl_seconds=0.3))
                time.sleep(1.0)
                # The owner (this live process) is alive, yet a hung lease is now recoverable.
                self.assertTrue(store.acquire_publication_lock(1, run_id="r2", worker_id="w-2", ttl_seconds=0.3))

    def test_same_owner_cannot_replace_its_own_live_lease_with_new_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = CheckpointStore(Path(tmp) / "state.db")
            self.assertTrue(store.acquire_publication_lock(1, run_id="r", worker_id="w", ttl_seconds=60, lease_token="t1"))
            self.assertFalse(store.acquire_publication_lock(1, run_id="r", worker_id="w", ttl_seconds=60, lease_token="t2"))
            self.assertEqual(store.get_publication_lock(1)["lease_token"], "t1")
            # Re-entrant renewal with the SAME token is still fine.
            self.assertTrue(store.acquire_publication_lock(1, run_id="r", worker_id="w", ttl_seconds=60, lease_token="t1"))

    def test_gh_timeout_config_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "noxx.toml"
            for bad in ("0", "100000", "true", '"5"'):
                cfg_path.write_text(f"[github]\ngh_timeout_seconds = {bad}\n", encoding="utf-8")
                with self.assertRaises(ValueError, msg=bad):
                    load_config(cfg_path)


def tearDownModule() -> None:  # noqa: N802
    # Final guarantee for the report: no process carrying a Phase 12.2.10 test marker survives.
    leftovers = [ln for m in _MARKERS for ln in _procs_with(m)]
    for line in leftovers:
        try:
            os.kill(int(line.split()[0]), signal.SIGKILL)
        except (ValueError, ProcessLookupError):
            pass
    if leftovers:
        raise AssertionError(f"Surviving test processes: {leftovers}")


if __name__ == "__main__":
    unittest.main()
