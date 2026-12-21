"""Headless Tirion CLI invocation routed through the centralized OS SandboxRunner."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from noxx.bounded_parsers import BoundedParseError, parse_tirion_result
from noxx.config import TirionConfig
from noxx.sandbox import (
    NetworkPolicy,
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

# U9 (M5): pinned per-run settings and environment.
PINNED_TIRION_SETTINGS = (
    "# Written by Noxx for this run only; ambient Tirion settings are never used.\n"
    "[telemetry]\nenabled = false\n"
    "[update]\ncheck_enabled = false\nself_update_enabled = false\n"
    "[feedback]\nuploads_enabled = false\n"
    "[reports]\nupload_enabled = false\n"
    "[traces]\nupload_enabled = false\n"
    "[web_search]\nenabled = false\n"
    "[permissions.shell_sandbox]\nmode = \"required\"\n"
)
TIRION_PINNED_ENV = {
    "TIRION_TELEMETRY": "0",
    "DO_NOT_TRACK": "1",
    "NO_UPDATE_NOTIFIER": "1",
}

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
    # Phase 1 U9 (M5): only an `accepted` run may have its output imported. `classification` says why not.
    accepted: bool = False
    classification: str = ""
    config_sha256: str = ""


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
        """U9: an explicit allowlist. Host `TIRION_*` variables are never forwarded."""
        extra: dict[str, str] = {k: os.environ[k] for k in sorted(TIRION_ALLOWED_LLM_KEYS) if k in os.environ}
        extra.update(TIRION_PINNED_ENV)
        extra["TIRION_HOME"] = str(isolated_home / ".tirion")
        return extra

    def write_pinned_settings(self, isolated_home: Path) -> str:
        """U9: Noxx writes Tirion's settings itself on every run; returns the file's SHA-256."""
        path = isolated_home / ".tirion" / "user-settings.toml"
        if path.is_symlink():
            path.unlink()
        ports = ", ".join(str(p) for p in getattr(self.config, "broker_ports", []) or [])
        text = PINNED_TIRION_SETTINGS + f"# broker loopback ports: [{ports}]\n"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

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
        """Run Tirion inside OS isolation without host HOME or GitHub/Sonar credentials.

        U10 (M6): refused on the host, before any process starts, because Tirion resolves its
        file-mutation lease from the real account home. The supported backend is a VM guest account.
        """
        if getattr(self.config, "host_execution", "refuse") != "test-double":
            return TirionRunResult(
                exit_code=126,
                outcome="tirion_unavailable_on_host",
                final_text="TIRION_UNAVAILABLE_ON_HOST: Tirion is not run on the host (Phase 0D M6); "
                           "a VM guest backend is required.",
                accepted=False,
                classification="TIRION_UNAVAILABLE_ON_HOST",
            )
        cmd = self.build_command(prompt)
        isolated_home = self._ensure_isolated_tirion_home()
        extra_env = self._build_tirion_extra_env(isolated_home)
        config_sha = self.write_pinned_settings(isolated_home)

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
                allow_network_override=NetworkPolicy(tuple(getattr(self.config, "broker_ports", []) or [])),
                profile=ExecutionProfile.TIRION,
            )
        except FileNotFoundError as exc:
            return TirionRunResult(
                exit_code=127,
                outcome="binary_not_found", classification="BINARY_NOT_FOUND",
                final_text=f"Tirion binary not found ({self.config.binary}): {exc}",
            )

        if res.timed_out:
            return TirionRunResult(
                exit_code=143,
                outcome="timeout", classification="TIMEOUT",
                final_text=f"Tirion timed out on attempt {attempt}: {res.stderr}",
                raw_stdout=res.stdout,
                raw_stderr=res.stderr,
            )

        if res.returncode == 127:
            return TirionRunResult(
                exit_code=127,
                outcome="binary_not_found", classification="BINARY_NOT_FOUND",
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
        # U6: the reported outcome is a short identifier, and success can never be claimed by a
        # process that exited non-zero.
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", outcome) or (
            res.returncode != 0 and outcome in _SUCCESS_OUTCOMES
        ):
            outcome = fallback_outcome
        final_text = str(
            parsed.get("final_text")
            or parsed.get("error")
            or res.stdout.strip()
            or res.stderr.strip()
        )
        classification = classify_tirion_run(res.returncode, parsed, res.stderr)
        return TirionRunResult(
            exit_code=res.returncode,
            outcome=outcome,
            final_text=final_text,
            session_id=str(parsed.get("session_id", "")),
            raw_stdout=res.stdout,
            raw_stderr=res.stderr,
            accepted=classification == "SUCCESS",
            classification=classification,
            config_sha256=config_sha,
        )


def classify_tirion_run(returncode: int, parsed: dict[str, object], stderr: str) -> str:
    """U9 (M5 step 5): "SUCCESS" only for a clean, undegraded, error-free, explicitly successful run."""
    if not parsed:
        return "RESULT_MISSING"
    blob = f"{stderr}\n{parsed.get('final_text', '')}".lower()
    tools = parsed.get("tools") if isinstance(parsed.get("tools"), dict) else {}
    if parsed.get("sandbox_degraded") is True or "running without os sandbox" in blob:
        return "SANDBOX_DEGRADED"

    def _count(key: str) -> int:
        v = tools.get(key, 0)  # type: ignore[union-attr]
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 1

    if _count("errors") > 0 or _count("denials") > 0:
        return "TOOL_ERROR"
    if returncode != 0 or parsed.get("exit_classification") != "success":
        return "FAILED"
    return "SUCCESS"


_SUCCESS_OUTCOMES = frozenset({"success", "succeeded", "completed", "cli_completed", "ok"})


def _parse_result_json(stdout: str) -> dict[str, object]:
    """U6: strict bounded result parsing; oversized, malformed or ambiguous output gives {}."""
    try:
        return parse_tirion_result(stdout)
    except BoundedParseError:
        return {}
