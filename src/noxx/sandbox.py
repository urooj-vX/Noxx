"""Centralized OS-enforced execution policy and isolated sandbox runner."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from noxx.bounded_parsers import SANDBOX_CAPTURE_BYTES, SANDBOX_OUTPUT_HARD_LIMIT, read_capped
from noxx.containment import CONTAINMENT_ENV_VAR, ContainmentError, ProcessContainer

if TYPE_CHECKING:
    from noxx.config import NoxxConfig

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


class ContainmentGuarantee(StrEnum):
    """What actually bounds the lifetime of processes started by one sandboxed command (12.2.12).

    Only `SEATBELT_NO_FORK` is a verified security boundary on this platform: the kernel refuses
    every process creation (`fork`, `vfork`, `posix_spawn`) inside the sandbox, so the command is a
    single process that Noxx holds unreaped and terminates itself; no descendant can exist to
    escape. `LINUX_PID_NAMESPACE` relies on bubblewrap's PID namespace and has NOT been verified on
    a Linux host. `BEST_EFFORT` (explicit operator opt-in for profiles that must create processes)
    and `NONE` (OS sandbox disabled) are NOT security boundaries.
    """

    SEATBELT_NO_FORK = "seatbelt-no-fork"
    LINUX_PID_NAMESPACE = "linux-pid-namespace(unverified)"
    BEST_EFFORT = "best-effort(not-a-security-boundary)"
    NONE = "none(os-sandbox-disabled)"


# sysctl names target code may read (12.2.12, R3). A blanket `(allow sysctl-read)` exposes
# `KERN_PROCARGS2`, i.e. the argv AND environment of every same-uid process (including Noxx's own
# `SONAR_TOKEN`). These are the static machine/OS facts language runtimes query at start-up.
_SYSCTL_READ_PREFIXES = ("hw.", "machdep.", "kern.os", "vm.")
_SYSCTL_READ_NAMES = (
    "kern.version",
    "kern.hostname",
    "kern.boottime",
    "kern.argmax",
    "kern.maxfiles",
    "kern.maxfilesperproc",
    "kern.maxproc",
    "kern.ngroups",
    "kern.secure_kernel",
    "kern.usrstack64",
    "kern.safeboot",
    "kern.bootargs",
    "kern.hv_vmm_present",
    "kern.num_tasks",
    "kern.num_threads",
    "kern.wq_max_threads",
    "kern.wq_max_constrained_threads",
    "kern.memorystatus_level",
    "kern.clockrate",
    "sysctl.proc_cputype",
    "sysctl.proc_native",
    "sysctl.proc_translated",
)
# Mach services reachable from TARGET_CODE (12.2.12, R11). Everything else - launchd job
# submission, LaunchServices, XPC helpers, preferences daemons - is denied; these four only answer
# user/group lookups and logging.
_TARGET_MACH_SERVICES = (
    "com.apple.system.opendirectoryd.libinfo",
    "com.apple.system.notification_center",
    "com.apple.logd",
    "com.apple.diagnosticd",
)
_TARGET_NETWORK_MACH_SERVICES = (
    "com.apple.dnssd.service",
    "com.apple.SystemConfiguration.configd",
    "com.apple.SystemConfiguration.DNSConfiguration",
    "com.apple.trustd",
    "com.apple.trustd.agent",
)

_log = logging.getLogger("noxx.sandbox")


class SandboxIsolationError(RuntimeError):
    """Raised when required OS-level sandbox isolation cannot be established (fail-closed)."""


class NetworkPolicy:
    """Phase 1 U8 (Phase 0D M4): default-deny network policy for one sandboxed command.

    The only grant is outbound TCP to specific loopback ports (a broker or mock passed per run).
    There is no `(allow network*)`, no `local ip`, no bind/listen and no Unix-socket connect.
    """

    def __init__(self, loopback_ports: tuple[int, ...] | list[int] = ()) -> None:
        ports = tuple(sorted({int(p) for p in loopback_ports}))
        if any(not (1 <= p <= 65535) for p in ports):
            raise SandboxIsolationError(f"Invalid loopback port in network policy: {ports}")
        self.loopback_ports = ports

    @classmethod
    def deny_all(cls) -> "NetworkPolicy":
        return cls(())

    @classmethod
    def for_loopback_url(cls, url: str) -> "NetworkPolicy":
        """Allow the URL's port only if it is a loopback URL; any other host gets no network."""
        from urllib.parse import urlsplit

        parts = urlsplit(url or "")
        if (parts.hostname or "").lower() not in ("localhost", "127.0.0.1"):
            return cls.deny_all()
        return cls((parts.port or (443 if parts.scheme == "https" else 80),))

    def sbpl_rules(self) -> list[str]:
        return ["(deny network*)", *(
            f'(allow network-outbound (remote ip "localhost:{p}"))' for p in self.loopback_ports)]

    def __repr__(self) -> str:
        return f"NetworkPolicy(loopback_ports={self.loopback_ports})"


