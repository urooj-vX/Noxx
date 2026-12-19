"""Centralized OS-enforced execution policy and isolated sandbox runner."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

SENSITIVE_ENV_VARS = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "SONAR_TOKEN",
        "OMEGA_TOKEN",
        "OMEGA_SERVE_TOKEN",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "NPM_TOKEN",
        "PYPI_API_TOKEN",
        "SSH_AUTH_SOCK",
    }
)

ALLOWED_ENV_KEYS = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "PYTHONIOENCODING",
    "VIRTUAL_ENV",
)


class ExecutionProfile(StrEnum):
    """Centralized execution profiles enforced via SandboxRunner."""

    TARGET_CODE = "target_code"
    TIRION = "tirion"
    SONAR_SCANNER = "sonar_scanner"


class SandboxIsolationError(RuntimeError):
    """Raised when required OS-level sandbox isolation cannot be established (fail-closed)."""


@dataclass(frozen=True)
class SandboxResult:
    """Result of running a command inside the centralized execution policy."""

    command: list[str]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    os_sandboxed: bool = False
    profile: str = ExecutionProfile.TARGET_CODE.value

    @property
    def combined_output(self) -> str:
        parts = [p for p in (self.stdout.strip(), self.stderr.strip()) if p]
        return "\n".join(parts)


def _sbpl_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _literal_ancestor_read_rules(
    targets: list[Path],
    *,
    blocked_subpaths: list[Path] | None = None,
) -> list[str]:
    """Grant non-recursive `file-read-data` ONLY on exact parent directories of `targets`."""
    blocked = [p.resolve() for p in (blocked_subpaths or [])]
    ancestors: list[Path] = []
    for target in targets:
        cur = Path("/")
        for part in target.resolve().parts[1:-1]:
            cur = cur / part
            if any(cur == b or cur.is_relative_to(b) for b in blocked):
                continue
            ancestors.append(cur)
    return [
        f"(allow file-read-data (literal {_sbpl_quote(str(anc))}))"
        for anc in dict.fromkeys(ancestors)
    ]


_SONAR_GIT_LITERAL_RELS = (
    "HEAD",
    "config",
    "index",
    "packed-refs",
    "description",
    "shallow",
    "commondir",
    "info/exclude",
)
_SONAR_GIT_SUBPATH_RELS = ("objects", "refs")


def _resolve_external_git_meta_dir(
    worktree_dir: Path,
    *,
    blocked_roots: list[Path],
) -> Path | None:
    """Resolve the single-issue `git_meta/<name>` dir ONLY if `.git` points strictly to it."""
    resolved = worktree_dir.resolve()
    dot_git = resolved / ".git"
    if not dot_git.is_file():
        return None
    try:
        raw = dot_git.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError:
        return None

    gitdir_line = next((ln.strip() for ln in raw.splitlines() if ln.strip().startswith("gitdir:")), "")
    if not gitdir_line:
        return None
    target_str = gitdir_line.split(":", 1)[1].strip()
    if not target_str:
        return None
    pointed = Path(target_str)
    pointed = (resolved / pointed).resolve() if not pointed.is_absolute() else pointed.resolve()

    expected = (resolved.parent.parent / "git_meta" / resolved.name).resolve()
    if pointed != expected:
        return None
    if not (expected.is_dir() and (expected / "HEAD").is_file() and (expected / "config").is_file()):
        return None
    if any(expected == b or expected.is_relative_to(b) for b in blocked_roots):
        return None
    return expected


def _sonar_git_meta_read_rules(git_meta_dir: Path) -> list[str]:
    """Emit scoped, read-only SBPL rules for one sanitized issue git_meta directory (no hooks/writes)."""
    git_meta_root = git_meta_dir.parent
    literal_files = " ".join(
        f"(literal {_sbpl_quote(str(git_meta_dir / rel))})" for rel in _SONAR_GIT_LITERAL_RELS
    )
    subpath_dirs = " ".join(
        f"(subpath {_sbpl_quote(str(git_meta_dir / rel))})" for rel in _SONAR_GIT_SUBPATH_RELS
    )
    return [
        # Scoped read-only Git metadata for SonarScanner/JGit SCM initialization (single issue only)
        (
            f"(allow file-read-data "
            f"(literal {_sbpl_quote(str(git_meta_root))}) "
            f"(literal {_sbpl_quote(str(git_meta_dir))}) "
            f"(literal {_sbpl_quote(str(git_meta_dir / 'info'))}))"
        ),
        f"(allow file-read* {literal_files} {subpath_dirs})",
        f"(deny file-write* (subpath {_sbpl_quote(str(git_meta_dir))}))",
        (
            f"(deny file-read* file-write* "
            f"(subpath {_sbpl_quote(str(git_meta_dir / 'hooks'))}) "
            f"(subpath {_sbpl_quote(str(git_meta_dir / 'logs'))}) "
            f"(literal {_sbpl_quote(str(git_meta_dir / 'info' / 'attributes'))}))"
        ),
    ]


def _expand_denied_paths(paths: list[Path]) -> list[Path]:
    """Expand sensitive files like SQLite DBs and .env files to include WAL/SHM and .env.* variants."""
    expanded: list[Path] = []
    for raw in paths:
        resolved = raw.resolve()
        expanded.append(resolved)
        if resolved.suffix == ".db" or resolved.name == "state.db":
            expanded.append(resolved.with_name(f"{resolved.name}-wal"))
            expanded.append(resolved.with_name(f"{resolved.name}-shm"))
        if resolved.name == ".env" and resolved.parent.is_dir():
            for sibling in resolved.parent.glob(".env.*"):
                expanded.append(sibling.resolve())
    return list(dict.fromkeys(expanded))


def _resolve_real_home() -> Path:
    """Resolve the user's real OS home directory even if HOME env was overridden."""
    try:
        import pwd

        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except Exception:  # noqa: BLE001
        return Path.home().resolve()


