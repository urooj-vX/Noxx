"""Omega runtime bridge and stage orchestration with retries."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any, Protocol, TypeVar

from noxx.config import OmegaConfig
from noxx.logging_utils import RunLogger
from noxx.models import IssueCheckpoint, Stage
from noxx.state import CheckpointStore

T = TypeVar("T")


class OmegaTransport(Protocol):
    """Minimal subset of omega_client.Client used by Noxx."""

    def entries(self) -> dict[str, Any]: ...

    @property
    def threads(self) -> Any: ...

    @property
    def runs(self) -> Any: ...


class OmegaExecutionError(RuntimeError):
    """Raised when an Omega workflow execution fails or times out."""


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
                err_msg = f"Omega run {current.omega_run_id or '?'} ended with status={status}"
                current.error = err_msg
                self.store.save_checkpoint(current)
                self.logger.log(
                    "omega_run_failed",
                    issue_number=checkpoint.issue_number,
                    attempt=attempt,
                    level="ERROR",
                    details={"run_id": current.omega_run_id, "status": status},
                )
                raise OmegaExecutionError(err_msg)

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