_FORBIDDEN_NETWORK_RULE_RE = re.compile(
    r"\(allow network\*|\(allow network-bind|\(allow network-inbound|local ip|\(allow network\)"
    r"|\(allow network-outbound(?! \(remote ip \"localhost:[0-9]{1,5}\"\)\))"
)


def assert_profile_is_safe(profile_text: str, *, real_tirion_dir: Path) -> None:
    """Static guards run on every generated profile before execution (M4, M6)."""
    bad = _FORBIDDEN_NETWORK_RULE_RE.search(profile_text)
    if bad:
        raise SandboxIsolationError(f"Generated sandbox profile contains a forbidden network rule: {bad.group(0)!r}")
    needle = str(real_tirion_dir)
    for line in profile_text.splitlines():
        if needle in line and not line.lstrip().startswith("(deny"):
            raise SandboxIsolationError("Generated sandbox profile grants access to the real Tirion directory.")


def _resolve_network_policy(config_allow: bool, override: "bool | NetworkPolicy | None") -> NetworkPolicy:
    if isinstance(override, NetworkPolicy):
        return override
    if override is None and config_allow:
        raise SandboxIsolationError(
            "[sandbox] allow_network=true is refused (Phase 0D M4): network is a per-profile, per-port policy."
        )
    # `True` no longer means unrestricted network; a caller must pass an explicit NetworkPolicy.
    return NetworkPolicy.deny_all()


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
    # PIDs of descendants that outlived the command and were terminated by containment (N1).
    contained_pids: list[int] = field(default_factory=list)
    containment_method: str = ""
    # `ContainmentGuarantee` value that bounded this command's processes (12.2.12).
    containment_guarantee: str = ""

    @property
    def leaked_descendants(self) -> bool:
        return bool(self.contained_pids)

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


def _path_variants(raw: Path) -> list[Path]:
    """Return raw-normalized, parent-canonical, and fully resolved variants for symlink-safe rules."""
    abs_raw = Path(os.path.abspath(raw))
    variants: list[Path] = [abs_raw]
    try:
        variants.append(abs_raw.parent.resolve() / abs_raw.name)
    except OSError:
        pass
    variants.append(raw.resolve())
    return list(dict.fromkeys(variants))


