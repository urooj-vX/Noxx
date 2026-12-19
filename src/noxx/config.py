"""Configuration loading for Noxx."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class GitHubConfig:
    fork_repo: str = ""
    issue_repo: str = ""
    base_branch: str = "main"
    issue_label: str = "bug"
    max_issues: int = 5
    ssh_key_path: Path | None = None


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


@dataclass
class SandboxConfig:
    require_os_sandbox: bool = True
    allow_network: bool = False
    sandbox_exec_binary: str = "/usr/bin/sandbox-exec"


@dataclass
class VerificationConfig:
    existing_test_command: list[str] = field(default_factory=lambda: ["pytest", "-q"])
    reproducer_command: list[str] = field(default_factory=lambda: ["pytest", "-q"])
    timeout_seconds: int = 180


@dataclass
class SonarQubeConfig:
    enabled: bool = False
    host_url: str = "https://sonarcloud.io"
    region: str = ""
    project_key: str = ""
    organization: str = ""
    scanner_binary: str = "sonar-scanner"
    token_env: str = "SONAR_TOKEN"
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

    raw_ssh_key = str(gh_raw.get("ssh_key_path", "") or "").strip()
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
    verify_cfg = VerificationConfig(
        existing_test_command=list(verify_raw.get("existing_test_command", ["pytest", "-q"])),
        reproducer_command=list(verify_raw.get("reproducer_command", ["pytest", "-q"])),
        timeout_seconds=int(verify_raw.get("timeout_seconds", 180)),
    )
    sonar_cfg = SonarQubeConfig(
        enabled=bool(sonar_raw.get("enabled", False)),
        host_url=sonar_raw.get("host_url", "https://sonarcloud.io"),
        region=sonar_raw.get("region", ""),
        project_key=sonar_raw.get("project_key", ""),
        organization=sonar_raw.get("organization", ""),
        scanner_binary=sonar_raw.get("scanner_binary", "sonar-scanner"),
        token_env=sonar_raw.get("token_env", "SONAR_TOKEN"),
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

    return NoxxConfig(
        github=GitHubConfig(
            fork_repo=gh_raw.get("fork_repo", ""),
            issue_repo=gh_raw.get("issue_repo", gh_raw.get("fork_repo", "")),
            base_branch=gh_raw.get("base_branch", "main"),
            issue_label=gh_raw.get("issue_label", "bug"),
            max_issues=int(gh_raw.get("max_issues", 5)),
            ssh_key_path=ssh_key_path,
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
        ),
        verification=verify_cfg,
        sonarqube=sonar_cfg,
        config_path=resolved,
    )
