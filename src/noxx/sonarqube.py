"""SonarQube scanner (sandboxed) and Quality Gate verification client."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Protocol

from noxx.bounded_parsers import BoundedParseError, parse_report_task_file
from noxx.config import SonarQubeConfig
from noxx.git_ops import _external_git_meta_dir, _sanitize_git_meta_dir
from noxx.models import SonarResult
from noxx.sandbox import ExecutionProfile, NetworkPolicy, SENSITIVE_ENV_VARS, SandboxRunner

_SONAR_ENV_PREFIXES = ("SONAR_", "JAVA_")
MIN_US_SCANNER_VERSION = (7, 1, 0, 4889)
_SCANNER_VERSION_RE = re.compile(r"(?:SonarScanner(?:\s+CLI)?\s+|Scanner\s+)(\d+\.\d+\.\d+(?:\.\d+)?)")
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_ISOLATED_SONAR_GITCONFIG = (
    "[core]\n"
    "\tautocrlf = false\n"
    "\thooksPath = /dev/null\n"
    "\tfsmonitor = false\n"
    "[credential]\n"
    "\thelper =\n"
)


def _with_jvm_user_home(existing: str, home_dir: Path) -> str:
    """Ensure `-Duser.home=<home_dir>` is the effective JVM user.home flag."""
    tokens = [tok for tok in existing.split()
              if not tok.startswith(("-Duser.home=", "-Djava.net.preferIPv4Stack="))]
    tokens.append(f"-Duser.home={home_dir}")
    # Phase 8.1: the JVM otherwise connects through IPv6 dual-stack sockets (::ffff:127.0.0.1), which the
    # Seatbelt rule `(remote ip "localhost:<port>")` does not match, so a local server was unreachable (EPERM).
    # Forcing IPv4 keeps the loopback-only rule exactly as strict as before.
    tokens.append("-Djava.net.preferIPv4Stack=true")
    return " ".join(tokens)


def _parse_scanner_version(text: str) -> tuple[int, ...] | None:
    """Extract numeric SonarScanner version tuple from `--version` output."""
    match = _SCANNER_VERSION_RE.search(text)
    if not match:
        return None
    parts = [int(p) for p in match.group(1).split(".")]
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts[:4])


class SonarGateChecker(Protocol):
    """Protocol for running SonarQube analysis and checking the Quality Gate."""

    def check_quality_gate(self, *, worktree_dir: Path, branch_name: str) -> SonarResult: ...


class SonarQubeClient:
    """Runs `sonar-scanner` inside `SandboxRunner` and requires explicit Quality Gate `OK`."""

    def __init__(self, config: SonarQubeConfig, sandbox: SandboxRunner | None = None) -> None:
        self.config = config
        self._last_ce_metadata: dict[str, str] = {}
        if sandbox is not None:
            self.sandbox = sandbox
        else:
            default_home = Path(tempfile.mkdtemp(prefix="noxx-sonar-sb-"))
            self.sandbox = SandboxRunner(default_home, require_os_sandbox=True)

    @property
    def effective_region(self) -> str:
        explicit = self.config.region.strip().lower()
        if explicit:
            return explicit
        if "sonarqube.us" in self.config.host_url.lower():
            return "us"
        return ""

    def _scanner_ro_paths(self) -> list[Path]:
        ro_paths: list[Path] = []
        resolved_bin = shutil.which(self.config.scanner_binary)
        if resolved_bin:
            ro_paths.append(Path(resolved_bin).resolve().parent)
        elif Path(self.config.scanner_binary).is_absolute():
            ro_paths.append(Path(self.config.scanner_binary).resolve().parent)
        return ro_paths

    def _configured_token(self) -> str:
        from noxx.credentials import read_secret

        return read_secret(env_name=self.config.token_env, file_path=getattr(self.config, "token_file", None))

    def prepare_isolated_sonar_home(self, *, sonar_home: Path | None = None) -> Path:
        """Create isolated `sonar_home` with a minimal `.gitconfig` so JGit avoids host `~/.gitconfig`."""
        isolated_home = (sonar_home or (self.sandbox.sandbox_home / "sonar_home")).resolve()
        isolated_home.mkdir(parents=True, exist_ok=True)
        (isolated_home / ".config" / "git").mkdir(parents=True, exist_ok=True)
        (isolated_home / ".gitconfig").write_text(_ISOLATED_SONAR_GITCONFIG, encoding="utf-8")
        return isolated_home

    def _scanner_extra_env(self, token: str, *, sonar_home: Path) -> dict[str, str]:
        isolated_home = self.prepare_isolated_sonar_home(sonar_home=sonar_home)
        extra: dict[str, str] = {}
        for key, val in os.environ.items():
            if key in SENSITIVE_ENV_VARS or key in ("HOME", "TMPDIR", "TEMP", "TMP"):
                continue
            if key.startswith(_SONAR_ENV_PREFIXES):
                extra[key] = val
        extra["SONAR_TOKEN"] = token
        extra["SONAR_USER_HOME"] = str(isolated_home / ".sonar")
        extra["SONAR_SCANNER_OPTS"] = _with_jvm_user_home(
            extra.get("SONAR_SCANNER_OPTS", ""), isolated_home
        )
        extra["SONAR_SCANNER_JAVA_OPTS"] = _with_jvm_user_home(
            extra.get("SONAR_SCANNER_JAVA_OPTS", ""), isolated_home
        )
        extra["XDG_CONFIG_HOME"] = str(isolated_home / ".config")
        if self.effective_region:
            extra["SONAR_REGION"] = self.effective_region
        return extra

    def build_scanner_env(self, token: str, *, sonar_home: Path | None = None) -> dict[str, str]:
        """Build a scrubbed environment containing SONAR_TOKEN without host HOME or GH/LLM secrets."""
        isolated_home = self.prepare_isolated_sonar_home(sonar_home=sonar_home)
        extra = self._scanner_extra_env(token, sonar_home=isolated_home)
        return self.sandbox.build_clean_env(home_override=isolated_home, extra_env=extra)

    def validate_scanner_version(self) -> tuple[bool, str, str]:
        """Verify installed SonarScanner CLI inside Seatbelt meets minimum US version."""
        sonar_home = self.prepare_isolated_sonar_home()
        try:
            proc = self.sandbox.run(
                [self.config.scanner_binary, "--version"],
                cwd=sonar_home,
                timeout_seconds=30,
                read_only_paths=self._scanner_ro_paths(),
                extra_rw_paths=[sonar_home],
                home_override=sonar_home,
                extra_env={
                    "SONAR_USER_HOME": str(sonar_home / ".sonar"),
                    "SONAR_SCANNER_OPTS": _with_jvm_user_home(
                        os.environ.get("SONAR_SCANNER_OPTS", ""), sonar_home
                    ),
                    "XDG_CONFIG_HOME": str(sonar_home / ".config"),
                },
                allow_network_override=False,
                profile=ExecutionProfile.SONAR_SCANNER,
            )
        except FileNotFoundError as exc:
            return False, "SCANNER_NOT_FOUND", f"Sonar scanner binary not found ({self.config.scanner_binary}): {exc}"

        if proc.returncode == 127:
            return False, "SCANNER_NOT_FOUND", f"Sonar scanner binary not found ({self.config.scanner_binary}): {proc.stderr}"
        if proc.timed_out:
            return False, "TIMEOUT", "Sonar scanner --version timed out."
        if proc.returncode != 0:
            return False, "SCANNER_ERROR", f"Sonar scanner --version exited {proc.returncode}: {proc.stderr.strip()}"

        parsed = _parse_scanner_version(proc.combined_output)
        if parsed is None:
            return False, "SCANNER_UNSUPPORTED", f"Unable to determine SonarScanner CLI version from output: {proc.combined_output[:200]}"
        if parsed < MIN_US_SCANNER_VERSION:
            min_str = ".".join(str(x) for x in MIN_US_SCANNER_VERSION)
            got_str = ".".join(str(x) for x in parsed)
            return False, "SCANNER_UNSUPPORTED", f"SonarScanner CLI {got_str} is below required {min_str} for US region."
        return True, "OK", ".".join(str(x) for x in parsed)

    def verify_authentication(self) -> SonarResult:
        """Verify SONAR_TOKEN validity and project Quality Gate reachability without running a scan."""
        if not self.config.enabled:
            return SonarResult(executed=False, passed=False, status="NOT_CONFIGURED", details="SonarQube disabled in config.")
        token = self._configured_token()
        if not token or not self.config.project_key:
            return SonarResult(
                executed=False,
                passed=False,
                status="MISSING_CREDENTIALS",
                details=f"Missing {self.config.token_env} or sonarqube.project_key.",
            )
        auth_payload, auth_code = self._api_get_json("/api/authentication/validate", {}, token=token)
        if auth_code in (401, 403) or (auth_payload is not None and not auth_payload.get("valid", False)):
            return SonarResult(
                executed=False,
                passed=False,
                status="AUTH_FAILED",
                details=f"SonarQube rejected {self.config.token_env}; verify token scope and user permissions.",
            )
        if auth_payload is None:
            return SonarResult(
                executed=False,
                passed=False,
                status="API_UNAVAILABLE",
                details="Unable to reach SonarQube authentication endpoint.",
            )
        return SonarResult(
            executed=False,
            passed=True,
            status="AUTHENTICATED",
            details=f"Authenticated against {self.config.host_url} (region={self.effective_region or 'default'}).",
        )

    def check_quality_gate(self, *, worktree_dir: Path, branch_name: str, scm_revision: str = "",
                           project_version: str = "") -> SonarResult:
        """Analyze `worktree_dir` under OS isolation and require Quality Gate `status == OK`.

        `scm_revision` (Phase 8): a full 40-hex commit the directory was materialized from (no `.git`).
        The scanner records it as the analysis revision, and the result is only accepted when the
        Compute Engine task reports exactly that revision back."""
        if scm_revision and not _HEX40_RE.match(scm_revision):
            return SonarResult(executed=False, passed=False, status="REVISION_INVALID",
                               details=f"scm_revision {scm_revision!r} is not a full 40-hex commit id.")
        if not self.config.enabled:
            return SonarResult(
                executed=False,
                passed=False,
                status="NOT_CONFIGURED",
                details="SonarQube quality gate is disabled in config; cannot mark fix verified.",
            )

        token = self._configured_token()
        if not token or not self.config.project_key:
            return SonarResult(
                executed=False,
                passed=False,
                status="MISSING_CREDENTIALS",
                details=(
                    f"Missing {self.config.token_env} or sonarqube.project_key; "
                    "cannot verify SonarQube quality gate."
                ),
            )

        if self.effective_region == "us":
            ok_ver, ver_status, ver_detail = self.validate_scanner_version()
            if not ok_ver:
                return SonarResult(
                    executed=False,
                    passed=False,
                    status=ver_status,
                    details=ver_detail,
                )

        sonar_home = self.prepare_isolated_sonar_home()
        scanner_work_dir = (sonar_home / ".scannerwork").resolve()
        scanner_work_dir.mkdir(parents=True, exist_ok=True)
        metadata_file = (scanner_work_dir / "report-task.txt").resolve()
        if metadata_file.exists():
            metadata_file.unlink()
        extra_env = self._scanner_extra_env(token, sonar_home=sonar_home)

        # 12.2.12 (R10): the target-controlled `sonar-project.properties` is never read by the
        # scanner (it could set bootstrap properties such as `sonar.scanner.javaExePath` or a
        # proxy that receives SONAR_TOKEN). Only allowlisted analysis-scope keys are forwarded.
        empty_settings = (scanner_work_dir / "noxx-project-settings.properties").resolve()
        empty_settings.write_text("# Noxx: target sonar-project.properties is not trusted\n", encoding="utf-8")
        forwarded = target_analysis_properties(worktree_dir)
        scanner_cmd = [
            self.config.scanner_binary,
            f"-Dproject.settings={empty_settings}",
            *(f"-D{key}={value}" for key, value in forwarded),
            f"-Dsonar.projectKey={self.config.project_key}",
            f"-Dsonar.host.url={self.config.host_url}",
            "-Dsonar.sources=.",
            f"-Dsonar.working.directory={scanner_work_dir}",
            f"-Dsonar.scanner.metadataFilePath={metadata_file}",
            "-Dsonar.qualitygate.wait=true",
            f"-Dsonar.qualitygate.timeout={self.config.wait_seconds}",
            f"-Dsonar.scanner.javaOpts={extra_env['SONAR_SCANNER_JAVA_OPTS']}",
        ]
        if self.effective_region:
            scanner_cmd.append(f"-Dsonar.region={self.effective_region}")
        if self.config.organization:
            scanner_cmd.append(f"-Dsonar.organization={self.config.organization}")
        if self.config.use_branch_analysis and branch_name:
            scanner_cmd.append(f"-Dsonar.branch.name={branch_name}")
        if scm_revision:
            scanner_cmd += [f"-Dsonar.scm.revision={scm_revision}", "-Dsonar.scm.disabled=true"]
        if project_version:
            scanner_cmd.append(f"-Dsonar.projectVersion={project_version}")

        ext_meta = _external_git_meta_dir(worktree_dir)
        if ext_meta is not None:
            _sanitize_git_meta_dir(ext_meta)

        ro_paths = self._scanner_ro_paths()

        try:
            proc = self.sandbox.run(
                scanner_cmd,
                cwd=worktree_dir,
                timeout_seconds=self.config.wait_seconds + 120,
                read_only_paths=ro_paths,
                extra_rw_paths=[sonar_home],
                home_override=sonar_home,
                extra_env=extra_env,
                # U8: loopback-only egress to the configured server; any other host gets no network.
                allow_network_override=NetworkPolicy.for_loopback_url(self.config.host_url),
                profile=ExecutionProfile.SONAR_SCANNER,
            )
        except FileNotFoundError as exc:
            return SonarResult(
                executed=False,
                passed=False,
                status="SCANNER_NOT_FOUND",
                details=f"Sonar scanner binary not found ({self.config.scanner_binary}): {exc}",
            )

        if proc.returncode == 127:
            return SonarResult(
                executed=False,
                passed=False,
                status="SCANNER_NOT_FOUND",
                details=f"Sonar scanner binary not found ({self.config.scanner_binary}): {proc.stderr}",
            )

        if proc.timed_out:
            return SonarResult(
                executed=True,
                passed=False,
                status="TIMEOUT",
                sonar_status="TIMEOUT",
                details=f"Sonar scanner timed out: {proc.stderr}",
                project_key=self.config.project_key,
                server_url=self.config.host_url.rstrip("/"),
            )

        if not metadata_file.is_file():
            return SonarResult(
                executed=True,
                passed=False,
                status="MISSING_REPORT_TASK",
                sonar_status="MISSING_REPORT_TASK",
                details=(
                    "SonarScanner did not produce report-task.txt; refusing project-level Quality Gate "
                    f"fallback (scanner exit={proc.returncode})."
                ),
                project_key=self.config.project_key,
                server_url=self.config.host_url.rstrip("/"),
            )

        try:
            task_meta = self._read_report_task_metadata(metadata_file)
        except BoundedParseError as exc:
            return SonarResult(
                executed=True,
                passed=False,
                status="REPORT_TASK_MALFORMED",
                sonar_status="REPORT_TASK_MALFORMED",
                details=f"report-task.txt rejected by the strict parser ({exc}); refusing Quality Gate fallback.",
                project_key=self.config.project_key,
                server_url=self.config.host_url.rstrip("/"),
            )
        meta_proj = task_meta.get("projectKey", "")
        meta_server = task_meta.get("serverUrl", "").rstrip("/")
        if meta_proj and meta_proj != self.config.project_key:
            return SonarResult(
                executed=True,
                passed=False,
                status="METADATA_MISMATCH",
                sonar_status="METADATA_MISMATCH",
                details=(
                    f"report-task.txt projectKey {meta_proj!r} != configured "
                    f"{self.config.project_key!r}"
                ),
                project_key=meta_proj,
                server_url=meta_server,
            )
        if meta_server and meta_server != self.config.host_url.rstrip("/"):
            return SonarResult(
                executed=True,
                passed=False,
                status="METADATA_MISMATCH",
                sonar_status="METADATA_MISMATCH",
                details=(
                    f"report-task.txt serverUrl {meta_server!r} != configured "
                    f"{self.config.host_url.rstrip('/')!r}"
                ),
                project_key=meta_proj,
                server_url=meta_server,
            )
        ce_task_id = task_meta.get("ceTaskId", "").strip()
        if not ce_task_id:
            return SonarResult(
                executed=True,
                passed=False,
                status="MISSING_CE_TASK_ID",
                sonar_status="MISSING_CE_TASK_ID",
                details=(
                    "report-task.txt is malformed or missing ceTaskId; refusing project-level Quality Gate "
                    "fallback."
                ),
                project_key=self.config.project_key,
                server_url=self.config.host_url.rstrip("/"),
            )

        self._last_ce_metadata = {}
        ce_status, resolved_aid, ce_comp = self.resolve_ce_task(ce_task_id, token=token)
        ce_revision = str(self._last_ce_metadata.get("revision", "") or "").strip()
        if ce_status != "SUCCESS" or not resolved_aid:
            return SonarResult(
                executed=True,
                passed=False,
                status=f"CE_{ce_status}" if ce_status else "CE_FAILED",
                sonar_status=f"CE_{ce_status}" if ce_status else "CE_FAILED",
                details=(
                    f"SonarQube Compute Engine task {ce_task_id} did not succeed "
                    f"(status={ce_status}, analysisId={resolved_aid!r})."
                ),
                ce_task_id=ce_task_id,
                analysis_id=resolved_aid,
                project_key=self.config.project_key,
                server_url=self.config.host_url.rstrip("/"),
                revision=ce_revision,
            )
        if not ce_comp or ce_comp != self.config.project_key:
            return SonarResult(
                executed=True,
                passed=False,
                status="METADATA_MISMATCH",
                sonar_status="METADATA_MISMATCH",
                details=(
                    f"CE task component {ce_comp!r} != configured "
                    f"{self.config.project_key!r}"
                ),
                ce_task_id=ce_task_id,
                project_key=ce_comp,
                server_url=self.config.host_url.rstrip("/"),
                revision=ce_revision,
            )
        if ce_revision and not _HEX40_RE.match(ce_revision):
            return SonarResult(
                executed=True,
                passed=False,
                status="REVISION_INVALID",
                sonar_status="REVISION_INVALID",
                details=f"CE task {ce_task_id} returned abbreviated or malformed revision {ce_revision!r}.",
                ce_task_id=ce_task_id,
                analysis_id=resolved_aid,
                project_key=self.config.project_key,
                server_url=self.config.host_url.rstrip("/"),
                revision=ce_revision,
            )
        if scm_revision and not ce_revision and resolved_aid:
            # SonarQube Server records the revision on the analysis, not on the CE task: read it from the
            # analysis that THIS scan's CE task produced (looked up by its id, never "the latest").
            ce_revision = self._analysis_revision(resolved_aid, token=token)
        if scm_revision and ce_revision != scm_revision:
            return SonarResult(
                executed=True,
                passed=False,
                status="REVISION_MISMATCH",
                sonar_status="REVISION_MISMATCH",
                details=(f"CE task {ce_task_id} analysed revision {ce_revision or '(none reported)'!r}, "
                         f"not the requested {scm_revision!r}; refusing to bind its Quality Gate."),
                ce_task_id=ce_task_id,
                analysis_id=resolved_aid,
                project_key=self.config.project_key,
                server_url=self.config.host_url.rstrip("/"),
                revision=ce_revision,
            )
        analysis_id = resolved_aid

        api_result = self._fetch_project_status(
            token=token,
            branch_name=branch_name,
            analysis_id=analysis_id,
            ce_task_id=ce_task_id,
            revision=ce_revision,
        )
        if api_result is None:
            return SonarResult(
                executed=True,
                passed=False,
                status="API_UNAVAILABLE",
                sonar_status="API_UNAVAILABLE",
                details=(
                    "SonarQube Quality Gate API response unavailable; failing closed. "
                    f"Scanner exit={proc.returncode}."
                ),
                analysis_id=analysis_id,
                ce_task_id=ce_task_id,
                project_key=self.config.project_key,
                server_url=self.config.host_url.rstrip("/"),
            )

        if proc.returncode != 0 and api_result.passed:
            return SonarResult(
                executed=True,
                passed=False,
                status="SCANNER_ERROR",
                sonar_status=api_result.sonar_status,
                details=f"sonar-scanner exited {proc.returncode}: {proc.stderr.strip()}",
                conditions=api_result.conditions,
                analysis_id=api_result.analysis_id,
                ce_task_id=api_result.ce_task_id,
                project_key=api_result.project_key,
                server_url=api_result.server_url,
            )

        if not api_result.passed:
            issues_summary = self._fetch_actionable_issues(token=token, branch_name=branch_name)
            if issues_summary:
                api_result = SonarResult(
                    executed=api_result.executed,
                    passed=False,
                    status=api_result.status,
                    sonar_status=api_result.sonar_status,
                    details=f"{api_result.details}\nIssues:\n{issues_summary}",
                    conditions=api_result.conditions,
                    analysis_id=api_result.analysis_id,
                    ce_task_id=api_result.ce_task_id,
                    project_key=api_result.project_key,
                    server_url=api_result.server_url,
                )
        if scm_revision:
            # Phase 8.1: every result that came from THIS scan's analysis carries that analysis' identity and the
            # verified revision, whether the gate passed or failed (a failed gate is a bound, real outcome).
            import dataclasses
            api_result = dataclasses.replace(api_result, analysis_id=api_result.analysis_id or analysis_id,
                                             ce_task_id=api_result.ce_task_id or ce_task_id, revision=ce_revision)
        return api_result

    @staticmethod
    def _read_report_task_metadata(metadata_file: Path) -> dict[str, str]:
        """U6: bounded, no-follow, strict UTF-8; duplicate or malformed keys raise BoundedParseError."""
        return parse_report_task_file(metadata_file)

    def resolve_ce_task(
        self,
        ce_task_id: str,
        *,
        token: str,
        max_wait_seconds: float | None = None,
    ) -> tuple[str, str, str]:
        """Poll `/api/ce/task` until terminal completion or timeout; return `(status, analysisId, componentKey)`."""
        wait_limit = float(self.config.wait_seconds if max_wait_seconds is None else max_wait_seconds)
        deadline = time.monotonic() + max(0.0, wait_limit)
        while True:
            ce_payload, ce_code = self._api_get_json("/api/ce/task", {"id": ce_task_id}, token=token)
            if ce_code in (401, 403):
                return "AUTH_FAILED", "", ""
            if ce_code == 404 or (ce_code is not None and 400 <= ce_code < 500):
                return "NOT_FOUND", "", ""
            task_obj = ce_payload.get("task") if isinstance(ce_payload, dict) else None
            if ce_code == 200 and isinstance(task_obj, dict):
                ce_status = str(task_obj.get("status", "UNKNOWN")).upper()
                analysis_id = str(task_obj.get("analysisId", "") or "")
                component_key = str(task_obj.get("componentKey", "") or "")
                revision = str(
                    task_obj.get("revision")
                    or task_obj.get("scmRevision")
                    or task_obj.get("commitSha")
                    or ""
                ).strip()
                if ce_status in ("SUCCESS", "FAILED", "CANCELED"):
                    self._last_ce_metadata = {
                        "ce_task_id": ce_task_id,
                        "analysis_id": analysis_id,
                        "component_key": component_key,
                        "revision": revision,
                    }
                    return ce_status, analysis_id, component_key
            if time.monotonic() >= deadline:
                return "TIMEOUT", "", ""
            time.sleep(min(2.0, max(0.05, deadline - time.monotonic())))

    def fetch_quality_gate_by_analysis_id(
        self,
        *,
        analysis_id: str,
        ce_task_id: str = "",
        expected_project_key: str = "",
        expected_server_url: str = "",
        token: str | None = None,
    ) -> SonarResult:
        """Query Quality Gate strictly by `analysisId` (plus optional `ceTaskId`) without re-scanning."""
        configured_host = self.config.host_url.rstrip("/")
        configured_proj = self.config.project_key

        if not self.config.enabled:
            return SonarResult(
                executed=False,
                passed=False,
                status="NOT_CONFIGURED",
                sonar_status="NOT_CONFIGURED",
                details="SonarQube quality gate is disabled in config; cannot mark fix verified.",
                analysis_id=analysis_id,
                ce_task_id=ce_task_id,
                project_key=configured_proj,
                server_url=configured_host,
            )

        if expected_project_key and expected_project_key != configured_proj:
            return SonarResult(
                executed=False,
                passed=False,
                status="PROJECT_MISMATCH",
                sonar_status="PROJECT_MISMATCH",
                details=f"Expected projectKey {expected_project_key!r} != configured {configured_proj!r}.",
                analysis_id=analysis_id,
                ce_task_id=ce_task_id,
                project_key=expected_project_key,
                server_url=configured_host,
            )
        if expected_server_url and expected_server_url.rstrip("/") != configured_host:
            return SonarResult(
                executed=False,
                passed=False,
                status="SERVER_MISMATCH",
                sonar_status="SERVER_MISMATCH",
                details=f"Expected serverUrl {expected_server_url.rstrip('/')!r} != configured {configured_host!r}.",
                analysis_id=analysis_id,
                ce_task_id=ce_task_id,
                project_key=configured_proj,
                server_url=expected_server_url.rstrip("/"),
            )

        clean_aid = analysis_id.strip()
        if not clean_aid:
            return SonarResult(
                executed=False,
                passed=False,
                status="MISSING_ANALYSIS_ID",
                sonar_status="MISSING_ANALYSIS_ID",
                details="Missing SonarQube analysisId; refusing project-level fallback.",
                ce_task_id=ce_task_id,
                project_key=configured_proj,
                server_url=configured_host,
            )

        clean_ce = ce_task_id.strip()
        if not clean_ce:
            return SonarResult(
                executed=False,
                passed=False,
                status="MISSING_CE_TASK_ID",
                sonar_status="MISSING_CE_TASK_ID",
                details="Missing SonarQube ceTaskId; refusing analysisId-only Quality Gate lookup.",
                analysis_id=clean_aid,
                project_key=configured_proj,
                server_url=configured_host,
            )

        effective_token = (token if token is not None else self._configured_token()).strip()
        if not effective_token:
            return SonarResult(
                executed=False,
                passed=False,
                status="MISSING_CREDENTIALS",
                sonar_status="MISSING_CREDENTIALS",
                details=f"Missing {self.config.token_env}; cannot query SonarQube Quality Gate API.",
                analysis_id=clean_aid,
                ce_task_id=clean_ce,
                project_key=configured_proj,
                server_url=configured_host,
            )

        self._last_ce_metadata = {}
        ce_status, resolved_aid, ce_comp = self.resolve_ce_task(clean_ce, token=effective_token)
        ce_revision = str(self._last_ce_metadata.get("revision", "") or "")
        if not ce_comp or ce_comp != configured_proj:
            return SonarResult(
                executed=True,
                passed=False,
                status="PROJECT_MISMATCH",
                sonar_status="PROJECT_MISMATCH",
                details=f"CE task component {ce_comp!r} != configured {configured_proj!r}.",
                analysis_id=resolved_aid,
                ce_task_id=clean_ce,
                project_key=ce_comp,
                server_url=configured_host,
                revision=ce_revision,
            )
        if ce_status != "SUCCESS":
            return SonarResult(
                executed=True,
                passed=False,
                status=f"CE_{ce_status}",
                sonar_status=f"CE_{ce_status}",
                details=f"CE task {clean_ce} status is {ce_status} (expected SUCCESS).",
                analysis_id=resolved_aid or clean_aid,
                ce_task_id=clean_ce,
                project_key=configured_proj,
                server_url=configured_host,
                revision=ce_revision,
            )
        if not resolved_aid or resolved_aid != clean_aid:
            return SonarResult(
                executed=True,
                passed=False,
                status="ANALYSIS_ID_MISMATCH",
                sonar_status="ANALYSIS_ID_MISMATCH",
                details=(
                    f"CE task {clean_ce} resolved to analysisId {resolved_aid!r}, "
                    f"which does not match expected {clean_aid!r}."
                ),
                analysis_id=resolved_aid,
                ce_task_id=clean_ce,
                project_key=configured_proj,
                server_url=configured_host,
                revision=ce_revision,
            )

        if ce_revision and not _HEX40_RE.match(ce_revision):
            return SonarResult(
                executed=True,
                passed=False,
                status="REVISION_INVALID",
                sonar_status="REVISION_INVALID",
                details=f"CE task {clean_ce} returned abbreviated or malformed revision {ce_revision!r}.",
                analysis_id=resolved_aid,
                ce_task_id=clean_ce,
                project_key=configured_proj,
                server_url=configured_host,
                revision=ce_revision,
            )

        api_result = self._fetch_project_status(
            token=effective_token,
            branch_name="",
            analysis_id=clean_aid,
            ce_task_id=clean_ce,
            revision=ce_revision,
        )
        if api_result is None:
            return SonarResult(
                executed=True,
                passed=False,
                status="API_UNAVAILABLE",
                sonar_status="API_UNAVAILABLE",
                details="SonarQube Quality Gate API response unavailable; failing closed.",
                analysis_id=clean_aid,
                ce_task_id=clean_ce,
                project_key=configured_proj,
                server_url=configured_host,
                revision=ce_revision,
            )
        return api_result

    def _analysis_revision(self, analysis_id: str, *, token: str) -> str:
        data, _ = self._api_get_json("/api/project_analyses/search",
                                     {"project": self.config.project_key, "ps": "100"}, token=token)
        for a in (data or {}).get("analyses") or []:
            if isinstance(a, dict) and a.get("key") == analysis_id:
                rev = str(a.get("revision") or "").strip()
                return rev if _HEX40_RE.match(rev) else ""
        return ""

    def _api_get_json(self, path: str, query: dict[str, str], *, token: str) -> tuple[dict[str, Any] | None, int | None]:
        url = f"{self.config.host_url.rstrip('/')}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return (data if isinstance(data, dict) else None), 200
        except urllib.error.HTTPError as exc:
            return None, exc.code
        except (urllib.error.URLError, json.JSONDecodeError, TimeoutError, ValueError):
            return None, None

    def _fetch_project_status(
        self,
        *,
        token: str,
        branch_name: str,
        analysis_id: str = "",
        ce_task_id: str = "",
        revision: str = "",
    ) -> SonarResult | None:
        configured_proj = self.config.project_key
        configured_host = self.config.host_url.rstrip("/")
        if analysis_id:
            query: dict[str, str] = {"analysisId": analysis_id}
        else:
            query = {"projectKey": configured_proj}
            if self.config.use_branch_analysis and branch_name:
                query["branch"] = branch_name

        payload, http_code = self._api_get_json("/api/qualitygates/project_status", query, token=token)
        if http_code in (401, 403):
            return SonarResult(
                executed=True,
                passed=False,
                status="AUTH_FAILED",
                sonar_status="AUTH_FAILED",
                details=(
                    f"SonarQube Quality Gate API rejected credentials (HTTP {http_code}); "
                    f"check {self.config.token_env} and private-project permissions."
                ),
                analysis_id=analysis_id,
                ce_task_id=ce_task_id,
                project_key=configured_proj,
                server_url=configured_host,
            )
        if payload is None:
            return None

        project_status = payload.get("projectStatus")
        if not isinstance(project_status, dict) or "status" not in project_status:
            return SonarResult(
                executed=True,
                passed=False,
                status="API_ERROR",
                sonar_status="API_ERROR",
                details="Malformed Quality Gate response (missing projectStatus.status).",
                analysis_id=analysis_id,
                ce_task_id=ce_task_id,
                project_key=configured_proj,
                server_url=configured_host,
            )

        status = str(project_status["status"] or "").strip().upper()
        if not status:
            return SonarResult(
                executed=True,
                passed=False,
                status="API_ERROR",
                sonar_status="API_ERROR",
                details="Malformed Quality Gate response (empty projectStatus.status).",
                analysis_id=analysis_id,
                ce_task_id=ce_task_id,
                project_key=configured_proj,
                server_url=configured_host,
            )
        if status in ("PENDING", "IN_PROGRESS"):
            return SonarResult(
                executed=True,
                passed=False,
                status="PENDING",
                sonar_status=status,
                details="SonarQube Quality Gate analysis is still pending; failing closed.",
                conditions=list(project_status.get("conditions", [])),
                analysis_id=analysis_id,
                ce_task_id=ce_task_id,
                project_key=configured_proj,
                server_url=configured_host,
            )

        conditions = list(project_status.get("conditions", []))
        failed_conds = [c for c in conditions if c.get("status") != "OK"]
        details = (
            "All quality gate conditions passed."
            if status == "OK"
            else "; ".join(
                f"{c.get('metricKey')}={c.get('actualValue')} ({c.get('status')})"
                for c in failed_conds
            )
            or f"Quality gate status: {status}"
        )
        return SonarResult(
            executed=True,
            passed=(status == "OK"),
            status=status,
            sonar_status=status,
            details=details,
            conditions=conditions,
            analysis_id=analysis_id,
            ce_task_id=ce_task_id,
            project_key=configured_proj,
            server_url=configured_host,
            revision=revision,
        )

    def _fetch_actionable_issues(self, *, token: str, branch_name: str) -> str:
        query: dict[str, str] = {
            "componentKeys": self.config.project_key,
            "resolved": "false",
            "ps": "10",
        }
        if self.config.use_branch_analysis and branch_name:
            query["branch"] = branch_name

        payload, _ = self._api_get_json("/api/issues/search", query, token=token)
        if not payload:
            return ""
        issues = payload.get("issues", [])
        if not isinstance(issues, list) or not issues:
            return ""
        lines: list[str] = []
        for item in issues[:10]:
            if not isinstance(item, dict):
                continue
            comp = str(item.get("component", "")).split(":")[-1]
            line = item.get("line", "?")
            rule = item.get("rule", "?")
            sev = item.get("severity", "?")
            msg = item.get("message", "")
            lines.append(f"- [{sev}] {comp}:{line} ({rule}): {msg}")
        return "\n".join(lines)


# Analysis-scope keys a target repository may set for its own scan (12.2.12, R10). Bootstrap,
# server, credential, proxy, JVM, plugin and working-directory keys are never forwarded.
TARGET_SONAR_PROPERTY_ALLOWLIST = frozenset(
    {
        "sonar.exclusions",
        "sonar.inclusions",
        "sonar.tests",
        "sonar.test.inclusions",
        "sonar.test.exclusions",
        "sonar.coverage.exclusions",
        "sonar.cpd.exclusions",
        "sonar.sourceEncoding",
        "sonar.python.version",
    }
)
_SAFE_SONAR_VALUE_RE = re.compile(r"^[A-Za-z0-9_.,*/ \-]{1,2000}$")


def _parse_java_properties(text: str) -> list[tuple[str, str]]:
    """Minimal `.properties` parser (comments, `=`/`:`/space separators, line continuations)."""
    entries: list[tuple[str, str]] = []
    logical = ""
    for raw in text.splitlines():
        line = raw.lstrip()
        if not logical and (not line or line.startswith(("#", "!"))):
            continue
        if line.endswith("\\") and not line.endswith("\\\\"):
            logical += line[:-1]
            continue
        logical += line
        match = re.match(r"^([^=:\s]+)(?:\s*[=:]\s*|\s+)(.*)$", logical)
        if match:
            entries.append((match.group(1).strip(), match.group(2).strip()))
        logical = ""
    return entries


def target_analysis_properties(worktree_dir: Path) -> list[tuple[str, str]]:
    """Allowlisted analysis-scope properties from the export's `sonar-project.properties`."""
    props = worktree_dir / "sonar-project.properties"
    try:
        if props.is_symlink() or not props.is_file():
            return []
        text = props.read_text(encoding="utf-8", errors="replace")[:65536]
    except OSError:
        return []
    out: list[tuple[str, str]] = []
    for key, value in _parse_java_properties(text):
        if key not in TARGET_SONAR_PROPERTY_ALLOWLIST or not _SAFE_SONAR_VALUE_RE.match(value):
            continue
        if any(part.strip().startswith("/") or ".." in part for part in value.split(",")):
            continue
        out.append((key, value))
    return out