def _expand_denied_paths(paths: list[Path]) -> list[Path]:
    """Expand sensitive files like SQLite DBs, .env files, and symlinks to include all variants."""
    expanded: list[Path] = []
    for raw in paths:
        for variant in _path_variants(raw):
            expanded.append(variant)
            if variant.suffix == ".db" or variant.name == "state.db":
                expanded.append(variant.with_name(f"{variant.name}-wal"))
                expanded.append(variant.with_name(f"{variant.name}-shm"))
            if variant.name == ".env" and variant.parent.is_dir():
                for sibling in variant.parent.glob(".env.*"):
                    expanded.extend(_path_variants(sibling))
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

    _unsandboxed_warned = False

    @classmethod
    def from_config(cls, config: NoxxConfig) -> SandboxRunner:
        """Build a centralized SandboxRunner enforcing all sensitive path exclusions from config."""
        env_dir = config.config_path.parent if config.config_path else Path.cwd()
        denied = [
            config.state_db_path,
            config.logs_dir,
            config.paths.runtime_dir / "git_meta",
            config.paths.target_repo_dir,
            env_dir / ".env",
        ]
        if config.github.ssh_key_path is not None:
            denied.append(config.github.ssh_key_path)
        if config.github.ssh_key_configured_path is not None:
            denied.append(config.github.ssh_key_configured_path)
        return cls(
            config.sandbox_home_dir,
            require_os_sandbox=config.sandbox.require_os_sandbox,
            allow_network=config.sandbox.allow_network,
            sandbox_exec_binary=config.sandbox.sandbox_exec_binary,
            tirion_home=config.tirion_home_dir,
            denied_read_paths=denied,
            best_effort_forking_profiles=config.sandbox.best_effort_forking_profiles,
        )

    def __init__(
        self,
        sandbox_home: Path,
        *,
        require_os_sandbox: bool = True,
        allow_network: bool = False,
        sandbox_exec_binary: str = "/usr/bin/sandbox-exec",
        denied_read_paths: list[Path] | None = None,
        tirion_home: Path | None = None,
        best_effort_forking_profiles: list[str] | tuple[str, ...] | frozenset[str] | None = None,
    ) -> None:
        self.sandbox_home = sandbox_home.resolve()
        self.sandbox_home.mkdir(parents=True, exist_ok=True)
        self._tirion_home_explicit = tirion_home is not None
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
        # (command, terminated descendant pids) for every run whose descendants outlived it (N1).
        self.leak_log: list[tuple[list[str], list[int]]] = []
        self.require_os_sandbox = require_os_sandbox
        self.allow_network = allow_network
        self.sandbox_exec_binary = sandbox_exec_binary
        self.denied_read_paths = _expand_denied_paths(list(denied_read_paths or []))
        # Profiles the operator explicitly allowed to create processes under best-effort (NOT
        # kernel-guaranteed) descendant containment (12.2.12, R1/R2). Empty by default: every
        # sandboxed command then runs with process creation denied by the kernel.
        known = {p.value for p in ExecutionProfile}
        requested = {str(p).strip() for p in (best_effort_forking_profiles or ()) if str(p).strip()}
        unknown = sorted(requested - known)
        if unknown:
            raise SandboxIsolationError(f"Unknown execution profile(s) in best_effort_forking_profiles: {unknown}")
        self.best_effort_forking_profiles = frozenset(ExecutionProfile(p) for p in requested)
        # Identity anchors for best-effort containment live OUTSIDE every writable path so target
        # code cannot delete them (12.2.11 R1: deleting the private run dir defeated identification).
        self.anchors_root = self.sandbox_home / "anchors"
        self.anchors_root.mkdir(parents=True, exist_ok=True)
        if not require_os_sandbox and not SandboxRunner._unsandboxed_warned:
            SandboxRunner._unsandboxed_warned = True
            _log.warning(
                "require_os_sandbox=false: target code, tests, Tirion and the Sonar scanner run "
                "WITHOUT OS isolation, with this user's full privileges. Use only for trusted code."
            )

    def profile_may_fork(self, profile: ExecutionProfile) -> bool:
        return profile in self.best_effort_forking_profiles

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

        effective_tmp = (tmp_dir or self.create_run_tmp_dir()).resolve()
        effective_tmp.mkdir(parents=True, exist_ok=True)
        # Per-run disposable HOME (N1/N9): a shared writable HOME would let target code - or a
        # descendant that outlived its command - plant state consumed by later runs (including the
        # SonarScanner plugin cache under `sandbox_home/sonar_home`).
        effective_home = (home_override or (effective_tmp / "home")).resolve()
        effective_home.mkdir(parents=True, exist_ok=True)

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
        # Read/write bytecode only under the per-run tmp dir: planted `__pycache__/*.pyc` inside the
        # worktree are never imported, and test runs never create caches in the worktree.
        clean["PYTHONPYCACHEPREFIX"] = str(effective_tmp / "pycache")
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
        allow_network_override: "bool | NetworkPolicy | None" = None,
        profile: ExecutionProfile = ExecutionProfile.TARGET_CODE,
        tirion_home_dir: Path | None = None,
        anchor_path: Path | None = None,
    ) -> str:
        """Build a minimal-writable, deny-default macOS Seatbelt (.sb) policy.

        Process creation is denied unless `profile` is in `best_effort_forking_profiles`
        (12.2.12, R1/R2); other processes' arguments/environment and the process table are not
        readable (R3); Mach services are allowlisted for target code (R11).
        """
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

        # Minimal writable surface: ONLY the isolated workspace and this run's private tmp dir
        # (which contains the per-run HOME). The shared `sandbox_home` is deliberately NOT writable:
        # it holds every later run's tmp root and the SonarScanner home/plugin cache (N9).
        # Host /private/tmp and /private/var/folders are intentionally NOT broadly writable.
        rw_paths = list(
            dict.fromkeys(
                [
                    resolved_wt,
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

        # Phase 1 U10 (M6): the real account's Tirion directory is denied to EVERY profile.
        extra_denied: list[Path] = [tirion_app_support_dir]
        if profile != ExecutionProfile.TIRION:
            extra_denied.extend([self.tirion_home, self.tirion_home / ".tirion"])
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

        net_policy = _resolve_network_policy(self.allow_network, allow_network_override)
        allow_net = bool(net_policy.loopback_ports)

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
            # U10 (M6): no grant on the real account's file-mutation lease directory. Host Tirion
            # is refused by TirionCliRunner; the supported path is a guest account in a VM.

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

        allow_fork = self.profile_may_fork(profile)
        sysctl_filters = " ".join(
            [
                *(f"(sysctl-name-prefix {_sbpl_quote(p)})" for p in _SYSCTL_READ_PREFIXES),
                *(f"(sysctl-name {_sbpl_quote(n)})" for n in _SYSCTL_READ_NAMES),
            ]
        )
        if profile == ExecutionProfile.TARGET_CODE:
            services = [*_TARGET_MACH_SERVICES, *(_TARGET_NETWORK_MACH_SERVICES if allow_net else ())]
            mach_rule = "(allow mach-lookup " + " ".join(
                f"(global-name {_sbpl_quote(n)})" for n in services
            ) + ")"
        else:
            # Tirion and the scanner need DNS/TLS/keychain-adjacent services that cannot be
            # enumerated without running them (no live execution in this phase); residual R11.
            mach_rule = "(allow mach-lookup)"
        process_rules = (
            [
                "(allow process-exec process-fork)",
                "(allow process-info* (target same-sandbox))",
                "(allow signal (target same-sandbox))",
            ]
            if allow_fork
            else ["(allow process-exec)", "(deny process-fork)"]
        )
        anchor_rules: list[str] = []
        if allow_fork and anchor_path is not None:
            anchor_rules.append(
                f"(allow file-read-data file-write-data (literal {_sbpl_quote(str(anchor_path.resolve()))}))"
            )
        rules = [
            "(version 1)",
            "(deny default)",
            *process_rules,
            f"(allow sysctl-read {sysctl_filters})",
            # `KERN_PROCARGS2`/`proc_pidinfo` on other processes would reveal their environment.
            "(deny process-info*)",
            "(allow process-info* (target self))",
            *(["(allow process-info* (target same-sandbox))"] if allow_fork else []),
            mach_rule,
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
            *anchor_rules,
            *net_policy.sbpl_rules(),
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
        allow_network_override: "bool | NetworkPolicy | None" = None,
        profile: ExecutionProfile = ExecutionProfile.TARGET_CODE,
        tirion_home_dir: Path | None = None,
        anchor_path: Path | None = None,
    ) -> tuple[list[str], bool]:
        real_home = _resolve_real_home()
        tirion_app_support_dir = (
            real_home / "Library" / "Application Support" / "Tirion"
        ).resolve()
        host_sensitive_dirs = [
            real_home / ".ssh",
            real_home / ".config" / "gh",
            real_home / ".tirion",
            real_home / ".aws",
            real_home / ".netrc",
            real_home / ".git-credentials",
            real_home / ".gitconfig",
        ]
        blocked_mount_targets = list(
            dict.fromkeys([*self.denied_read_paths, *host_sensitive_dirs])
        )
        non_tirion_strict_ancestors = (
            self._tirion_home_explicit
            or self.tirion_home.exists()
            or sys.platform.startswith("linux")
        )
        for candidate in read_only_paths or []:
            for cand in _path_variants(candidate):
                if profile != ExecutionProfile.TIRION and (
                    cand == self.tirion_home
                    or cand.is_relative_to(self.tirion_home)
                    or (non_tirion_strict_ancestors and self.tirion_home.is_relative_to(cand))
                    or cand == tirion_app_support_dir
                    or cand.is_relative_to(tirion_app_support_dir)
                    or tirion_app_support_dir.is_relative_to(cand)
                ):
                    raise SandboxIsolationError(
                        "Non-TIRION execution profiles cannot mount dedicated Tirion directories."
                    )
                for blocked in blocked_mount_targets:
                    if cand == blocked or cand.is_relative_to(blocked) or blocked.is_relative_to(cand):
                        raise SandboxIsolationError(
                            f"Refusing read-only mount overlapping denied/sensitive path ({candidate} <-> {blocked})."
                        )
        for candidate in extra_rw_paths or []:
            for cand in _path_variants(candidate):
                if profile != ExecutionProfile.TIRION and (
                    cand == self.tirion_home
                    or cand.is_relative_to(self.tirion_home)
                    or self.tirion_home.is_relative_to(cand)
                    or cand == tirion_app_support_dir
                    or cand.is_relative_to(tirion_app_support_dir)
                    or tirion_app_support_dir.is_relative_to(cand)
                ):
                    raise SandboxIsolationError(
                        "Non-TIRION execution profiles cannot mount dedicated Tirion directories."
                    )
                for blocked in blocked_mount_targets:
                    if cand == blocked or cand.is_relative_to(blocked) or blocked.is_relative_to(cand):
                        raise SandboxIsolationError(
                            f"Refusing writable mount overlapping denied/sensitive path ({candidate} <-> {blocked})."
                        )

        if not self.require_os_sandbox:
            return list(command), False

        net_policy = _resolve_network_policy(self.allow_network, allow_network_override)
        allow_net = False  # bwrap cannot scope by port: Linux always unshares the network namespace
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
                allow_network_override=net_policy,
                profile=profile,
                tirion_home_dir=tirion_home_dir,
                anchor_path=anchor_path,
            )
            assert_profile_is_safe(sb_profile, real_tirion_dir=tirion_app_support_dir)
            return [sb_bin, "-p", sb_profile, *command], True

        if sys.platform.startswith("linux"):
            bwrap = shutil.which("bwrap")
            if bwrap:
                linux_blocked_raw = list(blocked_mount_targets)
                if profile != ExecutionProfile.TIRION:
                    linux_blocked_raw.extend([self.tirion_home, tirion_app_support_dir])
                linux_blocked = list(
                    dict.fromkeys(
                        variant
                        for target in linux_blocked_raw
                        for variant in _path_variants(target)
                    )
                )

                def _assert_bwrap_safe(
                    bind_target: Path, *, allow_git_meta_root: bool = False
                ) -> None:
                    for b_variant in _path_variants(bind_target):
                        for blk in linux_blocked:
                            if allow_git_meta_root and blk.name == "git_meta":
                                continue
                            if (
                                b_variant == blk
                                or b_variant.is_relative_to(blk)
                                or blk.is_relative_to(b_variant)
                            ):
                                raise SandboxIsolationError(
                                    f"Refusing bwrap bind overlapping denied/sensitive path ({bind_target} <-> {blk})."
                                )

                ro_binds: list[str] = []
                for base in ("/usr", "/bin", "/lib", "/lib64", "/etc"):
                    if Path(base).exists():
                        ro_binds.extend(["--ro-bind", base, base])
                for p in read_only_paths or []:
                    _assert_bwrap_safe(p)
                    resolved = p.resolve()
                    _assert_bwrap_safe(resolved)
                    ro_binds.extend(["--ro-bind", str(resolved), str(resolved)])
                _assert_bwrap_safe(worktree_dir)
                resolved_wt = worktree_dir.resolve()
                _assert_bwrap_safe(resolved_wt)
                if profile == ExecutionProfile.SONAR_SCANNER:
                    ext_git_meta = self._resolve_scanner_git_meta(resolved_wt)
                    if ext_git_meta is not None:
                        _assert_bwrap_safe(ext_git_meta, allow_git_meta_root=True)
                        for rel in (*_SONAR_GIT_LITERAL_RELS, *_SONAR_GIT_SUBPATH_RELS):
                            candidate = ext_git_meta / rel
                            if candidate.exists():
                                _assert_bwrap_safe(candidate, allow_git_meta_root=True)
                                resolved_cand = candidate.resolve()
                                if (
                                    resolved_cand != ext_git_meta
                                    and not resolved_cand.is_relative_to(ext_git_meta)
                                ) or resolved_cand.is_relative_to(ext_git_meta / "hooks") or resolved_cand.is_relative_to(ext_git_meta / "logs"):
                                    raise SandboxIsolationError(
                                        f"Refusing bwrap bind escaping single-issue git_meta ({candidate} -> {resolved_cand})."
                                    )
                                ro_binds.extend(["--ro-bind", str(resolved_cand), str(resolved_cand)])
                _assert_bwrap_safe(self.sandbox_home)
                _assert_bwrap_safe(effective_tmp)
                rw_binds = [
                    "--bind",
                    str(resolved_wt),
                    str(resolved_wt),
                    "--bind",
                    str(effective_tmp),
                    str(effective_tmp),
                ]
                for extra in extra_rw_paths or []:
                    _assert_bwrap_safe(extra)
                    resolved_extra = extra.resolve()
                    _assert_bwrap_safe(resolved_extra)
                    rw_binds.extend(["--bind", str(resolved_extra), str(resolved_extra)])
                cmd = [
                    bwrap,
                    "--unshare-all",
                    # Explicit even though implied by --unshare-all: descendant lifetime is bounded
                    # by the PID namespace (killed with its init); NOT verified on a Linux host.
                    "--unshare-pid",
                    "--die-with-parent",
                    "--new-session",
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

    _fork_denial_lock = threading.Lock()
    _fork_denial_verified: bool | None = None

    def _assert_fork_denial_enforced(self, sb_bin: str) -> None:
        """Fail closed unless this kernel really refuses process creation under `(deny process-fork)`.

        The single-process guarantee is the containment boundary on macOS (12.2.12), so it is
        proven once per Noxx process with a canary instead of being assumed.
        """
        cls = type(self)
        with cls._fork_denial_lock:
            if cls._fork_denial_verified is None:
                canary = (
                    "import os, subprocess\n"
                    "try:\n"
                    "    pid = os.fork()\n"
                    "except OSError:\n"
                    "    pass\n"
                    "else:\n"
                    "    if pid == 0:\n"
                    "        os._exit(0)\n"
                    "    os.waitpid(pid, 0)\n"
                    "    raise SystemExit(3)\n"
                    "try:\n"
                    "    subprocess.run(['/usr/bin/true'], check=False)\n"
                    "except OSError:\n"
                    "    raise SystemExit(0)\n"
                    "raise SystemExit(4)\n"
                )
                profile = "(version 1)\n(allow default)\n(deny process-fork)\n"
                try:
                    proc = subprocess.run(
                        [sb_bin, "-p", profile, sys.executable, "-I", "-S", "-c", canary],
                        capture_output=True,
                        timeout=30,
                        env={"PATH": "/usr/bin:/bin"},
                        check=False,
                    )
                    cls._fork_denial_verified = proc.returncode == 0
                except (OSError, subprocess.SubprocessError):
                    cls._fork_denial_verified = False
            if not cls._fork_denial_verified:
                raise SandboxIsolationError(
                    "macOS Seatbelt did not enforce `(deny process-fork)` on this host; the single-process "
                    "containment guarantee is unavailable, refusing to run untrusted code."
                )

    def _guarantee_for(self, profile: ExecutionProfile, os_sandboxed: bool) -> ContainmentGuarantee:
        if not os_sandboxed:
            return ContainmentGuarantee.NONE
        if sys.platform.startswith("linux"):
            return ContainmentGuarantee.LINUX_PID_NAMESPACE
        if self.profile_may_fork(profile):
            return ContainmentGuarantee.BEST_EFFORT
        return ContainmentGuarantee.SEATBELT_NO_FORK

    def _run_contained(
        self,
        command: list[str],
        wrapped_cmd: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        timeout_seconds: int,
        os_sandboxed: bool,
        profile: ExecutionProfile,
        run_tmp: Path,
        guarantee: ContainmentGuarantee,
        anchor_path: Path | None,
        stdin_bytes: bytes | None = None,
    ) -> SandboxResult:
        """Run one command and guarantee (or, outside SEATBELT_NO_FORK, attempt) that nothing it started survives.

        * SEATBELT_NO_FORK: the kernel refuses process creation, so the command is exactly one
          process - the unreaped child Noxx holds. It is killed by its `Popen` handle (its PID
          cannot be recycled before Noxx reaps it) on timeout or any error. No process-table
          scanning, no names, no environment markers, nothing that can hit another process.
        * LINUX_PID_NAMESPACE: bwrap's PID namespace dies with its init (unverified here).
        * BEST_EFFORT / NONE: the legacy pgid + kernel-identity sweep. NOT a security boundary
          (12.2.11 R2: short-lived fork relays evade any process-table snapshot).

        Output goes to anonymous files (not pipes) so nothing can stall Noxx by holding stdout.
        """
        token = uuid.uuid4().hex
        sweep = guarantee in (ContainmentGuarantee.BEST_EFFORT, ContainmentGuarantee.NONE)
        container: ProcessContainer | None = None
        if sweep:
            env = {**env, CONTAINMENT_ENV_VAR: token}
            container = ProcessContainer(
                token=token,
                private_dir=run_tmp,
                os_sandboxed=os_sandboxed,
                anchor_path=anchor_path,
            )
            container.mark_launch()
        timed_out = False
        terminated: list[int] = []
        method = guarantee.value
        with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f, tempfile.TemporaryFile() as in_f:
            if stdin_bytes is not None:
                in_f.write(stdin_bytes)
                in_f.flush()
                in_f.seek(0)
            proc = subprocess.Popen(
                wrapped_cmd,
                cwd=str(cwd),
                env=env,
                stdin=in_f if stdin_bytes is not None else subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                start_new_session=True,
                close_fds=True,
            )
            returncode = 124
            # U6: bounded capture. A watchdog stops the command once its combined output passes
            # the hard limit; the command is then reported as failed (125).
            overflow, stop_watch = threading.Event(), threading.Event()

            def _watch_output() -> None:
                while not stop_watch.wait(0.25):
                    try:
                        size = os.fstat(out_f.fileno()).st_size + os.fstat(err_f.fileno()).st_size
                    except OSError:
                        return
                    if size > SANDBOX_OUTPUT_HARD_LIMIT:
                        overflow.set()
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                        return

            watcher = threading.Thread(target=_watch_output, name="noxx-output-watch", daemon=True)
            watcher.start()
            try:
                try:
                    returncode = proc.wait(timeout=timeout_seconds)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    returncode = 124
                if overflow.is_set():
                    timed_out, returncode = False, 125
            finally:
                stop_watch.set()
                watcher.join(timeout=5)
                # Runs on EVERY exit path (normal, timeout, KeyboardInterrupt, errors).
                if proc.returncode is None:
                    # Still our unreaped child: this PID cannot belong to anyone else.
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                if container is not None:
                    container.leader_pgid = proc.pid
                    try:
                        report = container.terminate_all()
                    except ContainmentError as exc:
                        raise SandboxIsolationError(str(exc)) from exc
                    finally:
                        try:
                            proc.wait(timeout=10)
                        except Exception:  # noqa: BLE001
                            pass
                    terminated = list(report.terminated_pids)
                    method = f"{guarantee.value}:{report.method}"
                else:
                    try:
                        proc.wait(timeout=30)
                    except subprocess.TimeoutExpired as exc:
                        raise SandboxIsolationError(
                            f"Sandboxed process {proc.pid} did not exit after SIGKILL; failing closed."
                        ) from exc
            stdout, out_cut = read_capped(out_f)
            stderr, err_cut = read_capped(err_f)
            if overflow.is_set():
                stderr = (f"{stderr}\n[noxx: command stopped: output exceeded "
                          f"{SANDBOX_OUTPUT_HARD_LIMIT} bytes]").strip()
            elif out_cut or err_cut:
                stderr = f"{stderr}\n[noxx: output truncated to {SANDBOX_CAPTURE_BYTES} bytes per stream]".strip()
        if terminated:
            self.leak_log.append((list(command), terminated))
        common = {
            "command": list(command),
            "os_sandboxed": os_sandboxed,
            "profile": profile.value,
            "contained_pids": terminated,
            "containment_method": method,
            "containment_guarantee": guarantee.value,
        }
        if timed_out:
            return SandboxResult(
                returncode=124,
                stdout=stdout,
                stderr=f"{stderr}\nCommand timed out after {timeout_seconds}s".strip(),
                timed_out=True,
                **common,  # type: ignore[arg-type]
            )
        if os_sandboxed and returncode != 0 and (
            "sandbox_apply:" in stderr or ("sandbox-exec:" in stderr and "execvp()" not in stderr)
        ):
            raise SandboxIsolationError(
                "OS sandbox failed to apply "
                f"({stderr.strip()}). Refusing unsandboxed host execution; "
                "run on an un-nested macOS host or inside a Docker/VM container."
            )
        if os_sandboxed and returncode != 0 and "execvp()" in stderr:
            returncode = 127
        return SandboxResult(
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=False,
            **common,  # type: ignore[arg-type]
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
        allow_network_override: "bool | NetworkPolicy | None" = None,
        profile: ExecutionProfile = ExecutionProfile.TARGET_CODE,
        stdin_bytes: bytes | None = None,
    ) -> SandboxResult:
        """Execute a command under the centralized OS isolation and environment policy.

        `stdin_bytes` (e.g. the oracle-harness nonce) is delivered through an anonymous file that
        the command can read once; nothing else in the sandbox can open it.
        """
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
        anchor_path: Path | None = None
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
            if self.require_os_sandbox and self.profile_may_fork(profile) and sys.platform == "darwin":
                # Noxx-owned, outside every writable path: the target cannot delete or rename it.
                fd, raw_anchor = tempfile.mkstemp(prefix="anchor-", dir=str(self.anchors_root))
                os.close(fd)
                anchor_path = Path(raw_anchor).resolve()
            wrapped_cmd, os_sandboxed = self._wrap_os_sandbox(
                command,
                worktree_dir=cwd,
                read_only_paths=read_only_paths,
                extra_rw_paths=extra_rw_paths,
                run_tmp_dir=run_tmp,
                allow_network_override=allow_network_override,
                profile=profile,
                tirion_home_dir=tirion_home_dir,
                anchor_path=anchor_path,
            )
            guarantee = self._guarantee_for(profile, os_sandboxed)
            if guarantee == ContainmentGuarantee.SEATBELT_NO_FORK:
                self._assert_fork_denial_enforced(wrapped_cmd[0])
            return self._run_contained(
                command,
                wrapped_cmd,
                cwd=cwd,
                env=env,
                timeout_seconds=timeout_seconds,
                os_sandboxed=os_sandboxed,
                profile=profile,
                run_tmp=run_tmp,
                guarantee=guarantee,
                anchor_path=anchor_path,
                stdin_bytes=stdin_bytes,
            )
        finally:
            shutil.rmtree(run_tmp, ignore_errors=True)
            if anchor_path is not None:
                try:
                    anchor_path.unlink()
                except OSError:
                    pass
