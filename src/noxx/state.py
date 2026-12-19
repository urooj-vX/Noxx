"""SQLite-backed durable per-issue checkpoint store and side-effect journal."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from noxx.models import IssueCheckpoint, Stage, utc_now_iso


class CheckpointStore:
    """Crash-durable state store for per-issue checkpoints and side-effect journals."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS issue_checkpoints (
                    run_id TEXT NOT NULL,
                    issue_number INTEGER NOT NULL,
                    stage TEXT NOT NULL,
                    outcome TEXT,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, issue_number)
                );

                CREATE TABLE IF NOT EXISTS side_effect_journal (
                    run_id TEXT NOT NULL,
                    issue_number INTEGER NOT NULL,
                    step_key TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, issue_number, step_key)
                );
                """
            )

    def start_run(self, run_id: str) -> None:
        """Create or resume a run record."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (run_id, started_at, status)
                VALUES (?, ?, 'running')
                ON CONFLICT(run_id) DO UPDATE SET status = 'running'
                """,
                (run_id, utc_now_iso()),
            )

    def finish_run(self, run_id: str, status: str = "completed") -> None:
        """Mark a run completed or failed."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET finished_at = ?, status = ? WHERE run_id = ?",
                (utc_now_iso(), status, run_id),
            )

    def latest_run_id(self) -> str | None:
        """Return the most recently started run_id, if any."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT run_id FROM runs ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            return str(row["run_id"]) if row else None

    def save_checkpoint(self, checkpoint: IssueCheckpoint) -> None:
        """Atomically persist an IssueCheckpoint."""
        checkpoint.updated_at = utc_now_iso()
        payload_json = json.dumps(checkpoint.to_dict(), sort_keys=True)
        outcome_val = checkpoint.outcome.value if checkpoint.outcome is not None else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO issue_checkpoints (
                    run_id, issue_number, stage, outcome, payload_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, issue_number) DO UPDATE SET
                    stage = excluded.stage,
                    outcome = excluded.outcome,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    checkpoint.run_id,
                    checkpoint.issue_number,
                    checkpoint.stage.value,
                    outcome_val,
                    payload_json,
                    checkpoint.updated_at,
                ),
            )

    def load_checkpoint(self, run_id: str, issue_number: int) -> IssueCheckpoint | None:
        """Load the latest checkpoint for a given run and issue."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM issue_checkpoints WHERE run_id = ? AND issue_number = ?",
                (run_id, issue_number),
            ).fetchone()
            if not row:
                return None
            return IssueCheckpoint.from_dict(json.loads(row["payload_json"]))

    def list_checkpoints(self, run_id: str) -> list[IssueCheckpoint]:
        """List all issue checkpoints for a run ordered by issue_number."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM issue_checkpoints WHERE run_id = ? ORDER BY issue_number ASC",
                (run_id,),
            ).fetchall()
            return [IssueCheckpoint.from_dict(json.loads(row["payload_json"])) for row in rows]

    def list_incomplete_issues(self, run_id: str) -> list[IssueCheckpoint]:
        """List issue checkpoints whose stage is not DONE."""
        return [cp for cp in self.list_checkpoints(run_id) if cp.stage != Stage.DONE]

    def record_journal(
        self,
        run_id: str,
        issue_number: int,
        step_key: str,
        result: dict[str, Any],
    ) -> None:
        """Record an idempotent side-effect result in the journal."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO side_effect_journal (run_id, issue_number, step_key, result_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(run_id, issue_number, step_key) DO UPDATE SET
                    result_json = excluded.result_json
                """,
                (
                    run_id,
                    issue_number,
                    step_key,
                    json.dumps(result, sort_keys=True),
                    utc_now_iso(),
                ),
            )

    def get_journal(
        self,
        run_id: str,
        issue_number: int,
        step_key: str,
    ) -> dict[str, Any] | None:
        """Retrieve a previously committed side-effect result, if present."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT result_json FROM side_effect_journal
                WHERE run_id = ? AND issue_number = ? AND step_key = ?
                """,
                (run_id, issue_number, step_key),
            ).fetchone()
            if not row:
                return None
            return dict(json.loads(row["result_json"]))