class SandboxRunner:
    """Centralized OS-level containment (macOS Seatbelt / Linux bwrap) with fail-closed policy."""

    def __init__(
        self,
        sandbox_home: Path,
        *,
        require_os_sandbox: bool = True,
        allow_network: bool = False,
        sandbox_exec_binary: str = "/usr/bin/sandbox-exec",
        denied_read_paths: list[Path] | None = None,
        tirion_home: Path | None = None,
    ) -> None:
        self.sandbox_home = sandbox_home.resolve()
        self.sandbox_home.mkdir(parents=True, exist_ok=True)
        self.tirion_home = (tirion_home or (self.sandbox_home.parent / "tirion_home")).resolve()
        if self.tirion_home.is_relative_to(self.sandbox_home) or self.sandbox_home.is_relative_to(
            self.tirion_home
        ):
            raise SandboxIsolationError(
                "Dedicated tirion_home must remain separate from sandbox_home so "
                "non-TIRION profiles cannot access Tirion OAuth credentials."
            )
        self.runs_tmp_root = self.sandbox_home / "runs_tmp"
        self.runs_tmp_root.mkdir(parents=True, exist_ok=True)
        self.require_os_sandbox = require_os_sandbox
        self.allow_network = allow_network
        self.sandbox_exec_binary = sandbox_exec_binary
        self.denied_read_paths = _expand_denied_paths(list(denied_read_paths or []))

    def create_run_tmp_dir(self, prefix: str = "run-") -> Path:
        """Create a dedicated per-run temporary directory inside `sandbox_home`."""
        return Path(tempfile.mkdtemp(prefix=prefix, dir=str(self.runs_tmp_root))).resolve()

    def _resolve_scanner_git_meta(self, resolved_wt: Path) -> Path | None:
        """Return sanitized single-issue `git_meta/<name>` dir outside sensitive/credential roots."""
        real_home = _resolve_real_home()
        blocked_roots = [
            real_home / ".ssh",
            real_home / ".config" / "gh",
            real_home / ".tirion",
            real_home / ".aws",
            real_home / ".netrc",
            real_home / ".git-credentials",
            real_home / ".gitconfig",
            self.tirion_home,
            self.sandbox_home,
            *[p for p in self.denied_read_paths if p.name != "git_meta"],
        ]
        return _resolve_external_git_meta_dir(resolved_wt, blocked_roots=blocked_roots)

    def build_clean_env(
        self,
        *,
        extra_pythonpath: list[Path] | None = None,
        home_override: Path | None = None,
        tmp_dir: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Construct an allowlisted environment without host secrets or host HOME."""
        clean: dict[str, str] = {}
        for key in ALLOWED_ENV_KEYS:
            if key in os.environ and key not in SENSITIVE_ENV_VARS:
                clean[key] = os.environ[key]

        effective_home = (home_override or self.sandbox_home).resolve()
        effective_home.mkdir(parents=True, exist_ok=True)
        effective_tmp = (tmp_dir or self.create_run_tmp_dir()).resolve()
        effective_tmp.mkdir(parents=True, exist_ok=True)

        clean["HOME"] = str(effective_home)
        clean["TMPDIR"] = str(effective_tmp)
        clean["TEMP"] = str(effective_tmp)
        clean["TMP"] = str(effective_tmp)
        clean["GIT_CONFIG_GLOBAL"] = "/dev/null"
        clean["GIT_CONFIG_SYSTEM"] = "/dev/null"
        clean["GIT_CONFIG_NOSYSTEM"] = "1"
        clean["GIT_TERMINAL_PROMPT"] = "0"
        clean["GIT_ASKPASS"] = ""
        clean["PYTHONDONTWRITEBYTECODE"] = "1"
        clean["NOXX_SANDBOXED"] = "1"

        if extra_pythonpath:
            clean["PYTHONPATH"] = os.pathsep.join(str(p.resolve()) for p in extra_pythonpath)

        if extra_env:
            clean.update(extra_env)

        return clean

    def build_macos_seatbelt_profile(
        self,
        *,
        worktree_dir: Path,
        read_only_paths: list[Path] | None = None,
        extra_rw_paths: list[Path] | None = None,
        run_tmp_dir: Path | None = None,
        allow_network_override: bool | None = None,
        profile: ExecutionProfile = ExecutionProfile.TARGET_CODE,
        tirion_home_dir: Path | None = None,
    ) -> str:
        """Build a minimal-writable, deny-default macOS Seatbelt (.sb) policy."""
        resolved_wt = worktree_dir.resolve()
        effective_tmp = (run_tmp_dir or self.create_run_tmp_dir()).resolve()

        ro_paths: list[Path] = [
            Path("/System"),
            Path("/System/Cryptexes"),
            Path("/System/Volumes/Preboot/Cryptexes"),
            Path("/usr"),
            Path("/bin"),
            Path("/sbin"),
            Path("/Library"),
            Path("/Library/Apple"),
            Path("/opt/homebrew"),
            Path("/private/var/db"),
            Path("/dev"),
            Path(sys.prefix).resolve(),
            Path(sys.base_prefix).resolve(),
        ]
        for path in read_only_paths or []:
            ro_paths.append(path.resolve())

        dedup_ro = list(dict.fromkeys(ro_paths))
        ro_subpaths = " ".join(f"(subpath {_sbpl_quote(str(p))})" for p in dedup_ro)

        # Minimal writable surface: ONLY the isolated workspace, sandbox_home, and per-run tmp dir.
        # Host /private/tmp and /private/var/folders are intentionally NOT broadly writable.
        rw_paths = list(
            dict.fromkeys(
                [
                    resolved_wt,
                    self.sandbox_home,
                    effective_tmp,
                    *[p.resolve() for p in (extra_rw_paths or [])],
                ]
            )
        )
        rw_subpaths = " ".join(f"(subpath {_sbpl_quote(str(p))})" for p in rw_paths)

        real_home = _resolve_real_home()
        tirion_app_support_dir = (
            real_home / "Library" / "Application Support" / "Tirion"
        ).resolve()
        tirion_lease_dir = (
            tirion_app_support_dir / "runtime" / "file-mutation-leases-v1"
        ).resolve()

        extra_denied: list[Path] = []
        if profile != ExecutionProfile.TIRION:
            extra_denied.extend(
                [
                    self.tirion_home,
                    self.tirion_home / ".tirion",
                    tirion_app_support_dir,
                ]
            )
        sensitive_paths = list(
            dict.fromkeys(
                [
                    real_home / ".ssh",
                    real_home / ".config" / "gh",
                    real_home / ".tirion",
                    real_home / ".aws",
                    real_home / ".netrc",
                    real_home / ".git-credentials",
                    real_home / ".gitconfig",
                    *extra_denied,
                    *self.denied_read_paths,
                ]
            )
        )
        deny_subpaths = " ".join(f"(subpath {_sbpl_quote(str(p))})" for p in sensitive_paths)
        wt_git_dir = resolved_wt / ".git"

        allow_net = self.allow_network if allow_network_override is None else allow_network_override
        network_rule = "(allow network*)" if allow_net else "(deny network*)"

        extra_profile_rules: list[str] = []
        post_deny_profile_rules: list[str] = []
        if profile == ExecutionProfile.TIRION:
            # Tirion validates parent directory ownership/mode with O_RDONLY from `/` down
            # to `$TIRION_HOME/workspaces` and `~/Library/Application Support/Tirion/runtime/file-mutation-leases-v1`.
            # Grant non-recursive literal `file-read-data` ONLY on exact ancestor directories
            # (never subpaths like `~/Library` or `~/Library/Application Support`), leaving sensitive paths denied.
            ancestor_targets = [
                resolved_wt,
                self.sandbox_home,
                self.tirion_home,
                tirion_lease_dir,
            ]
            resolved_tirion: Path | None = None
            if tirion_home_dir is not None:
                candidate = tirion_home_dir.resolve()
                if candidate.is_relative_to(self.tirion_home) and not candidate.is_relative_to(
                    self.sandbox_home
                ):
                    resolved_tirion = candidate
                    ancestor_targets.append(candidate)
            extra_profile_rules.extend(
                _literal_ancestor_read_rules(ancestor_targets, blocked_subpaths=sensitive_paths)
            )
            # Scoped read/write exclusively for Tirion's local file-mutation lease directory,
            # plus exact directory creation on its immediate missing parents without exposing siblings.
            extra_profile_rules.append(
                "(allow file-write-create "
                f"(literal {_sbpl_quote(str(tirion_app_support_dir))}) "
                f"(literal {_sbpl_quote(str(tirion_lease_dir.parent))}))"
            )
            extra_profile_rules.append(
                f"(allow file-read* file-write* (subpath {_sbpl_quote(str(tirion_lease_dir))}))"
            )

            if resolved_tirion is not None:
                # Permit Tirion's own isolated workspace state.db* AFTER the blanket state.db deny,
                # strictly scoped inside dedicated tirion_home/.tirion/workspaces/<id>/state/.
                # Host/Noxx runtime_dir deny_subpaths still follows below and always wins.
                ws_state_regex = (
                    rf"^{re.escape(str(resolved_tirion))}/workspaces/[^/]+/state/state\.db(-wal|-shm)?$"
                ).replace('"', '\\"')
                extra_profile_rules.append(
                    f'(allow file-read* file-write* (regex #"{ws_state_regex}"))'
                )
        elif profile == ExecutionProfile.SONAR_SCANNER:
            # SonarScanner (Java Path.toRealPath(LinkOption.NOFOLLOW_LINKS)) opens each
            # parent directory from `/` down to the worktree and scanner home with O_RDONLY.
            # Grant non-recursive literal `file-read-data` ONLY on exact ancestor directories
            # (never subpaths like `/private` or `/Users`), keeping unrelated paths denied.
            scanner_targets = [*rw_paths, *(p.resolve() for p in (read_only_paths or []))]
            ext_git_meta = self._resolve_scanner_git_meta(resolved_wt)
            if ext_git_meta is not None:
                scanner_targets.append(ext_git_meta.parent)
                post_deny_profile_rules.extend(_sonar_git_meta_read_rules(ext_git_meta))
            extra_profile_rules.extend(
                _literal_ancestor_read_rules(scanner_targets, blocked_subpaths=sensitive_paths)
            )

        rules = [
            "(version 1)",
            "(deny default)",
            "(allow process-exec process-fork)",
            "(allow sysctl-read)",
            "(allow mach-lookup)",
            "(allow signal (target self))",
            "(allow file-read-metadata)",
            '(allow file-read-data (literal "/"))',
            '(allow file-ioctl (literal "/dev/dtracehelper"))',
            '(allow ipc-posix-shm-read-data (ipc-posix-name "apple.shm.notification_center") (ipc-posix-name-prefix "apple.cfprefs."))',
            f"(allow file-read* {ro_subpaths})",
            f"(allow file-map-executable {ro_subpaths} (subpath {_sbpl_quote(str(resolved_wt))}))",
            f"(allow file-read* file-write* {rw_subpaths})",
            '(allow file-write* (literal "/dev/null"))',
            # Protect .git metadata/config inside workspace from target modification
            f"(deny file-write* (subpath {_sbpl_quote(str(wt_git_dir))}))",
            # Protect .env, .env.*, and SQLite WAL/SHM files anywhere from accidental exposure
            '(deny file-read* file-write* (regex #"^.*/\\.env(\\..*)?$"))',
            '(deny file-read* file-write* (regex #"^.*/state\\.db(-wal|-shm)?$"))',
            *extra_profile_rules,
            f"(deny file-read* file-write* {deny_subpaths})",
            *post_deny_profile_rules,
            network_rule,
        ]
        return "\n".join(rules)

    def _wrap_os_sandbox(
        self,
        command: list[str],
        *,
        worktree_dir: Path,
        read_only_paths: list[Path] | None = None,
        extra_rw_paths: list[Path] | None = None,
        run_tmp_dir: Path | None = None,
        allow_network_override: bool | None = None,
        profile: ExecutionProfile = ExecutionProfile.TARGET_CODE,
        tirion_home_dir: Path | None = None,
    ) -> tuple[list[str], bool]:
        if profile != ExecutionProfile.TIRION:
            tirion_app_support_dir = (
                _resolve_real_home() / "Library" / "Application Support" / "Tirion"
            ).resolve()
            for candidate in read_only_paths or []:
                resolved = candidate.resolve()
                if resolved.is_relative_to(self.tirion_home) or resolved.is_relative_to(
                    tirion_app_support_dir
                ):
                    raise SandboxIsolationError(
                        "Non-TIRION execution profiles cannot mount dedicated Tirion directories."
                    )
            for candidate in extra_rw_paths or []:
                resolved = candidate.resolve()
                if (
                    resolved.is_relative_to(self.tirion_home)
                    or self.tirion_home.is_relative_to(resolved)
                    or resolved.is_relative_to(tirion_app_support_dir)
                    or tirion_app_support_dir.is_relative_to(resolved)
                ):
                    raise SandboxIsolationError(
                        "Non-TIRION execution profiles cannot mount dedicated Tirion directories."
                    )

        if not self.require_os_sandbox:
            return list(command), False

        allow_net = self.allow_network if allow_network_override is None else allow_network_override
        effective_tmp = (run_tmp_dir or self.create_run_tmp_dir()).resolve()

        if sys.platform == "darwin":
            sb_bin = shutil.which(self.sandbox_exec_binary) or (
                self.sandbox_exec_binary if Path(self.sandbox_exec_binary).exists() else None
            )
            if not sb_bin:
                raise SandboxIsolationError(
                    f"macOS sandbox-exec not found at {self.sandbox_exec_binary}; "
                    "refusing to execute outside OS isolation. "
                    "Run on macOS with Seatbelt or inside a Docker/VM container."
                )
            sb_profile = self.build_macos_seatbelt_profile(
                worktree_dir=worktree_dir,
                read_only_paths=read_only_paths,
                extra_rw_paths=extra_rw_paths,
                run_tmp_dir=effective_tmp,
                allow_network_override=allow_net,
                profile=profile,
                tirion_home_dir=tirion_home_dir,
            )
            return [sb_bin, "-p", sb_profile, *command], True

        if sys.platform.startswith("linux"):
            bwrap = shutil.which("bwrap")
            if bwrap:
                ro_binds: list[str] = []
                for base in ("/usr", "/bin", "/lib", "/lib64", "/etc"):
                    if Path(base).exists():
                        ro_binds.extend(["--ro-bind", base, base])
                for p in read_only_paths or []:
                    resolved = p.resolve()
                    target_bind = resolved.parent if resolved.is_file() else resolved
                    ro_binds.extend(["--ro-bind", str(target_bind), str(target_bind)])
                resolved_wt = worktree_dir.resolve()
                if profile == ExecutionProfile.SONAR_SCANNER:
                    ext_git_meta = self._resolve_scanner_git_meta(resolved_wt)
                    if ext_git_meta is not None:
                        for rel in (*_SONAR_GIT_LITERAL_RELS, *_SONAR_GIT_SUBPATH_RELS):
                            candidate = ext_git_meta / rel
                            if candidate.exists():
                                ro_binds.extend(["--ro-bind", str(candidate), str(candidate)])
                rw_binds = [
                    "--bind",
                    str(resolved_wt),
                    str(resolved_wt),
                    "--bind",
                    str(self.sandbox_home),
                    str(self.sandbox_home),
                    "--bind",
                    str(effective_tmp),
                    str(effective_tmp),
                ]
                for extra in extra_rw_paths or []:
                    resolved_extra = extra.resolve()
                    rw_binds.extend(["--bind", str(resolved_extra), str(resolved_extra)])
                cmd = [
                    bwrap,
                    "--unshare-all",
                    "--die-with-parent",
                    *ro_binds,
                    *rw_binds,
                    "--tmpfs",
                    "/tmp",
                    "--proc",
                    "/proc",
                    "--dev",
                    "/dev",
                    *([] if allow_net else ["--unshare-net"]),
                    "--",
                    *command,
                ]
                return cmd, True

        raise SandboxIsolationError(
            f"No supported OS sandbox active on platform {sys.platform!r}; "
            "refusing to run untrusted code unsandboxed. Use a Docker/VM execution environment."
        )

    def run(
        self,
        command: list[str],
        *,
        cwd: Path,
        timeout_seconds: int = 180,
        extra_pythonpath: list[Path] | None = None,
        read_only_paths: list[Path] | None = None,
        extra_rw_paths: list[Path] | None = None,
        home_override: Path | None = None,
        extra_env: dict[str, str] | None = None,
        allow_network_override: bool | None = None,
        profile: ExecutionProfile = ExecutionProfile.TARGET_CODE,
    ) -> SandboxResult:
        """Execute a command under the centralized OS isolation and environment policy."""
        if home_override is not None and profile != ExecutionProfile.TIRION:
            resolved_home_override = home_override.resolve()
            tirion_app_support_dir = (
                _resolve_real_home() / "Library" / "Application Support" / "Tirion"
            ).resolve()
            if resolved_home_override.is_relative_to(
                self.tirion_home
            ) or resolved_home_override.is_relative_to(tirion_app_support_dir):
                raise SandboxIsolationError(
                    "Non-TIRION execution profiles cannot override HOME to dedicated Tirion directories."
                )
        run_tmp = self.create_run_tmp_dir(prefix=f"{profile.value}-")
        try:
            env = self.build_clean_env(
                extra_pythonpath=extra_pythonpath,
                home_override=home_override,
                tmp_dir=run_tmp,
                extra_env=extra_env,
            )
            tirion_home_dir: Path | None = None
            if profile == ExecutionProfile.TIRION and extra_env and "TIRION_HOME" in extra_env:
                tirion_home_dir = Path(extra_env["TIRION_HOME"])
            wrapped_cmd, os_sandboxed = self._wrap_os_sandbox(
                command,
                worktree_dir=cwd,
                read_only_paths=read_only_paths,
                extra_rw_paths=extra_rw_paths,
                run_tmp_dir=run_tmp,
                allow_network_override=allow_network_override,
                profile=profile,
                tirion_home_dir=tirion_home_dir,
            )
            try:
                proc = subprocess.run(
                    wrapped_cmd,
                    cwd=str(cwd),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    check=False,
                )
                if os_sandboxed and proc.returncode != 0 and (
                    "sandbox_apply:" in proc.stderr
                    or (
                        "sandbox-exec:" in proc.stderr
                        and "execvp()" not in proc.stderr
                    )
                ):
                    raise SandboxIsolationError(
                        "OS sandbox failed to apply "
                        f"({proc.stderr.strip()}). Refusing unsandboxed host execution; "
                        "run on an un-nested macOS host or inside a Docker/VM container."
                    )
                if os_sandboxed and proc.returncode != 0 and "execvp()" in proc.stderr:
                    return SandboxResult(
                        command=list(command),
                        returncode=127,
                        stdout=proc.stdout,
                        stderr=proc.stderr,
                        timed_out=False,
                        os_sandboxed=os_sandboxed,
                        profile=profile.value,
                    )
                return SandboxResult(
                    command=list(command),
                    returncode=proc.returncode,
                    stdout=proc.stdout,
                    stderr=proc.stderr,
                    timed_out=False,
                    os_sandboxed=os_sandboxed,
                    profile=profile.value,
                )
            except subprocess.TimeoutExpired as exc:
                stdout = (
                    exc.stdout.decode("utf-8", errors="replace")
                    if isinstance(exc.stdout, bytes)
                    else (exc.stdout or "")
                )
                stderr = (
                    exc.stderr.decode("utf-8", errors="replace")
                    if isinstance(exc.stderr, bytes)
                    else (exc.stderr or "")
                )
                return SandboxResult(
                    command=list(command),
                    returncode=124,
                    stdout=stdout,
                    stderr=f"{stderr}\nCommand timed out after {timeout_seconds}s".strip(),
                    timed_out=True,
                    os_sandboxed=os_sandboxed,
                    profile=profile.value,
                )
        finally:
            shutil.rmtree(run_tmp, ignore_errors=True)
