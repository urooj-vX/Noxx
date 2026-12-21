"""Omega runtime bridge and stage orchestration with retries."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from typing import Any, NoReturn, Protocol, TypeVar

from noxx.config import OmegaConfig
from noxx.git_ops import WorktreeStateError
from noxx.logging_utils import RunLogger
from noxx.models import IssueCheckpoint, Stage
from noxx.sandbox import SandboxIsolationError
from noxx.state import CheckpointStore

T = TypeVar("T")

_STAGE_PROTOCOL_LINE_RE = re.compile(r"^__NOXX_STAGE_ERROR_V1__=(\{.*\})$")
_ALLOWED_STAGE_FAILURE_KINDS = frozenset(
    {
        "fatal_sandbox_error",
        "worktree_state_error",
        "execution_failure",
        "stage_retryable_error",
        "resumable_failure",
    }
)


class OmegaTransport(Protocol):
    """Minimal subset of omega_client.Client used by Noxx."""

    def entries(self) -> dict[str, Any]: ...

    @property
    def threads(self) -> Any: ...

    @property
    def runs(self) -> Any: ...


class OmegaExecutionError(RuntimeError):
    """Raised when an Omega workflow execution fails or times out."""


class OmegaFatalSecurityError(SandboxIsolationError, OmegaExecutionError):
    """Fatal OS-sandbox or security-policy violation propagated through Omega."""


class OmegaWorktreeError(WorktreeStateError, OmegaExecutionError):
    """Terminal worktree safety/identity error propagated through Omega."""


class OmegaTerminalIssueError(OmegaExecutionError):
    """Terminal non-resumable per-issue stage execution error in Omega."""


def _extract_run_error_text(run: dict[str, Any]) -> str:
    err = run.get("error")
    if isinstance(err, dict):
        parts = [str(err.get("code", "")), str(err.get("message", ""))]
        return ": ".join(p for p in parts if p)
    if err:
        return str(err)
    return ""


def _parse_strict_protocol_record(run_err: str) -> tuple[str, str]:
    """Parse ONLY an anchored `__NOXX_STAGE_ERROR_V1__=<json>` protocol line; ignore spoofs."""
    parsed_kind = ""
    parsed_msg = ""
    for line in run_err.splitlines():
        match = _STAGE_PROTOCOL_LINE_RE.match(line)
        if not match:
            continue
        try:
            parsed = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        kind = parsed.get("failure_kind")
        exit_code = parsed.get("exit_code")
        if (
            isinstance(kind, str)
            and kind in _ALLOWED_STAGE_FAILURE_KINDS
            and isinstance(exit_code, int)
            and not isinstance(exit_code, bool)
        ):
            parsed_kind = kind
            msg = parsed.get("message")
            parsed_msg = msg if isinstance(msg, str) else ""
    return parsed_kind, parsed_msg


def _classify_omega_failure(current: IssueCheckpoint, run: dict[str, Any]) -> tuple[str, str]:
    """Return `(failure_kind, error_message)` honoring authoritative SQLite state first."""
    run_err = _extract_run_error_text(run)
    proto_kind, proto_msg = _parse_strict_protocol_record(run_err)

    # SQLite failure_kind persisted by stage_cli is authoritative and must NEVER be
    # overridden by incidental exception names inside stdout/stderr text.
    if current.failure_kind in ("publication_lock_contention", "publication_pending_reconciliation"):
        detail = current.error or proto_msg or run_err or "publication pending"
        return current.failure_kind, detail
    if current.failure_kind in (
        "fatal_sandbox_error",
        "worktree_state_error",
        "execution_failure",
        "verification_invalidated",
        "manual_review_required",
    ):
        detail = current.error or proto_msg or run_err or (
            f"Omega run {current.omega_run_id or '?'} ended with status={run.get('status', 'failed')}"
        )
        return current.failure_kind, detail

    if current.failure_kind == "stage_retryable_error" or current.stage == Stage.FAILED:
        detail = current.error or proto_msg or run_err or (
            f"Omega run {current.omega_run_id or '?'} ended with status={run.get('status', 'failed')}"
        )
        return "execution_failure", detail

    detail = current.error or proto_msg or run_err or (
        f"Omega run {current.omega_run_id or '?'} ended with status={run.get('status', 'failed')}"
    )
    if proto_kind == "fatal_sandbox_error":
        return "fatal_sandbox_error", detail
    if proto_kind == "worktree_state_error":
        return "worktree_state_error", detail
    if proto_kind in ("execution_failure", "stage_retryable_error"):
        return "execution_failure", detail
    return "resumable_failure", detail


def _raise_typed_omega_failure(
    store: CheckpointStore,
    logger: RunLogger,
    current: IssueCheckpoint,
    *,
    run: dict[str, Any],
    attempt: int,
    status: str,
) -> NoReturn:
    kind, detail = _classify_omega_failure(current, run)
    current.error = detail
    current.failure_kind = kind
    if kind in ("worktree_state_error", "execution_failure", "verification_invalidated"):
        current.stage = Stage.FAILED
    store.save_checkpoint(current)
    logger.log(
        "omega_run_failed",
        issue_number=current.issue_number,
        attempt=attempt,
        level="ERROR",
        details={
            "run_id": current.omega_run_id,
            "status": status,
            "failure_kind": kind,
            "error": detail,
        },
    )
    if kind == "fatal_sandbox_error":
        raise OmegaFatalSecurityError(detail)
    if kind == "worktree_state_error":
        raise OmegaWorktreeError(detail)
    if kind in ("execution_failure", "verification_invalidated"):
        raise OmegaTerminalIssueError(detail)
    raise OmegaExecutionError(detail)


class OmegaDurableOrchestrator:
    """Orchestrates per-issue workflows via Omega (`omega_client`) or local SQLite checkpoints."""

    def __init__(
        self,
        omega_config: OmegaConfig,
        store: CheckpointStore,
        logger: RunLogger,
        client_factory: Callable[[str, str, int], OmegaTransport] | None = None,
    ) -> None:
        self.config = omega_config
        self.store = store
        self.logger = logger
        self._client_factory = client_factory
        self._client: OmegaTransport | None = None

    def _get_client(self) -> OmegaTransport | None:
        if not self.config.enabled:
            return None
        if self._client is not None:
            return self._client

        token = os.environ.get(self.config.token_env, "")
        if not token:
            raise RuntimeError(
                f"Omega is enabled but client token env var {self.config.token_env!r} is empty. "
                "Export it with the same bearer token configured for `omega serve` (OMEGA_SERVE_TOKEN)."
            )

        if self._client_factory is not None:
            self._client = self._client_factory(
                self.config.url, token, self.config.request_timeout_seconds
            )
            return self._client

        try:
            from omega_client import connect  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "omega-client is required when [omega].enabled = true. Install with `pip install omega-client`."
            ) from exc

        self._client = connect(
            self.config.url,
            token,
            timeout=self.config.request_timeout_seconds,
        )
        return self._client

    def _resolve_entry_id(self, client: OmegaTransport) -> str:
        entries = client.entries().get("entries", [])
        entry_id = self.config.entry_id
        if entries and not any(e.get("id") == entry_id for e in entries):
            entry_id = str(entries[0]["id"])
        return entry_id

    def ensure_issue_thread(self, checkpoint: IssueCheckpoint) -> str:
        """Create or reuse an idempotent Omega thread ID for the issue."""
        if checkpoint.omega_thread_id:
            return checkpoint.omega_thread_id

        deterministic_id = f"{checkpoint.run_id}-issue-{checkpoint.issue_number}"
        client = self._get_client()
        if client is None:
            checkpoint.omega_thread_id = f"local-{deterministic_id}"
            self.store.save_checkpoint(checkpoint)
            return checkpoint.omega_thread_id

        entry_id = self._resolve_entry_id(client)
        thread = client.threads.create(
            {"entryId": entry_id},
            thread_id=deterministic_id,
            if_exists="do_nothing",
        )
        checkpoint.omega_thread_id = str(thread["id"])
        self.store.save_checkpoint(checkpoint)
        self.logger.log(
            "omega_thread_created",
            issue_number=checkpoint.issue_number,
            details={"thread_id": checkpoint.omega_thread_id, "entry_id": entry_id},
        )
        return checkpoint.omega_thread_id

    def run_omega_workflow(
        self,
        checkpoint: IssueCheckpoint,
        config_path: str,
        *,
        max_attempts: int = 2,
        backoff_seconds: float = 1.0,
    ) -> dict[str, Any]:
        """Execute an Omega Studio workflow run for one issue.

        Idempotency semantics:
        - `omega_dispatch_seq` increments once per logical `run_omega_workflow` call
          and is persisted to SQLite before dispatching.
        - Transport retries within the same `run_omega_workflow` call reuse the same
          `idempotency_key` (`<run_id>-issue-<num>-d<seq>`), so the server deduplicates
          ambiguous HTTP retries for the same run.
        - Subsequent `noxx resume` invocations increment `omega_dispatch_seq` (`d2`, `d3`),
          starting a new Omega run on the same thread instead of replaying a prior failed run.
        """
        client = self._get_client()
        if client is None:
            raise RuntimeError("Omega server client is not enabled.")

        thread_id = self.ensure_issue_thread(checkpoint)
        entry_id = self._resolve_entry_id(client)

        latest = self.store.load_checkpoint(checkpoint.run_id, checkpoint.issue_number) or checkpoint
        latest.omega_thread_id = thread_id
        latest.omega_dispatch_seq += 1
        dispatch_seq = latest.omega_dispatch_seq
        self.store.save_checkpoint(latest)

        idempotency_key = f"{checkpoint.run_id}-issue-{checkpoint.issue_number}-d{dispatch_seq}"

        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            self.logger.log(
                "omega_run_started",
                issue_number=checkpoint.issue_number,
                attempt=attempt,
                details={
                    "thread_id": thread_id,
                    "entry_id": entry_id,
                    "dispatch_seq": dispatch_seq,
                    "idempotency_key": idempotency_key,
                },
            )
            try:
                run = client.runs.wait(
                    {
                        "entry": entry_id,
                        "input": {
                            "issueNumber": checkpoint.issue_number,
                            "configPath": config_path,
                            "runId": checkpoint.run_id,
                            "stageTimeoutMs": self.config.stage_timeout_seconds * 1000,
                            "repairTimeoutMs": self.config.repair_stage_timeout_seconds * 1000,
                        },
                    },
                    thread_id=thread_id,
                    durability="sync",
                    idempotency_key=idempotency_key,
                )
            except (SandboxIsolationError, WorktreeStateError) as exc:
                self.logger.log(
                    "stage_failed",
                    issue_number=checkpoint.issue_number,
                    role="omega",
                    attempt=attempt,
                    level="ERROR",
                    details={"error": str(exc), "error_type": type(exc).__name__},
                )
                checkpoint.error = f"omega workflow failed: {exc}"
                self.store.save_checkpoint(checkpoint)
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                self.logger.log(
                    "omega_run_transport_error",
                    issue_number=checkpoint.issue_number,
                    attempt=attempt,
                    level="ERROR",
                    details={"error": str(exc), "idempotency_key": idempotency_key},
                )
                if attempt < max_attempts:
                    time.sleep(backoff_seconds * attempt)
                continue

            current = self.store.load_checkpoint(checkpoint.run_id, checkpoint.issue_number) or latest
            current.omega_thread_id = thread_id
            current.omega_dispatch_seq = dispatch_seq
            current.omega_run_id = str(run.get("id", ""))
            status = str(run.get("status", "")).lower()
            if status in ("failed", "cancelled", "timeout"):
                _raise_typed_omega_failure(
                    self.store,
                    self.logger,
                    current,
                    run=run,
                    attempt=attempt,
                    status=status,
                )

            self.store.save_checkpoint(current)
            self.logger.log(
                "omega_run_completed",
                issue_number=checkpoint.issue_number,
                attempt=attempt,
                details={"omega_run_id": current.omega_run_id, "status": status or "succeeded"},
            )
            return dict(run)

        assert last_exc is not None
        current = self.store.load_checkpoint(checkpoint.run_id, checkpoint.issue_number) or latest
        err_msg = f"Omega workflow failed after {max_attempts} attempt(s): {last_exc}"
        current.error = err_msg
        self.store.save_checkpoint(current)
        raise OmegaExecutionError(err_msg) from last_exc

    def run_stage_with_retry(
        self,
        checkpoint: IssueCheckpoint,
        stage: Stage,
        fn: Callable[[], T],
        *,
        max_attempts: int = 2,
        backoff_seconds: float = 1.0,
    ) -> T:
        """Execute a stage locally with retries and SQLite checkpointing (when Omega is disabled)."""
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            checkpoint.stage = stage
            self.store.save_checkpoint(checkpoint)
            self.logger.log(
                "stage_started",
                issue_number=checkpoint.issue_number,
                role=stage.value,
                attempt=attempt,
                details={"thread_id": checkpoint.omega_thread_id},
            )
            try:
                result = fn()
                self.logger.log(
                    "stage_completed",
                    issue_number=checkpoint.issue_number,
                    role=stage.value,
                    attempt=attempt,
                )
                return result
            except (SandboxIsolationError, WorktreeStateError) as exc:
                self.logger.log(
                    "stage_failed",
                    issue_number=checkpoint.issue_number,
                    role=stage.value,
                    attempt=attempt,
                    level="ERROR",
                    details={"error": str(exc), "error_type": type(exc).__name__},
                )
                checkpoint.error = f"{stage.value} failed: {exc}"
                self.store.save_checkpoint(checkpoint)
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                self.logger.log(
                    "stage_failed",
                    issue_number=checkpoint.issue_number,
                    role=stage.value,
                    attempt=attempt,
                    level="ERROR",
                    details={"error": str(exc)},
                )
                if attempt < max_attempts:
                    time.sleep(backoff_seconds * attempt)

        assert last_exc is not None
        checkpoint.error = f"{stage.value} failed after {max_attempts} attempt(s): {last_exc}"
        self.store.save_checkpoint(checkpoint)
        raise last_exc
