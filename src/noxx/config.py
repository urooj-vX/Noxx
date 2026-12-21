"""Configuration loading for Noxx."""

from __future__ import annotations

import ast
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

_TRIVIAL_NOOP_BINARIES = frozenset({"true", "false", "echo", ":"})
_SHELL_WRAPPER_BINARIES = frozenset({"sh", "bash", "zsh", "dash", "fish", "ksh", "csh", "cmd", "pwsh"})
_TRIVIAL_PYTHON_SNIPPETS = frozenset({"pass", "...", "none", "true", "0", "exit(0)", "sys.exit(0)"})


def _is_trivial_python_inline(code: str) -> bool:
    """Reject obvious inline python -c no-ops (print/exit/SystemExit/pass); runtime gates remain authoritative."""
    stripped = code.strip()
    if not stripped or stripped.startswith("#"):
        return True
    normalized = stripped.replace("import sys;", "").replace("import sys\n", "").strip().lower()
    if normalized in _TRIVIAL_PYTHON_SNIPPETS:
        return True
    try:
        tree = ast.parse(stripped)
    except SyntaxError:
        return True
    if not tree.body:
        return True
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Pass)):
            continue
        if isinstance(stmt, ast.Raise):
            exc = stmt.exc
            if isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name) and exc.func.id == "SystemExit":
                continue
            if isinstance(exc, ast.Name) and exc.id == "SystemExit":
                continue
            return False
        if isinstance(stmt, ast.Expr):
            val = stmt.value
            if isinstance(val, ast.Constant):
                continue
            if isinstance(val, ast.Call):
                func = val.func
                if isinstance(func, ast.Name) and func.id in ("print", "exit", "quit"):
                    continue
                if (
                    isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "sys"
                    and func.attr == "exit"
                ):
                    continue
            return False
        return False
    return True


def _validate_issue_test_command(issue_num: int, raw_cmd: object) -> list[str]:
    """Validate an explicit issue-scoped test command against blank/shell/no-op configurations."""
    if not isinstance(raw_cmd, list) or not raw_cmd or not all(
        isinstance(part, str) and bool(part.strip()) and "\x00" not in part for part in raw_cmd
    ):
        raise ValueError(
            f"Issue test command for #{issue_num} must be a non-empty list of non-empty strings."
        )
    cmd = [str(part) for part in raw_cmd]
    exe_name = Path(cmd[0]).name.lower()
    if exe_name in _TRIVIAL_NOOP_BINARIES:
        raise ValueError(
            f"Issue test command for #{issue_num} cannot use trivial/no-op binary {exe_name!r}."
        )
    if exe_name in _SHELL_WRAPPER_BINARIES:
        raise ValueError(
            f"Issue test command for #{issue_num} cannot invoke shell wrapper {exe_name!r}; specify the test runner directly."
        )
    joined_low = " ".join(cmd).lower()
    if "repro_issue_" in joined_low or "reproducers" in joined_low:
        raise ValueError(
            f"Issue test command for #{issue_num} cannot point to an external reproducer artifact."
        )
    if exe_name.startswith("python"):
        if "-c" in cmd:
            idx = cmd.index("-c")
            code = cmd[idx + 1].strip() if idx + 1 < len(cmd) else ""
            if _is_trivial_python_inline(code):
                raise ValueError(
                    f"Issue test command for #{issue_num} uses a trivial inline python -c no-op."
                )
        elif "-m" in cmd:
            idx = cmd.index("-m")
            mod = cmd[idx + 1].strip() if idx + 1 < len(cmd) else ""
            if mod not in ("unittest", "pytest"):
                raise ValueError(
                    f"Issue test command for #{issue_num} must run unittest/pytest when using -m (got {mod!r})."
                )
        else:
            has_py_target = any(part.endswith(".py") for part in cmd[1:])
            if not has_py_target:
                raise ValueError(
                    f"Issue test command for #{issue_num} python invocation must specify unittest, pytest, or a .py test target."
                )
    return cmd


