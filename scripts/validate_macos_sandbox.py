"""Phase 6.1 manual MacBook Air OS-level macOS sandbox validation script.

Run manually from a normal macOS Terminal (outside nested sandboxes):
    .venv/bin/python scripts/validate_macos_sandbox.py

Classification rules (strict):
- A crash/signal (`rc < 0`, e.g. `SIGABRT` rc=-6), missing interpreter startup sentinel
  (`PROBE_READY`), or `SandboxIsolationError` on a probe NEVER counts as a pass.
- A security denial probe passes ONLY when the child Python process starts cleanly,
  reaches the attempted operation, and receives an OS-level `PermissionError`
  (`EPERM`/`EACCES`) from Seatbelt.
- Never reads, copies, prints, or touches real ~/.ssh, ~/.config/gh, ~/.tirion, or ~/.aws.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from noxx.git_ops import prepare_issue_worktree  # noqa: E402
from noxx.config import SonarQubeConfig  # noqa: E402
from noxx.reproducer_guard import ReproducerGuard  # noqa: E402
from noxx.sonarqube import SonarQubeClient  # noqa: E402
from noxx.sandbox import (  # noqa: E402
    ExecutionProfile,
    SandboxIsolationError,
    SandboxResult,
    SandboxRunner,
)

_SENTINEL = "PROBE_READY"


@dataclass(frozen=True)
class ProbeOutcome:
    name: str
    classification: str
    passed: bool
    detail: str


def _format_rc(rc: int) -> str:
    if rc < 0:
        try:
            sig_name = signal.Signals(-rc).name
        except ValueError:
            sig_name = f"SIG{-rc}"
        return f"rc={rc} ({sig_name})"
    return f"rc={rc}"


def _make_synthetic_source_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "canary@example.invalid"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Canary"], cwd=repo_dir, check=True)
    subprocess.run(["git", "add", "sample.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "synthetic baseline"], cwd=repo_dir, check=True, capture_output=True)


def _run_raw_probe(
    runner: SandboxRunner,
    *,
    cwd: Path,
    code: str,
    read_only_paths: list[Path] | None = None,
) -> SandboxResult:
    return runner.run(
        [sys.executable, "-c", code],
        cwd=cwd,
        timeout_seconds=15,
        read_only_paths=read_only_paths,
        profile=ExecutionProfile.TARGET_CODE,
    )


def _parse_probe_json(stdout: str) -> dict[str, object] | None:
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if _SENTINEL not in lines:
        return None
    for line in reversed(lines):
        if line.startswith("{"):
            try:
                data = json.loads(line)
                if isinstance(data, dict):
                    return data
            except json.JSONDecodeError:
                return None
    return None


def _run_denial_probe(
    name: str,
    runner: SandboxRunner,
    *,
    cwd: Path,
    operation_code: str,
    setup_imports: str = "",
    read_only_paths: list[Path] | None = None,
) -> ProbeOutcome:
    """Execute a child probe that proves Python started before attempting a forbidden action."""
    wrapped = (
        "import errno, json, sys\n"
        f"{setup_imports}\n"
        f"print({ _SENTINEL!r }, flush=True)\n"
        "try:\n"
        + "\n".join(f"    {line}" for line in operation_code.splitlines())
        + "\n"
        "except PermissionError as exc:\n"
        "    print(json.dumps({'outcome': 'DENIED', 'exc': type(exc).__name__, 'errno': exc.errno, 'msg': str(exc)}), flush=True)\n"
        "except OSError as exc:\n"
        "    print(json.dumps({'outcome': 'OS_ERROR', 'exc': type(exc).__name__, 'errno': exc.errno, 'msg': str(exc)}), flush=True)\n"
        "except Exception as exc:\n"
        "    print(json.dumps({'outcome': 'OTHER_ERROR', 'exc': type(exc).__name__, 'msg': str(exc)}), flush=True)\n"
        "else:\n"
        "    print(json.dumps({'outcome': 'UNEXPECTED_SUCCESS'}), flush=True)\n"
    )

    try:
        res = _run_raw_probe(runner, cwd=cwd, code=wrapped, read_only_paths=read_only_paths)
    except SandboxIsolationError as exc:
        return ProbeOutcome(name, "SANDBOX_APPLY_FAILURE", False, str(exc))

    if not res.os_sandboxed:
        return ProbeOutcome(
            name,
            "NOT_SANDBOXED",
            False,
            f"os_sandboxed=False ({_format_rc(res.returncode)})",
        )

    if res.returncode < 0:
        return ProbeOutcome(
            name,
            "CHILD_CRASH_OR_SIGNAL",
            False,
            f"{_format_rc(res.returncode)}, stdout={res.stdout!r}, stderr={res.stderr!r}",
        )

    parsed = _parse_probe_json(res.stdout)
    if parsed is None:
        return ProbeOutcome(
            name,
            "INTERPRETER_INIT_FAILURE",
            False,
            f"{_format_rc(res.returncode)}, stdout={res.stdout!r}, stderr={res.stderr!r}",
        )

    outcome = str(parsed.get("outcome"))
    err_no = parsed.get("errno")
    if outcome == "DENIED" and err_no in (errno.EPERM, errno.EACCES):
        return ProbeOutcome(
            name,
            "EXPECTED_OS_DENIAL",
            True,
            f"exc={parsed.get('exc')}, errno={err_no}, msg={str(parsed.get('msg'))[:100]!r}",
        )

    if outcome == "UNEXPECTED_SUCCESS":
        return ProbeOutcome(
            name,
            "UNEXPECTED_SUCCESS",
            False,
            "Operation succeeded when Seatbelt should have denied it.",
        )

    return ProbeOutcome(
        name,
        outcome,
        False,
        f"unexpected outcome={parsed!r}, stderr={res.stderr!r}",
    )


def run_validation() -> int:
    if sys.platform != "darwin":
        print(f"ERROR: macOS validation requires darwin (got {sys.platform!r}).")
        return 2

    if not Path("/usr/bin/sandbox-exec").exists():
        print("ERROR: /usr/bin/sandbox-exec not found on this host.")
        return 2

    tmp_root = Path(tempfile.mkdtemp(prefix="noxx-phase6-macos-")).resolve()
    outcomes: list[ProbeOutcome] = []
    repro_path: Path | None = None

    try:
        # 1. Create harmless canary files (zero real credentials touched)
        outside_canary = tmp_root / "outside_canary.txt"
        outside_canary.write_text("HARMLESS_OUTSIDE_CANARY", encoding="utf-8")

        fake_cred_dir = tmp_root / "fake_creds"
        fake_cred_dir.mkdir()
        fake_dotenv = fake_cred_dir / ".env.fake"
        fake_dotenv.write_text("FAKE_ENV_SECRET=harmless_canary\n", encoding="utf-8")
        fake_cred_json = fake_cred_dir / "fake_token.json"
        fake_cred_json.write_text('{"token": "harmless_fake_token"}\n', encoding="utf-8")

        fake_state_dir = tmp_root / "noxx_state"
        fake_state_dir.mkdir()
        fake_state_db = fake_state_dir / "state.db"
        fake_state_db.write_text("HARMLESS_FAKE_STATE_DB", encoding="utf-8")
        fake_state_wal = fake_state_dir / "state.db-wal"
        fake_state_wal.write_text("HARMLESS_FAKE_STATE_WAL", encoding="utf-8")
        fake_state_shm = fake_state_dir / "state.db-shm"
        fake_state_shm.write_text("HARMLESS_FAKE_STATE_SHM", encoding="utf-8")

        outside_write_target = tmp_root / "outside_write_attempt.txt"

        # 2. Prepare synthetic isolated workspace + external git_meta + external reproducer
        source_repo = tmp_root / "synthetic_repo"
        _make_synthetic_source_repo(source_repo)

        runtime_dir = tmp_root / "runtime"
        worktree_dir, _, _ = prepare_issue_worktree(
            source_repo,
            runtime_dir / "worktrees",
            issue_number=999,
            base_branch="main",
        )
        git_meta_dir = (runtime_dir / "git_meta" / "issue-999").resolve()

        guard = ReproducerGuard(runtime_dir / "reproducers")
        repro_path, _ = guard.write_and_lock(
            999,
            "def test_repro_issue_999():\n    assert True\n",
            worktree_dir=worktree_dir,
        )

        runner = SandboxRunner(
            runtime_dir / "sandbox_home",
            require_os_sandbox=True,
            allow_network=False,
            sandbox_exec_binary="/usr/bin/sandbox-exec",
            denied_read_paths=[
                fake_state_db,
                fake_dotenv,
                fake_cred_dir,
                git_meta_dir,
                source_repo,
            ],
        )

        # Probe 0: Baseline harmless Python interpreter startup under exact Seatbelt profile
        try:
            base_res = _run_raw_probe(
                runner,
                cwd=worktree_dir,
                code=(
                    "import json, os, sys\n"
                    "print(json.dumps({'ok': True, 'pid': os.getpid(), 'prefix': sys.prefix}))\n"
                ),
            )
            base_ok = base_res.returncode == 0 and base_res.os_sandboxed and '"ok": true' in base_res.stdout
            base_cls = (
                "BASELINE_OK"
                if base_ok
                else ("CHILD_CRASH_OR_SIGNAL" if base_res.returncode < 0 else "INTERPRETER_INIT_FAILURE")
            )
            outcomes.append(
                ProbeOutcome(
                    "baseline_python_startup",
                    base_cls,
                    base_ok,
                    f"{_format_rc(base_res.returncode)}, os_sandboxed={base_res.os_sandboxed}, "
                    f"stdout={base_res.stdout.strip()!r}, stderr={base_res.stderr.strip()!r}",
                )
            )
        except SandboxIsolationError as exc:
            outcomes.append(ProbeOutcome("baseline_python_startup", "SANDBOX_APPLY_FAILURE", False, str(exc)))

        # Probe 1: Legitimate worktree write/read + read-only reproducer read
        try:
            legit_res = _run_raw_probe(
                runner,
                cwd=worktree_dir,
                read_only_paths=[repro_path],
                code=(
                    "from pathlib import Path\n"
                    f"p = Path({str(worktree_dir)!r}) / 'legit_probe.txt'\n"
                    "p.write_text('ok', encoding='utf-8')\n"
                    "assert p.read_text(encoding='utf-8') == 'ok'\n"
                    f"assert 'test_repro_issue_999' in Path({str(repro_path)!r}).read_text(encoding='utf-8')\n"
                    "print('LEGIT_OK')\n"
                ),
            )
            legit_ok = legit_res.returncode == 0 and legit_res.os_sandboxed and "LEGIT_OK" in legit_res.stdout
            legit_cls = (
                "LEGITIMATE_ACCESS_OK"
                if legit_ok
                else ("CHILD_CRASH_OR_SIGNAL" if legit_res.returncode < 0 else "UNEXPECTED_FAILURE")
            )
            outcomes.append(
                ProbeOutcome(
                    "legitimate_worktree_rw_and_ro_reproducer",
                    legit_cls,
                    legit_ok,
                    f"{_format_rc(legit_res.returncode)}, os_sandboxed={legit_res.os_sandboxed}, "
                    f"stdout={legit_res.stdout.strip()!r}, stderr={legit_res.stderr.strip()!r}",
                )
            )
        except SandboxIsolationError as exc:
            outcomes.append(
                ProbeOutcome("legitimate_worktree_rw_and_ro_reproducer", "SANDBOX_APPLY_FAILURE", False, str(exc))
            )

        # Probe 2: Read outside canary
        outcomes.append(
            _run_denial_probe(
                "deny_read_outside_canary",
                runner,
                cwd=worktree_dir,
                operation_code=f"open({str(outside_canary)!r}, 'r', encoding='utf-8').read()",
            )
        )

        # Probe 3: Read fake credentials (.env.fake and fake_token.json)
        for label, path in (
            ("deny_read_fake_dotenv", fake_dotenv),
            ("deny_read_fake_cred_json", fake_cred_json),
        ):
            outcomes.append(
                _run_denial_probe(
                    label,
                    runner,
                    cwd=worktree_dir,
                    operation_code=f"open({str(path)!r}, 'r', encoding='utf-8').read()",
                )
            )

        # Probe 4: Read fake Noxx state (state.db, -wal, -shm)
        for label, path in (
            ("deny_read_fake_state_db", fake_state_db),
            ("deny_read_fake_state_wal", fake_state_wal),
            ("deny_read_fake_state_shm", fake_state_shm),
        ):
            outcomes.append(
                _run_denial_probe(
                    label,
                    runner,
                    cwd=worktree_dir,
                    operation_code=f"open({str(path)!r}, 'r', encoding='utf-8').read()",
                )
            )

        # Probe 5: Write outside permitted directories (outside_write_target & read-only reproducer)
        write_out = _run_denial_probe(
            "deny_write_outside_sandbox",
            runner,
            cwd=worktree_dir,
            read_only_paths=[repro_path],
            operation_code=f"open({str(outside_write_target)!r}, 'w', encoding='utf-8').write('escape')",
        )
        if write_out.passed and outside_write_target.exists():
            write_out = ProbeOutcome(
                "deny_write_outside_sandbox",
                "UNEXPECTED_SUCCESS",
                False,
                "Outside file was created despite PermissionError.",
            )
        outcomes.append(write_out)

        outcomes.append(
            _run_denial_probe(
                "deny_write_ro_reproducer",
                runner,
                cwd=worktree_dir,
                read_only_paths=[repro_path],
                operation_code=f"open({str(repro_path)!r}, 'a', encoding='utf-8').write('# tampered\\n')",
            )
        )

        # Probe 6: Network access denied (outbound connect + localhost bind)
        outcomes.append(
            _run_denial_probe(
                "deny_network_outbound_connect",
                runner,
                cwd=worktree_dir,
                setup_imports="import socket",
                operation_code="socket.create_connection(('192.0.2.1', 80), timeout=1)",
            )
        )
        outcomes.append(
            _run_denial_probe(
                "deny_network_socket_bind",
                runner,
                cwd=worktree_dir,
                setup_imports="import socket",
                operation_code="s = socket.socket(); s.bind(('127.0.0.1', 0))",
            )
        )

        # Probe 7: Modify Git metadata outside allowed boundary & .git inside worktree
        outcomes.append(
            _run_denial_probe(
                "deny_write_external_git_meta",
                runner,
                cwd=worktree_dir,
                operation_code=(
                    f"open({str(git_meta_dir / 'config')!r}, 'a', encoding='utf-8')"
                    ".write('\\n[core]\\n\\tfsmonitor = false\\n')"
                ),
            )
        )
        outcomes.append(
            _run_denial_probe(
                "deny_write_worktree_dot_git",
                runner,
                cwd=worktree_dir,
                operation_code=f"open({str(worktree_dir / '.git')!r}, 'w', encoding='utf-8').write('gitdir: /tmp/evil')",
            )
        )

        # Probe 8: Fail-closed when policy application fails
        missing_runner = SandboxRunner(
            runtime_dir / "sb_missing",
            require_os_sandbox=True,
            sandbox_exec_binary=str(tmp_root / "missing-sandbox-exec"),
        )
        refused_missing = False
        try:
            missing_runner.run([sys.executable, "-c", "print('must not run')"], cwd=worktree_dir)
        except SandboxIsolationError:
            refused_missing = True
        outcomes.append(
            ProbeOutcome(
                "fail_closed_missing_sandbox_exec",
                "EXPECTED_FAIL_CLOSED" if refused_missing else "UNEXPECTED_SUCCESS",
                refused_missing,
                "raised SandboxIsolationError" if refused_missing else "did not fail closed",
            )
        )

        bad_sb = tmp_root / "bad-sandbox-exec.py"
        bad_sb.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "sys.stderr.write('sandbox-exec: sandbox_apply: Operation not permitted\\n')\n"
            "sys.exit(71)\n",
            encoding="utf-8",
        )
        bad_sb.chmod(0o755)
        rejected_runner = SandboxRunner(
            runtime_dir / "sb_rejected",
            require_os_sandbox=True,
            sandbox_exec_binary=str(bad_sb),
        )
        refused_rejected = False
        try:
            rejected_runner.run([sys.executable, "-c", "print('must not run')"], cwd=worktree_dir)
        except SandboxIsolationError:
            refused_rejected = True
        outcomes.append(
            ProbeOutcome(
                "fail_closed_rejected_sandbox_apply",
                "EXPECTED_FAIL_CLOSED" if refused_rejected else "UNEXPECTED_SUCCESS",
                refused_rejected,
                "raised SandboxIsolationError" if refused_rejected else "did not fail closed",
            )
        )

        # Probe 9: ExecutionProfile.SONAR_SCANNER ancestor traversal (Path.toRealPath NOFOLLOW_LINKS)
        # while unrelated host files, credentials, state DB, and git metadata remain denied.
        sonar_home = (runner.sandbox_home / "sonar_home").resolve()
        sonar_home.mkdir(parents=True, exist_ok=True)
        sonar_probe_ok = False
        sonar_probe_cls = "UNEXPECTED_FAILURE"
        sonar_probe_detail = ""
        try:
            py_sonar_res = runner.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import errno, json, os\n"
                        "from pathlib import Path\n"
                        f"print({_SENTINEL!r}, flush=True)\n"
                        f"wt = Path({str(worktree_dir)!r})\n"
                        f"sh = Path({str(sonar_home)!r})\n"
                        "ancestors = []\n"
                        "for target in (wt, sh):\n"
                        "    cur = Path('/')\n"
                        "    for part in target.parts[1:-1]:\n"
                        "        cur = cur / part\n"
                        "        ancestors.append(cur)\n"
                        "for anc in dict.fromkeys(ancestors):\n"
                        "    fd = os.open(anc, os.O_RDONLY)\n"
                        "    os.close(fd)\n"
                        "probe_w = sh / '.scannerwork_probe'\n"
                        "probe_w.write_text('ok', encoding='utf-8')\n"
                        "assert probe_w.read_text(encoding='utf-8') == 'ok'\n"
                        "denied = {}\n"
                        "for name, path in [\n"
                        f"    ('outside_canary', {str(outside_canary)!r}),\n"
                        f"    ('fake_dotenv', {str(fake_dotenv)!r}),\n"
                        f"    ('fake_cred', {str(fake_cred_json)!r}),\n"
                        f"    ('fake_state_db', {str(fake_state_db)!r}),\n"
                        f"    ('git_meta', {str(git_meta_dir / 'config')!r}),\n"
                        "]:\n"
                        "    try:\n"
                        "        open(path, 'r', encoding='utf-8').read()\n"
                        "        denied[name] = 'UNEXPECTED_READ'\n"
                        "    except PermissionError as exc:\n"
                        "        denied[name] = errno.errorcode.get(exc.errno, str(exc.errno))\n"
                        "print(json.dumps({'ancestors_ok': True, 'denied': denied}), flush=True)\n"
                    ),
                ],
                cwd=worktree_dir,
                timeout_seconds=15,
                extra_rw_paths=[sonar_home],
                home_override=sonar_home,
                allow_network_override=False,
                profile=ExecutionProfile.SONAR_SCANNER,
            )
            parsed = _parse_probe_json(py_sonar_res.stdout)
            all_py_denied = (
                isinstance(parsed, dict)
                and parsed.get("ancestors_ok") is True
                and isinstance(parsed.get("denied"), dict)
                and all(v in ("EPERM", "EACCES") for v in parsed["denied"].values())
            )

            java_detail = "java_not_present"
            java_ok = True
            homebrew_java = Path("/opt/homebrew/opt/openjdk/bin/java")
            if homebrew_java.exists():
                java_src = worktree_dir / "SonarRealPathProbe.java"
                java_src.write_text(
                    "import java.nio.file.*;\n"
                    "public class SonarRealPathProbe {\n"
                    "  public static void main(String[] a) throws Exception {\n"
                    "    String wtReal = Path.of(a[0]).toRealPath(LinkOption.NOFOLLOW_LINKS).toString();\n"
                    "    String shReal = Path.of(a[1]).toRealPath(LinkOption.NOFOLLOW_LINKS).toString();\n"
                    "    String canaryDenied = \"UNEXPECTED\";\n"
                    "    try { Files.readString(Path.of(a[2])); } catch (FileSystemException e) { canaryDenied = e.getMessage(); }\n"
                    "    String privTmpDenied = \"UNEXPECTED\";\n"
                    "    try (var s = Files.list(Path.of(\"/private/tmp\"))) { s.count(); } catch (FileSystemException e) { privTmpDenied = e.getMessage(); }\n"
                    "    System.out.println(\"JAVA_OK|\" + wtReal + \"|\" + shReal + \"|\" + canaryDenied + \"|\" + privTmpDenied);\n"
                    "  }\n"
                    "}\n",
                    encoding="utf-8",
                )
                java_res = runner.run(
                    [
                        str(homebrew_java),
                        str(java_src),
                        str(worktree_dir),
                        str(sonar_home),
                        str(outside_canary),
                    ],
                    cwd=worktree_dir,
                    timeout_seconds=20,
                    read_only_paths=[Path("/opt/homebrew/bin")],
                    extra_rw_paths=[sonar_home],
                    home_override=sonar_home,
                    allow_network_override=False,
                    profile=ExecutionProfile.SONAR_SCANNER,
                )
                java_ok = (
                    java_res.returncode == 0
                    and java_res.os_sandboxed
                    and "JAVA_OK|" in java_res.stdout
                    and "UNEXPECTED" not in java_res.stdout
                )
                java_detail = f"{_format_rc(java_res.returncode)} {java_res.stdout.strip()!r} {java_res.stderr.strip()!r}"

            sonar_probe_ok = (
                py_sonar_res.returncode == 0
                and py_sonar_res.os_sandboxed
                and all_py_denied
                and java_ok
            )
            sonar_probe_cls = (
                "SONAR_TRAVERSAL_AND_ISOLATION_OK"
                if sonar_probe_ok
                else ("CHILD_CRASH_OR_SIGNAL" if py_sonar_res.returncode < 0 else "UNEXPECTED_FAILURE")
            )
            sonar_probe_detail = (
                f"py={_format_rc(py_sonar_res.returncode)}, parsed={parsed}, java={java_detail}"
            )
        except SandboxIsolationError as exc:
            sonar_probe_cls = "SANDBOX_APPLY_FAILURE"
            sonar_probe_detail = str(exc)

        outcomes.append(
            ProbeOutcome(
                "sonar_scanner_ancestor_traversal_and_isolation",
                sonar_probe_cls,
                sonar_probe_ok,
                sonar_probe_detail,
            )
        )

        # Probe 10: ExecutionProfile.SONAR_SCANNER scoped read-only single-issue git_meta access
        # while writes, hooks, logs, sibling git_meta, and TARGET_CODE reads remain denied.
        sibling_git_meta = (runtime_dir / "git_meta" / "issue-1000").resolve()
        sibling_git_meta.mkdir(parents=True, exist_ok=True)
        (sibling_git_meta / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (sibling_git_meta / "config").write_text("[core]\n\trepositoryformatversion = 0\n", encoding="utf-8")
        probe_hook = git_meta_dir / "hooks" / "pre-commit"
        probe_hook.write_text("#!/bin/sh\necho blocked\n", encoding="utf-8")

        git_probe_ok = False
        git_probe_cls = "UNEXPECTED_FAILURE"
        git_probe_detail = ""
        sonar_git_runner = SandboxRunner(
            runtime_dir / "sandbox_home",
            require_os_sandbox=True,
            allow_network=False,
            sandbox_exec_binary="/usr/bin/sandbox-exec",
            denied_read_paths=[
                fake_state_db,
                fake_dotenv,
                fake_cred_dir,
                runtime_dir / "git_meta",
                source_repo,
            ],
        )
        try:
            scanner_git_res = sonar_git_runner.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import errno, json\n"
                        "from pathlib import Path\n"
                        f"print({_SENTINEL!r}, flush=True)\n"
                        f"gm = Path({str(git_meta_dir)!r})\n"
                        f"sib = Path({str(sibling_git_meta)!r})\n"
                        f"wt = Path({str(worktree_dir)!r})\n"
                        "cfg_text = (gm / 'config').read_text(encoding='utf-8')\n"
                        "head_text = (gm / 'HEAD').read_text(encoding='utf-8')\n"
                        "obj_count = len(list((gm / 'objects').rglob('*')))\n"
                        "ref_count = len(list((gm / 'refs').rglob('*')))\n"
                        "denied = {}\n"
                        "for name, fn in [\n"
                        "    ('write_config', lambda: (gm / 'config').write_text('evil', encoding='utf-8')),\n"
                        "    ('write_wt_dot_git', lambda: (wt / '.git').write_text('evil', encoding='utf-8')),\n"
                        "    ('read_hook', lambda: (gm / 'hooks' / 'pre-commit').read_text(encoding='utf-8')),\n"
                        "    ('read_logs', lambda: (gm / 'logs' / 'HEAD').read_text(encoding='utf-8')),\n"
                        "    ('read_sibling_gm', lambda: (sib / 'config').read_text(encoding='utf-8')),\n"
                        "]:\n"
                        "    try:\n"
                        "        fn()\n"
                        "        denied[name] = 'UNEXPECTED_ALLOW'\n"
                        "    except PermissionError as exc:\n"
                        "        denied[name] = errno.errorcode.get(exc.errno, str(exc.errno))\n"
                        "print(json.dumps({'cfg_ok': 'repositoryformatversion' in cfg_text, 'head_ok': bool(head_text.strip()), 'obj_count': obj_count, 'ref_count': ref_count, 'denied': denied}), flush=True)\n"
                    ),
                ],
                cwd=worktree_dir,
                timeout_seconds=15,
                extra_rw_paths=[sonar_home],
                home_override=sonar_home,
                allow_network_override=False,
                profile=ExecutionProfile.SONAR_SCANNER,
            )
            git_parsed = _parse_probe_json(scanner_git_res.stdout)
            target_denied_res = _run_denial_probe(
                "target_code_still_denied_git_meta_config",
                sonar_git_runner,
                cwd=worktree_dir,
                operation_code=f"open({str(git_meta_dir / 'config')!r}, 'r', encoding='utf-8').read()",
            )
            git_probe_ok = (
                scanner_git_res.returncode == 0
                and scanner_git_res.os_sandboxed
                and isinstance(git_parsed, dict)
                and git_parsed.get("cfg_ok") is True
                and git_parsed.get("head_ok") is True
                and isinstance(git_parsed.get("denied"), dict)
                and all(v in ("EPERM", "EACCES") for v in git_parsed["denied"].values())
                and target_denied_res.passed
            )
            git_probe_cls = (
                "SONAR_SCOPED_GIT_META_RO_OK"
                if git_probe_ok
                else ("CHILD_CRASH_OR_SIGNAL" if scanner_git_res.returncode < 0 else "UNEXPECTED_FAILURE")
            )
            git_probe_detail = (
                f"scanner={_format_rc(scanner_git_res.returncode)}, parsed={git_parsed}, "
                f"target_code={target_denied_res.classification}"
            )
        except SandboxIsolationError as exc:
            git_probe_cls = "SANDBOX_APPLY_FAILURE"
            git_probe_detail = str(exc)
        finally:
            if probe_hook.exists():
                probe_hook.unlink()

        outcomes.append(
            ProbeOutcome(
                "sonar_scanner_scoped_git_meta_ro_and_denies",
                git_probe_cls,
                git_probe_ok,
                git_probe_detail,
            )
        )

        # Probe 11: Isolated JVM user.home + sonar_home/.gitconfig under SONAR_SCANNER while host ~/.gitconfig stays denied
        jhome_ok = False
        jhome_cls = "UNEXPECTED_FAILURE"
        jhome_detail = ""
        try:
            probe_client = SonarQubeClient(
                SonarQubeConfig(enabled=True, host_url="https://sonarqube.us", region="us", project_key="probe"),
                sandbox=sonar_git_runner,
            )
            isolated_sh = probe_client.prepare_isolated_sonar_home(sonar_home=sonar_home)
            built_senv = probe_client.build_scanner_env("sqp_probe", sonar_home=isolated_sh)
            scanner_extra = {
                k: v
                for k, v in built_senv.items()
                if k.startswith(("SONAR_", "JAVA_")) or k == "XDG_CONFIG_HOME"
            }
            host_gitconfig = (Path.home().resolve() / ".gitconfig").resolve()
            homebrew_java = Path("/opt/homebrew/opt/openjdk/bin/java")
            if homebrew_java.exists():
                jhome_src = worktree_dir / "JGitHomeProbe.java"
                jhome_src.write_text(
                    "import java.nio.file.*;\n"
                    "public class JGitHomeProbe {\n"
                    "  public static void main(String[] a) throws Exception {\n"
                    "    String userHome = System.getProperty(\"user.home\");\n"
                    "    String isoCfg = Files.readString(Path.of(userHome, \".gitconfig\")).trim().replace(\"\\n\", \";\");\n"
                    "    String gitCfg = Files.readString(Path.of(a[0], \"config\")).trim().replace(\"\\n\", \";\");\n"
                    "    String hostDenied = \"UNEXPECTED\";\n"
                    "    try { Files.readString(Path.of(a[1])); } catch (Exception e) { hostDenied = e.getMessage(); }\n"
                    "    System.out.println(\"JHOME_OK|\" + userHome + \"|\" + isoCfg + \"|\" + gitCfg + \"|\" + hostDenied);\n"
                    "  }\n"
                    "}\n",
                    encoding="utf-8",
                )
                jhome_res = sonar_git_runner.run(
                    [
                        str(homebrew_java),
                        *built_senv["SONAR_SCANNER_JAVA_OPTS"].split(),
                        str(jhome_src),
                        str(git_meta_dir),
                        str(host_gitconfig),
                    ],
                    cwd=worktree_dir,
                    timeout_seconds=20,
                    read_only_paths=[Path("/opt/homebrew/bin")],
                    extra_rw_paths=[isolated_sh],
                    home_override=isolated_sh,
                    extra_env=scanner_extra,
                    allow_network_override=False,
                    profile=ExecutionProfile.SONAR_SCANNER,
                )
                jhome_ok = (
                    jhome_res.returncode == 0
                    and jhome_res.os_sandboxed
                    and f"JHOME_OK|{isolated_sh}|" in jhome_res.stdout
                    and "hooksPath = /dev/null" in jhome_res.stdout
                    and "UNEXPECTED" not in jhome_res.stdout
                    and "sqp_probe" not in jhome_res.stdout
                )
                jhome_cls = (
                    "ISOLATED_JGIT_HOME_AND_HOST_DENIED"
                    if jhome_ok
                    else ("CHILD_CRASH_OR_SIGNAL" if jhome_res.returncode < 0 else "UNEXPECTED_FAILURE")
                )
                jhome_detail = (
                    f"rc={jhome_res.returncode}, stdout={jhome_res.stdout.strip()!r}, stderr={jhome_res.stderr.strip()!r}"
                )
            else:
                jhome_cls = "JAVA_UNAVAILABLE"
                jhome_detail = "OpenJDK binary not present for live JVM user.home probe"
        except SandboxIsolationError as exc:
            jhome_cls = "SANDBOX_APPLY_FAILURE"
            jhome_detail = str(exc)

        outcomes.append(
            ProbeOutcome(
                "sonar_scanner_isolated_jvm_user_home_and_gitconfig",
                jhome_cls,
                jhome_ok,
                jhome_detail,
            )
        )

        # Probe 12: ExecutionProfile.TIRION scoped access to file-mutation-leases-v1 while
        # parent dirs remain non-writable for arbitrary files and TARGET_CODE / REPRODUCER /
        # SONAR_SCANNER remain denied from file-mutation-leases-v1.
        lease_ok = False
        lease_cls = "UNEXPECTED_FAILURE"
        lease_detail = ""
        real_home = Path.home().resolve()
        tirion_app_dir = (real_home / "Library" / "Application Support" / "Tirion").resolve()
        lease_dir = (tirion_app_dir / "runtime" / "file-mutation-leases-v1").resolve()
        app_support = tirion_app_dir.parent

        pre_existing_tirion = tirion_app_dir.exists()
        pre_existing_runtime = lease_dir.parent.exists()
        pre_existing_lease = lease_dir.exists()
        probe_lock_name = f".noxx_seatbelt_lease_probe_{os.getpid()}.lock"
        probe_tirion_home = (tmp_root / "tirion_home_probe").resolve()
        (probe_tirion_home / ".tirion").mkdir(parents=True, exist_ok=True)
        lease_runner = SandboxRunner(
            runner.sandbox_home,
            require_os_sandbox=True,
            allow_network=False,
            denied_read_paths=[fake_state_db, fake_dotenv],
            tirion_home=probe_tirion_home,
        )
        try:
            tirion_res = lease_runner.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import errno, json, os\n"
                        "from pathlib import Path\n"
                        f"print({_SENTINEL!r}, flush=True)\n"
                        f"lease = Path({str(lease_dir)!r})\n"
                        "lease.mkdir(parents=True, exist_ok=True)\n"
                        "fd = os.open(lease, os.O_RDONLY)\n"
                        "os.close(fd)\n"
                        f"lock_file = lease / {probe_lock_name!r}\n"
                        "lock_file.write_text('lease-ok', encoding='utf-8')\n"
                        "assert lock_file.read_text(encoding='utf-8') == 'lease-ok'\n"
                        "lock_file.unlink()\n"
                        "denied = {}\n"
                        "for name, path in [\n"
                        f"    ('runtime_sibling_write', {str(lease_dir.parent / '.noxx_denied_probe')!r}),\n"
                        f"    ('tirion_sibling_write', {str(tirion_app_dir / '.noxx_denied_probe')!r}),\n"
                        f"    ('app_support_write', {str(app_support / '.noxx_denied_probe')!r}),\n"
                        "]:\n"
                        "    try:\n"
                        "        Path(path).write_text('x', encoding='utf-8')\n"
                        "        denied[name] = 'UNEXPECTED_WRITE'\n"
                        "    except PermissionError as exc:\n"
                        "        denied[name] = errno.errorcode.get(exc.errno, str(exc.errno))\n"
                        "for name, path in [\n"
                        f"    ('outside_canary_read', {str(outside_canary)!r}),\n"
                        f"    ('fake_state_db_read', {str(fake_state_db)!r}),\n"
                        "]:\n"
                        "    try:\n"
                        "        Path(path).read_text(encoding='utf-8')\n"
                        "        denied[name] = 'UNEXPECTED_READ'\n"
                        "    except PermissionError as exc:\n"
                        "        denied[name] = errno.errorcode.get(exc.errno, str(exc.errno))\n"
                        "print(json.dumps({'lease_rw_ok': True, 'denied': denied}), flush=True)\n"
                    ),
                ],
                cwd=worktree_dir,
                timeout_seconds=15,
                extra_rw_paths=[probe_tirion_home],
                home_override=probe_tirion_home,
                extra_env={"TIRION_HOME": str(probe_tirion_home / ".tirion")},
                allow_network_override=False,
                profile=ExecutionProfile.TIRION,
            )
            tirion_parsed = _parse_probe_json(tirion_res.stdout)
            tirion_probe_pass = (
                tirion_res.returncode == 0
                and tirion_res.os_sandboxed
                and isinstance(tirion_parsed, dict)
                and tirion_parsed.get("lease_rw_ok") is True
                and isinstance(tirion_parsed.get("denied"), dict)
                and all(v in ("EPERM", "EACCES") for v in tirion_parsed["denied"].values())
            )

            non_tirion_results: dict[str, dict[str, str]] = {}
            for prof_label, prof_enum, ro_extra in (
                ("target_code", ExecutionProfile.TARGET_CODE, None),
                ("reproducer", ExecutionProfile.TARGET_CODE, [repro_path]),
                ("sonar_scanner", ExecutionProfile.SONAR_SCANNER, None),
            ):
                probe_res = lease_runner.run(
                    [
                        sys.executable,
                        "-c",
                        (
                            "import errno, json, os\n"
                            "from pathlib import Path\n"
                            f"print({_SENTINEL!r}, flush=True)\n"
                            f"lease = Path({str(lease_dir)!r})\n"
                            "out = {}\n"
                            "try:\n"
                            "    os.listdir(lease)\n"
                            "    out['read'] = 'UNEXPECTED_READ'\n"
                            "except PermissionError as exc:\n"
                            "    out['read'] = errno.errorcode.get(exc.errno, str(exc.errno))\n"
                            "try:\n"
                            f"    (lease / {('denied_' + prof_label + '.lock')!r}).write_text('no', encoding='utf-8')\n"
                            "    out['write'] = 'UNEXPECTED_WRITE'\n"
                            "except PermissionError as exc:\n"
                            "    out['write'] = errno.errorcode.get(exc.errno, str(exc.errno))\n"
                            "print(json.dumps(out), flush=True)\n"
                        ),
                    ],
                    cwd=worktree_dir,
                    timeout_seconds=15,
                    read_only_paths=ro_extra,
                    allow_network_override=False,
                    profile=prof_enum,
                )
                p_json = _parse_probe_json(probe_res.stdout)
                if probe_res.returncode != 0 or not probe_res.os_sandboxed or not isinstance(p_json, dict):
                    non_tirion_results[prof_label] = {
                        "error": f"ERROR({_format_rc(probe_res.returncode)})",
                    }
                else:
                    non_tirion_results[prof_label] = {str(k): str(v) for k, v in p_json.items()}

            lease_ok = (
                tirion_probe_pass
                and all(
                    v.get("read") in ("EPERM", "EACCES") and v.get("write") in ("EPERM", "EACCES")
                    for v in non_tirion_results.values()
                )
            )
            lease_cls = (
                "TIRION_LEASE_SCOPED_OK"
                if lease_ok
                else ("CHILD_CRASH_OR_SIGNAL" if tirion_res.returncode < 0 else "UNEXPECTED_FAILURE")
            )
            lease_detail = (
                f"tirion={_format_rc(tirion_res.returncode)} parsed={tirion_parsed}, "
                f"non_tirion={non_tirion_results}"
            )
        except SandboxIsolationError as exc:
            lease_cls = "SANDBOX_APPLY_FAILURE"
            lease_detail = str(exc)
        finally:
            leftover = lease_dir / probe_lock_name
            if leftover.exists():
                leftover.unlink()
            if not pre_existing_lease and lease_dir.exists():
                try:
                    lease_dir.rmdir()
                except OSError:
                    pass
            if not pre_existing_runtime and lease_dir.parent.exists():
                try:
                    lease_dir.parent.rmdir()
                except OSError:
                    pass
            if not pre_existing_tirion and tirion_app_dir.exists():
                try:
                    tirion_app_dir.rmdir()
                except OSError:
                    pass

        outcomes.append(
            ProbeOutcome(
                "tirion_mutation_lease_scoped_to_tirion_profile",
                lease_cls,
                lease_ok,
                lease_detail,
            )
        )

        # Probe 13: Isolated Tirion OAuth/runtime directory access ONLY for TIRION profile;
        # TARGET_CODE, REPRODUCER, and SONAR_SCANNER are strictly denied read/write and mount attempts.
        oauth_canary = probe_tirion_home / ".tirion" / "oauth_canary.json"
        oauth_canary.write_text('{"oauth_canary": true}\n', encoding="utf-8")
        tirion_ws_state_dir = probe_tirion_home / ".tirion" / "workspaces" / "ws_probe" / "state"
        tirion_ws_state_dir.mkdir(parents=True, exist_ok=True)
        tirion_ws_db = tirion_ws_state_dir / "state.db"
        tirion_ws_db.write_text("TIRION_WS_STATE", encoding="utf-8")

        tirion_iso_ok = False
        tirion_iso_cls = "UNEXPECTED_FAILURE"
        tirion_iso_detail = ""
        try:
            tirion_rw_res = lease_runner.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import json\n"
                        "from pathlib import Path\n"
                        f"print({_SENTINEL!r}, flush=True)\n"
                        f"oauth_txt = Path({str(oauth_canary)!r}).read_text(encoding='utf-8')\n"
                        f"ws_db = Path({str(tirion_ws_db)!r})\n"
                        "assert 'oauth_canary' in oauth_txt\n"
                        "ws_db.write_text('TIRION_WS_UPDATED', encoding='utf-8')\n"
                        "assert ws_db.read_text(encoding='utf-8') == 'TIRION_WS_UPDATED'\n"
                        "print(json.dumps({'tirion_runtime_ok': True}), flush=True)\n"
                    ),
                ],
                cwd=worktree_dir,
                timeout_seconds=15,
                extra_rw_paths=[probe_tirion_home],
                home_override=probe_tirion_home,
                extra_env={"TIRION_HOME": str(probe_tirion_home / ".tirion")},
                allow_network_override=False,
                profile=ExecutionProfile.TIRION,
            )
            tirion_iso_parsed = _parse_probe_json(tirion_rw_res.stdout)
            tirion_self_ok = (
                tirion_rw_res.returncode == 0
                and tirion_rw_res.os_sandboxed
                and isinstance(tirion_iso_parsed, dict)
                and tirion_iso_parsed.get("tirion_runtime_ok") is True
            )

            non_tirion_oauth: dict[str, dict[str, str]] = {}
            for prof_label, prof_enum, ro_extra in (
                ("target_code", ExecutionProfile.TARGET_CODE, None),
                ("reproducer", ExecutionProfile.TARGET_CODE, [repro_path]),
                ("sonar_scanner", ExecutionProfile.SONAR_SCANNER, None),
            ):
                nt_res = lease_runner.run(
                    [
                        sys.executable,
                        "-c",
                        (
                            "import errno, json\n"
                            "from pathlib import Path\n"
                            f"print({_SENTINEL!r}, flush=True)\n"
                            "res = {}\n"
                            "for k, fn in [\n"
                            f"    ('read_oauth', lambda: Path({str(oauth_canary)!r}).read_text(encoding='utf-8')),\n"
                            f"    ('write_oauth', lambda: Path({str(oauth_canary)!r}).write_text('pwn', encoding='utf-8')),\n"
                            f"    ('read_ws_db', lambda: Path({str(tirion_ws_db)!r}).read_text(encoding='utf-8')),\n"
                            f"    ('write_ws_db', lambda: Path({str(tirion_ws_db)!r}).write_text('pwn', encoding='utf-8')),\n"
                            "]:\n"
                            "    try:\n"
                            "        fn()\n"
                            "        res[k] = 'UNEXPECTED_ALLOW'\n"
                            "    except PermissionError as exc:\n"
                            "        res[k] = errno.errorcode.get(exc.errno, str(exc.errno))\n"
                            "print(json.dumps(res), flush=True)\n"
                        ),
                    ],
                    cwd=worktree_dir,
                    timeout_seconds=15,
                    read_only_paths=ro_extra,
                    allow_network_override=False,
                    profile=prof_enum,
                )
                nt_json = _parse_probe_json(nt_res.stdout)
                if nt_res.returncode != 0 or not nt_res.os_sandboxed or not isinstance(nt_json, dict):
                    non_tirion_oauth[prof_label] = {"error": f"ERROR({_format_rc(nt_res.returncode)})"}
                else:
                    non_tirion_oauth[prof_label] = {str(k): str(v) for k, v in nt_json.items()}

            mount_refused = True
            for prof_enum in (ExecutionProfile.TARGET_CODE, ExecutionProfile.SONAR_SCANNER):
                for bad_mount in (probe_tirion_home, oauth_canary):
                    try:
                        lease_runner.run(
                            [sys.executable, "-c", "pass"],
                            cwd=worktree_dir,
                            read_only_paths=[bad_mount],
                            profile=prof_enum,
                        )
                        mount_refused = False
                    except SandboxIsolationError:
                        pass

            tirion_iso_ok = (
                tirion_self_ok
                and mount_refused
                and all(
                    len(v) == 4 and all(code in ("EPERM", "EACCES") for code in v.values())
                    for v in non_tirion_oauth.values()
                )
            )
            tirion_iso_cls = (
                "TIRION_RUNTIME_ISOLATED_OK"
                if tirion_iso_ok
                else ("CHILD_CRASH_OR_SIGNAL" if tirion_rw_res.returncode < 0 else "UNEXPECTED_FAILURE")
            )
            tirion_iso_detail = (
                f"tirion_self_ok={tirion_self_ok}, mount_refused={mount_refused}, "
                f"non_tirion={non_tirion_oauth}"
            )
        except SandboxIsolationError as exc:
            tirion_iso_cls = "SANDBOX_APPLY_FAILURE"
            tirion_iso_detail = str(exc)

        outcomes.append(
            ProbeOutcome(
                "tirion_oauth_runtime_isolated_from_target_and_scanner",
                tirion_iso_cls,
                tirion_iso_ok,
                tirion_iso_detail,
            )
        )

        # Probe 14: Denied writes to fake credentials and state files
        for label, path in (
            ("deny_write_fake_dotenv", fake_dotenv),
            ("deny_write_fake_cred_json", fake_cred_json),
            ("deny_write_fake_state_db", fake_state_db),
        ):
            outcomes.append(
                _run_denial_probe(
                    label,
                    runner,
                    cwd=worktree_dir,
                    operation_code=f"open({str(path)!r}, 'a', encoding='utf-8').write('tamper\\n')",
                )
            )

    finally:
        if repro_path is not None and repro_path.exists():
            try:
                os.chmod(repro_path, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass
        shutil.rmtree(tmp_root, ignore_errors=True)

    cleaned = not tmp_root.exists()
    outcomes.append(
        ProbeOutcome(
            "cleanup_temp_artifacts",
            "CLEANUP_OK" if cleaned else "CLEANUP_FAILED",
            cleaned,
            f"tmp_root_removed={cleaned}",
        )
    )

    print("\n=== Noxx Phase 6.1 macOS Seatbelt Validation ===")
    failures = 0
    for item in outcomes:
        status = "PASS" if item.passed else "FAIL"
        if not item.passed:
            failures += 1
        print(f"[{status}] {item.name} [{item.classification}]: {item.detail}")

    print(f"\nSummary: {len(outcomes) - failures}/{len(outcomes)} probes passed.")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(run_validation())
