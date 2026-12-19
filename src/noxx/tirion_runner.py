"""Headless Tirion CLI invocation routed through the centralized OS SandboxRunner."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from noxx.config import TirionConfig
from noxx.sandbox import (
    SENSITIVE_ENV_VARS,
    ExecutionProfile,
    SandboxIsolationError,
    SandboxRunner,
)

TIRION_FORBIDDEN_ENV = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "SONAR_TOKEN",
        "OMEGA_TOKEN",
        "OMEGA_SERVE_TOKEN",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "SSH_AUTH_SOCK",
    }
)

TIRION_ALLOWED_LLM_KEYS = frozenset(
    {
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    }
)

_EXIT_CODE_OUTCOMES = {
    0: "cli_completed",
    1: "failed",
    2: "usage_error",
    3: "not_found",
    75: "connection_lost",
    130: "cancelled",
    143: "timeout",
}

_SECRET_TEXT_PATTERNS = (
    re.compile(r"(?i)(bearer\s+|basic\s+)([A-Za-z0-9._~+/=-]{8,})"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,})\b"),
    re.compile(r"\b(?:sq[upab]_[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{12,}|AKIA[0-9A-Z]{12,})\b"),
    re.compile(
        r'(?i)((?:access_token|refresh_token|id_token|api_key|token|secret|password)'
        r'["\']?\s*[:=]\s*["\']?)([^\s"\',;}{]{6,})'
    ),
)


def redact_sensitive_text(text: str) -> str:
    """Scrub token-like substrings and configured secret env values from diagnostic text."""
    if not text:
        return ""
    scrubbed = text
    for env_key in SENSITIVE_ENV_VARS | TIRION_ALLOWED_LLM_KEYS:
        secret_val = os.environ.get(env_key, "")
        if len(secret_val) >= 6:
            scrubbed = scrubbed.replace(secret_val, "[REDACTED]")
    for pattern in _SECRET_TEXT_PATTERNS:
        if pattern.groups >= 2:
            scrubbed = pattern.sub(r"\1[REDACTED]", scrubbed)
        else:
            scrubbed = pattern.sub("[REDACTED]", scrubbed)
    return scrubbed


def build_redacted_excerpt(text: str, *, max_chars: int = 360) -> str:
    """Return a compact, credential-redacted single-line excerpt for logs and feedback."""
    scrubbed = redact_sensitive_text(text)
    collapsed = " ".join(scrubbed.split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3].rstrip() + "..."


@dataclass(frozen=True)
class TirionRunResult:
    """Structured outcome from a headless Tirion repair invocation."""

    exit_code: int
    outcome: str
    final_text: str
    session_id: str = ""
    raw_stdout: str = ""
    raw_stderr: str = ""


class RepairAgent(Protocol):
    """Protocol for invoking Tirion on a repair prompt inside the target worktree."""

    def run_repair(
        self,
        *,
        worktree_dir: Path,
        prompt: str,
        attempt: int,
    ) -> TirionRunResult: ...


class TirionCliRunner:
    """Invokes `tirion` headlessly inside `SandboxRunner` without host HOME or host credentials."""

    def __init__(
        self,
        config: TirionConfig,
        sandbox: SandboxRunner | None = None,
        *,
        tirion_home: Path | None = None,
    ) -> None:
        self.config = config
        if sandbox is not None:
            self.sandbox = sandbox
            self.tirion_home = (tirion_home or self.sandbox.tirion_home).resolve()
        else:
            default_root = Path(tempfile.mkdtemp(prefix="noxx-tirion-sb-")).resolve()
            resolved_tirion = (tirion_home or (default_root / "tirion_home")).resolve()
            self.sandbox = SandboxRunner(
                default_root / "sandbox_home",
                require_os_sandbox=True,
                tirion_home=resolved_tirion,
            )
            self.tirion_home = self.sandbox.tirion_home
        if self.tirion_home.is_relative_to(self.sandbox.sandbox_home):
            raise SandboxIsolationError(
                "Dedicated tirion_home must stay outside sandbox_home."
            )

    def _ensure_isolated_tirion_home(self, tirion_home: Path | None = None) -> Path:
        isolated_home = (tirion_home or self.tirion_home).resolve()
        if isolated_home.is_relative_to(self.sandbox.sandbox_home):
            raise SandboxIsolationError(
                "Dedicated tirion_home must stay outside sandbox_home."
            )
        isolated_home.mkdir(parents=True, exist_ok=True)
        os.chmod(isolated_home, 0o700)
        dot_tirion = isolated_home / ".tirion"
        dot_tirion.mkdir(parents=True, exist_ok=True)
        os.chmod(dot_tirion, 0o700)
        return isolated_home

    def _build_tirion_extra_env(self, isolated_home: Path) -> dict[str, str]:
        extra: dict[str, str] = {}
        for key, value in os.environ.items():
            if key in TIRION_FORBIDDEN_ENV or key in ("HOME", "TIRION_HOME", "TIRION_CREDENTIALS_JSON"):
                continue
            if key in TIRION_ALLOWED_LLM_KEYS or key.startswith("TIRION_"):
                extra[key] = value
        extra["TIRION_HOME"] = str(isolated_home / ".tirion")
        return extra

    def build_command(self, prompt: str) -> list[str]:
        """Build headless Tirion CLI arguments matching installed CLI `--help`."""
        cmd = [
            self.config.binary,
            "--in-process",
            "--prompt",
            prompt,
            "--format",
            "result-json",
            "--timeout",
            str(self.config.timeout_seconds),
        ]
        if self.config.permission_mode:
            cmd.extend(["--prompt-permission-mode", self.config.permission_mode])
        if self.config.provider_profile:
            cmd.extend(["--build-provider-profile", self.config.provider_profile])
        if self.config.model:
            cmd.extend(["--build-base-model", self.config.model])
        if self.config.reasoning_effort:
            cmd.extend(["--reasoning-effort", self.config.reasoning_effort])
        return cmd

    def build_env(self, *, tirion_home: Path | None = None) -> dict[str, str]:
        """Build restricted env for Tirion without host HOME or GitHub/Sonar/AWS/SSH secrets."""
        isolated_home = self._ensure_isolated_tirion_home(tirion_home)
        extra = self._build_tirion_extra_env(isolated_home)
        return self.sandbox.build_clean_env(
            home_override=isolated_home,
            extra_env=extra,
        )

    def run_repair(
        self,
        *,
        worktree_dir: Path,
        prompt: str,
        attempt: int,
    ) -> TirionRunResult:
        """Run Tirion inside OS isolation without host HOME or GitHub/Sonar credentials."""
        cmd = self.build_command(prompt)
        isolated_home = self._ensure_isolated_tirion_home()
        extra_env = self._build_tirion_extra_env(isolated_home)

        ro_paths: list[Path] = []
        resolved_bin = shutil.which(self.config.binary)
        if resolved_bin:
            ro_paths.append(Path(resolved_bin).resolve().parent)
        elif Path(self.config.binary).is_absolute():
            ro_paths.append(Path(self.config.binary).resolve().parent)

        try:
            res = self.sandbox.run(
                cmd,
                cwd=worktree_dir,
                timeout_seconds=self.config.timeout_seconds + 30,
                read_only_paths=ro_paths,
                extra_rw_paths=[isolated_home],
                home_override=isolated_home,
                extra_env=extra_env,
                allow_network_override=True,
                profile=ExecutionProfile.TIRION,
            )
        except FileNotFoundError as exc:
            return TirionRunResult(
                exit_code=127,
                outcome="binary_not_found",
                final_text=f"Tirion binary not found ({self.config.binary}): {exc}",
            )

        if res.timed_out:
            return TirionRunResult(
                exit_code=143,
                outcome="timeout",
                final_text=f"Tirion timed out on attempt {attempt}: {res.stderr}",
                raw_stdout=res.stdout,
                raw_stderr=res.stderr,
            )

        if res.returncode == 127:
            return TirionRunResult(
                exit_code=127,
                outcome="binary_not_found",
                final_text=f"Tirion binary not found ({self.config.binary}): {res.stderr}",
                raw_stdout=res.stdout,
                raw_stderr=res.stderr,
            )

        parsed = _parse_result_json(res.stdout)
        fallback_outcome = _EXIT_CODE_OUTCOMES.get(res.returncode, "error")
        outcome = str(
            parsed.get("exit_classification")
            or parsed.get("outcome")
            or fallback_outcome
        )
        final_text = str(
            parsed.get("final_text")
            or parsed.get("error")
            or res.stdout.strip()
            or res.stderr.strip()
        )
        return TirionRunResult(
            exit_code=res.returncode,
            outcome=outcome,
            final_text=final_text,
            session_id=str(parsed.get("session_id", "")),
            raw_stdout=res.stdout,
            raw_stderr=res.stderr,
        )


def _parse_result_json(stdout: str) -> dict[str, object]:
    text = stdout.strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                data = json.loads(line)
                if isinstance(data, dict):
                    return data
            except json.JSONDecodeError:
                continue
        return {}