@dataclass
class GitHubConfig:
    fork_repo: str = ""
    issue_repo: str = ""
    base_branch: str = "main"
    issue_label: str = "bug"
    max_issues: int = 5
    expected_queue_size: int | None = None
    ssh_key_path: Path | None = None
    ssh_key_configured_path: Path | None = None
    # Hard bound on every `gh` subprocess (Phase 12.2.10, N4).
    gh_timeout_seconds: int = 120


@dataclass
class PathsConfig:
    target_repo_dir: Path = Path("../target-repo-fork")
    runtime_dir: Path = Path(".noxx_runtime")


@dataclass
class OmegaConfig:
    enabled: bool = False
    url: str = "http://127.0.0.1:4100"
    entry_id: str = "noxx-issue-pipeline"
    token_env: str = "OMEGA_TOKEN"
    request_timeout_seconds: int = 60
    stage_timeout_seconds: int = 1800
    repair_stage_timeout_seconds: int = 3600


@dataclass
class TirionConfig:
    binary: str = "tirion"
    provider_profile: str = ""
    model: str = ""
    reasoning_effort: str = ""
    timeout_seconds: int = 600
    max_repair_attempts: int = 3
    permission_mode: str = "fail-on-ask"
    # Phase 1 U8/U9: loopback broker or mock ports Tirion may reach (nothing else).
    broker_ports: list[int] = field(default_factory=list)
    # Phase 1 U10 (M6): host execution is refused. "test-double" exists only for in-process tests of
    # stand-in binaries and is deliberately NOT loadable from noxx.toml.
    host_execution: str = "refuse"


@dataclass
class SandboxConfig:
    require_os_sandbox: bool = True
    allow_network: bool = False
    sandbox_exec_binary: str = "/usr/bin/sandbox-exec"
    # Execution profiles ("target_code", "tirion", "sonar_scanner") that may create processes
    # under BEST-EFFORT descendant containment, which is NOT a security boundary (12.2.11 R2).
    # Empty (default): the kernel denies process creation for every sandboxed command. Listing a
    # profile is an explicit risk acceptance; production use requires a VM backend instead.
    best_effort_forking_profiles: list[str] = field(default_factory=list)


DEFAULT_PROTECTED_TEST_GLOBS: tuple[str, ...] = (
    "tests/**",
    "test/**",
    "testing/**",
    "**/tests/**",
    "**/test/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/conftest.py",
    "pytest.ini",
    "tox.ini",
    "setup.cfg",
    "pyproject.toml",
    "noxfile.py",
    ".coveragerc",
    "**/sitecustomize.py",
    "**/usercustomize.py",
    "**/*.pth",
    # 12.2.12 (R9): runner configuration that pytest/unittest and other ecosystems also read.
    "**/pytest.ini",
    "**/.pytest.ini",
    "**/pytest.toml",
    "**/.pytest.toml",
    "**/tox.ini",
    "**/setup.cfg",
    "**/pyproject.toml",
    "**/.coveragerc",
    "**/__tests__/**",
    "**/*.test.*",
    "**/*.spec.*",
    "**/*_test.go",
    "package.json",
    "**/jest.config.*",
    "**/vitest.config.*",
    "**/vitest.workspace.*",
    "**/karma.conf.*",
    "**/.mocharc*",
    "**/playwright.config.*",
    "**/cypress.config.*",
    "**/babel.config.*",
    "**/.babelrc*",
    "Makefile",
    "justfile",
    "Taskfile.yml",
    # Phase 1 U1 (Phase 0D F2): Git-interpreted control files, flagged for review at any depth.
    "**/.gitattributes",
    "**/.gitmodules",
    "**/.gitignore",
    "**/.lfsconfig",
    "**/.mailmap",
    "**/.git-blame-ignore-revs",
)

DEFAULT_ALLOWED_TEST_OUTPUT_GLOBS: tuple[str, ...] = (
    ".coverage",
    ".coverage.*",
    "coverage.xml",
    "htmlcov/**",
    "junit*.xml",
    "**/junit*.xml",
    "test-results/**",
    ".hypothesis/**",
    ".pytest_cache/**",
    "**/__pycache__/**",
)


@dataclass
class VerificationConfig:
    existing_test_command: list[str] = field(default_factory=lambda: ["pytest", "-q"])
    reproducer_command: list[str] = field(default_factory=lambda: ["pytest", "-q"])
    timeout_seconds: int = 180
    issue_test_commands: dict[int, list[str]] = field(default_factory=dict)
    # Existing files matching these globs may not be modified/deleted by a patch; newly added
    # matches are excluded from gating runs (Phase 12.2.10, N2). See noxx.toml.example.
    protected_test_globs: list[str] = field(default_factory=lambda: list(DEFAULT_PROTECTED_TEST_GLOBS))
    # New files that tests may create inside the disposable gating export (Phase 12.2.10, N5).
    allowed_test_output_globs: list[str] = field(
        default_factory=lambda: list(DEFAULT_ALLOWED_TEST_OUTPUT_GLOBS)
    )

    def resolve_test_commands(
        self, issue_number: int | None
    ) -> tuple[list[str], list[str] | None, str]:
        """Return `(relevant_cmd, diagnostic_full_suite_cmd, scope_label)` for an issue."""
        full_cmd = list(self.existing_test_command)
        if issue_number is not None and issue_number in self.issue_test_commands:
            scoped = list(self.issue_test_commands[issue_number])
            if scoped != full_cmd:
                return scoped, full_cmd, f"issue_scoped (#{issue_number})"
        return full_cmd, None, "full_suite"


@dataclass
class SonarQubeConfig:
    enabled: bool = False
    host_url: str = "https://sonarcloud.io"
    region: str = ""
    project_key: str = ""
    organization: str = ""
    scanner_binary: str = "sonar-scanner"
    token_env: str = "SONAR_TOKEN"
    # Owner-only (0600) file holding the token, read at use time; preferred over `token_env` so
    # the secret never sits in Noxx's exec-time environment (12.2.12, R3).
    token_file: Path | None = None
    wait_seconds: int = 120
    use_branch_analysis: bool = False


@dataclass
class NoxxConfig:
    github: GitHubConfig = field(default_factory=GitHubConfig)
    paths: PathsConfig = field(default_factory=PathsConfig)
    omega: OmegaConfig = field(default_factory=OmegaConfig)
    tirion: TirionConfig = field(default_factory=TirionConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    verification: VerificationConfig = field(default_factory=VerificationConfig)
    sonarqube: SonarQubeConfig = field(default_factory=SonarQubeConfig)
    config_path: Path | None = None

    @property
    def state_db_path(self) -> Path:
        return self.paths.runtime_dir / "state.db"

    @property
    def reproducers_dir(self) -> Path:
        return self.paths.runtime_dir / "reproducers"

    @property
    def worktrees_dir(self) -> Path:
        return self.paths.runtime_dir / "worktrees"

    @property
    def logs_dir(self) -> Path:
        return self.paths.runtime_dir / "logs"

    @property
    def sandbox_home_dir(self) -> Path:
        return self.paths.runtime_dir / "sandbox_home"

    @property
    def tirion_home_dir(self) -> Path:
        return self.paths.runtime_dir / "tirion_home"

    @property
    def report_path(self) -> Path:
        return self.paths.runtime_dir / "morning_report.md"


def _bounded_int(value: object, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ValueError(f"[{name}] must be an integer between {lo} and {hi}.")
    return value


def _str_list(value: object, name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError(f"[{name}] must be a list of non-empty glob strings.")
    if any(v.startswith("/") or ".." in v.split("/") for v in value):
        raise ValueError(f"[{name}] globs must be repository-relative.")
    return [v.strip() for v in value]


def load_config(path: Path) -> NoxxConfig:
    """Load NoxxConfig from a TOML file, resolving relative paths against the config file."""
    resolved = path.resolve()
    raw = tomllib.loads(resolved.read_text(encoding="utf-8"))
    base_dir = resolved.parent

    gh_raw = raw.get("github", {})
    paths_raw = raw.get("paths", {})
    omega_raw = raw.get("omega", {})
    tirion_raw = raw.get("tirion", {})
    sandbox_raw = raw.get("sandbox", {})
    verify_raw = raw.get("verification", {})
    sonar_raw = raw.get("sonarqube", {})

    def _resolve_path(value: str | Path) -> Path:
        candidate = Path(value).expanduser()
        return candidate if candidate.is_absolute() else (base_dir / candidate).resolve()

    def _resolve_path_preserve_symlink(value: str | Path) -> Path:
        candidate = Path(value).expanduser()
        abs_candidate = candidate if candidate.is_absolute() else (base_dir / candidate)
        return Path(os.path.abspath(abs_candidate))

    raw_ssh_key = str(gh_raw.get("ssh_key_path", "") or "").strip()
    ssh_key_configured_path = _resolve_path_preserve_symlink(raw_ssh_key) if raw_ssh_key else None
    ssh_key_path = _resolve_path(raw_ssh_key).resolve() if raw_ssh_key else None

    tirion_cfg = TirionConfig(
        binary=tirion_raw.get("binary", "tirion"),
        provider_profile=tirion_raw.get("provider_profile", ""),
        model=tirion_raw.get("model", ""),
        reasoning_effort=tirion_raw.get("reasoning_effort", ""),
        timeout_seconds=int(tirion_raw.get("timeout_seconds", 600)),
        max_repair_attempts=max(1, int(tirion_raw.get("max_repair_attempts", 3))),
        permission_mode=tirion_raw.get("permission_mode", "fail-on-ask"),
    )
    raw_issue_cmds = verify_raw.get("issue_test_commands", {}) or {}
    if not isinstance(raw_issue_cmds, dict):
        raise ValueError("[verification.issue_test_commands] must be a mapping of issue number to command list.")
    issue_test_commands: dict[int, list[str]] = {}
    for raw_k, raw_cmd in raw_issue_cmds.items():
        try:
            issue_num = int(str(raw_k).strip())
        except ValueError as exc:
            raise ValueError(f"Invalid issue number in [verification.issue_test_commands]: {raw_k!r}") from exc
        if issue_num <= 0:
            raise ValueError(f"Issue number in [verification.issue_test_commands] must be positive: {issue_num}")
        issue_test_commands[issue_num] = _validate_issue_test_command(issue_num, raw_cmd)

    verify_cfg = VerificationConfig(
        existing_test_command=list(verify_raw.get("existing_test_command", ["pytest", "-q"])),
        reproducer_command=list(verify_raw.get("reproducer_command", ["pytest", "-q"])),
        timeout_seconds=int(verify_raw.get("timeout_seconds", 180)),
        issue_test_commands=issue_test_commands,
        protected_test_globs=_str_list(
            verify_raw.get("protected_test_globs", list(DEFAULT_PROTECTED_TEST_GLOBS)),
            "verification.protected_test_globs",
        ),
        allowed_test_output_globs=_str_list(
            verify_raw.get("allowed_test_output_globs", list(DEFAULT_ALLOWED_TEST_OUTPUT_GLOBS)),
            "verification.allowed_test_output_globs",
        ),
    )
    sonar_cfg = SonarQubeConfig(
        enabled=bool(sonar_raw.get("enabled", False)),
        host_url=sonar_raw.get("host_url", "https://sonarcloud.io"),
        region=sonar_raw.get("region", ""),
        project_key=sonar_raw.get("project_key", ""),
        organization=sonar_raw.get("organization", ""),
        scanner_binary=sonar_raw.get("scanner_binary", "sonar-scanner"),
        token_env=sonar_raw.get("token_env", "SONAR_TOKEN"),
        token_file=Path(str(sonar_raw["token_file"])) if sonar_raw.get("token_file") else None,
        wait_seconds=int(sonar_raw.get("wait_seconds", 120)),
        use_branch_analysis=bool(sonar_raw.get("use_branch_analysis", False)),
    )

    stage_timeout_s = max(1, int(omega_raw.get("stage_timeout_seconds", 1800)))
    raw_repair_timeout = int(omega_raw.get("repair_stage_timeout_seconds", 0) or 0)
    if raw_repair_timeout > 0:
        repair_timeout_s = raw_repair_timeout
    else:
        sonar_budget_s = (sonar_cfg.wait_seconds + 120) if sonar_cfg.enabled else 0
        per_attempt_s = (
            tirion_cfg.timeout_seconds + sonar_budget_s + (2 * verify_cfg.timeout_seconds)
        )
        repair_timeout_s = max(
            stage_timeout_s,
            tirion_cfg.max_repair_attempts * per_attempt_s + 300,
        )

    max_issues = int(gh_raw.get("max_issues", 5))
    if max_issues < 1:
        raise ValueError(f"[github].max_issues must be >= 1 (got {max_issues}).")
    raw_expected = gh_raw.get("expected_queue_size")
    expected_queue_size: int | None = None
    if raw_expected is not None:
        expected_queue_size = int(raw_expected)
        if expected_queue_size < 1 or expected_queue_size > max_issues:
            raise ValueError(
                f"[github].expected_queue_size ({expected_queue_size}) must be between 1 and max_issues ({max_issues})."
            )

    return NoxxConfig(
        github=GitHubConfig(
            fork_repo=gh_raw.get("fork_repo", ""),
            issue_repo=gh_raw.get("issue_repo", gh_raw.get("fork_repo", "")),
            base_branch=gh_raw.get("base_branch", "main"),
            issue_label=gh_raw.get("issue_label", "bug"),
            max_issues=max_issues,
            expected_queue_size=expected_queue_size,
            ssh_key_path=ssh_key_path,
            ssh_key_configured_path=ssh_key_configured_path,
            gh_timeout_seconds=_bounded_int(gh_raw.get("gh_timeout_seconds", 120), "github.gh_timeout_seconds", 5, 900),
        ),
        paths=PathsConfig(
            target_repo_dir=_resolve_path(paths_raw.get("target_repo_dir", "../target-repo-fork")),
            runtime_dir=_resolve_path(paths_raw.get("runtime_dir", ".noxx_runtime")),
        ),
        omega=OmegaConfig(
            enabled=bool(omega_raw.get("enabled", False)),
            url=omega_raw.get("url", "http://127.0.0.1:4100"),
            entry_id=omega_raw.get("entry_id", "noxx-issue-pipeline"),
            token_env=omega_raw.get("token_env", "OMEGA_TOKEN"),
            request_timeout_seconds=int(omega_raw.get("request_timeout_seconds", 60)),
            stage_timeout_seconds=stage_timeout_s,
            repair_stage_timeout_seconds=repair_timeout_s,
        ),
        tirion=tirion_cfg,
        sandbox=SandboxConfig(
            require_os_sandbox=bool(sandbox_raw.get("require_os_sandbox", True)),
            allow_network=bool(sandbox_raw.get("allow_network", False)),
            sandbox_exec_binary=sandbox_raw.get("sandbox_exec_binary", "/usr/bin/sandbox-exec"),
            best_effort_forking_profiles=[
                str(p) for p in (sandbox_raw.get("best_effort_forking_profiles", []) or [])
            ],
        ),
        verification=verify_cfg,
        sonarqube=sonar_cfg,
        config_path=resolved,
    )
