"""SQLite-backed durable per-issue checkpoint store and side-effect journal."""

from __future__ import annotations

import json
import re
import os
import socket
import sqlite3
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from noxx.models import GitHubIssue, IssueCheckpoint, Stage, issue_to_dict, utc_now_iso


def _pid_is_alive(pid: int) -> bool:
    """Return True if `pid` appears alive on this host; conservatively assume alive on EPERM."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


_OWN_START_IDENTITY: str | None = None


def _process_start_identity(pid: int) -> str:
    """Return a stable process-start identity for `pid` on this host ("" if unavailable).

    PID + start time uniquely identifies a process even when the OS later reuses the PID.
    """
    if pid <= 0:
        return ""
    try:
        proc = subprocess.run(  # noqa: S603
            ["/bin/ps", "-o", "lstart=", "-p", str(int(pid))],
            capture_output=True,
            text=True,
            timeout=5.0,
            env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return " ".join(proc.stdout.split())


def _own_start_identity() -> str:
    global _OWN_START_IDENTITY  # noqa: PLW0603
    if _OWN_START_IDENTITY is None:
        _OWN_START_IDENTITY = _process_start_identity(os.getpid())
    return _OWN_START_IDENTITY


def _parse_utc(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


# Absolute cap on how long one publication may hold the per-issue lease (N4). Every bounded
# step (git <= its timeout, gh <= gh_timeout_seconds) fits well inside it.
DEFAULT_MAX_LEASE_HOLD_SECONDS = 1800.0


class PublicationLease:
    """A held per-issue publication lease with heartbeat renewal and ownership checks."""

    def __init__(
        self,
        store: CheckpointStore,
        *,
        issue_number: int,
        run_id: str,
        worker_id: str,
        lease_token: str,
        ttl_seconds: float,
    ) -> None:
        self.store = store
        self.issue_number = issue_number
        self.run_id = run_id
        self.worker_id = worker_id
        self.lease_token = lease_token
        self.ttl_seconds = ttl_seconds
        self.lost = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def renew(self) -> bool:
        ok = self.store.renew_publication_lock(
            self.issue_number,
            worker_id=self.worker_id,
            lease_token=self.lease_token,
            ttl_seconds=self.ttl_seconds,
        )
        if not ok:
            self.lost = True
        return ok

    def ensure_held(self, *, min_remaining_seconds: float = 0.0, phase: str = "") -> None:
        """Raise PublicationLockError unless this worker still owns the lease AND the publication fence.

        `min_remaining_seconds` refuses to START a bounded side effect (e.g. `gh pr create`, at
        most its timeout) that could still be running when the lease's absolute hold expires
        (12.2.12, R6).
        """
        from noxx.publication_errors import PublicationLockError

        if self.lost or not self.renew():
            raise PublicationLockError(
                f"Publication lease for issue #{self.issue_number} was lost by worker {self.worker_id!r}; "
                "refusing further side effects."
            )
        if not self.store.publication_activity_owned(self.issue_number, lease_token=self.lease_token, phase=phase):
            raise PublicationLockError(
                f"Publication fence for issue #{self.issue_number} is not owned by worker {self.worker_id!r}; "
                "refusing further side effects."
            )
        if min_remaining_seconds > 0:
            remaining = self.store.publication_lock_remaining_seconds(
                self.issue_number, worker_id=self.worker_id, lease_token=self.lease_token
            )
            if remaining is None or remaining < min_remaining_seconds:
                raise PublicationLockError(
                    f"Publication lease for issue #{self.issue_number} has {remaining or 0:.0f}s of absolute hold "
                    f"left (< {min_remaining_seconds:.0f}s needed to finish the next step); refusing to start it."
                )

    def start_heartbeat(self) -> None:
        interval = max(0.05, self.ttl_seconds / 3.0)

        def _beat() -> None:
            while not self._stop.wait(interval):
                try:
                    if not self.renew():
                        return
                except sqlite3.Error:
                    continue

        self._thread = threading.Thread(
            target=_beat, name=f"noxx-lease-{self.issue_number}", daemon=True
        )
        self._thread.start()

    def stop_heartbeat(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)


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
                    queue_position INTEGER NOT NULL DEFAULT 0,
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

                CREATE TABLE IF NOT EXISTS publication_locks (
                    issue_number INTEGER PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    worker_id TEXT NOT NULL,
                    pid INTEGER NOT NULL DEFAULT 0,
                    acquired_at TEXT NOT NULL,
                    heartbeat_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );

                -- Durable publication fence (12.2.12, R6): one row per issue while a publication
                -- (commit -> push -> PR) is in progress. It outlives lease expiry, so a recovered
                -- lease never authorizes a second publisher while the first is still alive.
                -- Phase 1 U1 (Phase 0D M3): operator approvals for executable entries, bound to the exact
                -- (issue, baseline commit, path, blob). Never derived from issue text, labels or agent output.
                CREATE TABLE IF NOT EXISTS exec_bit_approvals (
                    issue_number INTEGER NOT NULL,
                    baseline_commit TEXT NOT NULL,
                    path TEXT NOT NULL,
                    blob_sha TEXT NOT NULL,
                    approved_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (issue_number, baseline_commit, path, blob_sha)
                );
                -- Phase 1 U4: every import that relied on an approval (append-only).
                CREATE TABLE IF NOT EXISTS exec_bit_approval_uses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    issue_number INTEGER NOT NULL,
                    baseline_commit TEXT NOT NULL,
                    path TEXT NOT NULL,
                    blob_sha TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    used_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS publication_activity (
                    issue_number INTEGER PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    worker_id TEXT NOT NULL,
                    lease_token TEXT NOT NULL,
                    pid INTEGER NOT NULL,
                    pid_start TEXT NOT NULL DEFAULT '',
                    hostname TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    phase TEXT NOT NULL DEFAULT ''
                );
                """
            )
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(issue_checkpoints)").fetchall()
            }
            if "queue_position" not in cols:
                conn.execute(
                    "ALTER TABLE issue_checkpoints ADD COLUMN queue_position INTEGER NOT NULL DEFAULT 0"
                )
            lock_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(publication_locks)").fetchall()
            }
            for col in ("hostname", "pid_start", "lease_token", "max_hold_until"):
                if col not in lock_cols:
                    try:
                        conn.execute(
                            f"ALTER TABLE publication_locks ADD COLUMN {col} TEXT NOT NULL DEFAULT ''"
                        )
                    except sqlite3.OperationalError as exc:
                        # A concurrent process migrated the same database first.
                        if "duplicate column" not in str(exc).lower():
                            raise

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
                    run_id, issue_number, stage, outcome, queue_position, payload_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, issue_number) DO UPDATE SET
                    stage = excluded.stage,
                    outcome = excluded.outcome,
                    queue_position = excluded.queue_position,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    checkpoint.run_id,
                    checkpoint.issue_number,
                    checkpoint.stage.value,
                    outcome_val,
                    checkpoint.queue_position,
                    payload_json,
                    checkpoint.updated_at,
                ),
            )

    def _initialize_queue_conn(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        issues: list[GitHubIssue],
        *,
        reject_duplicates: bool = False,
    ) -> tuple[list[IssueCheckpoint], list[int]]:
        seen: set[int] = set()
        duplicate_numbers: list[int] = []
        unique_issues: list[GitHubIssue] = []
        for issue in issues:
            if issue.number in seen:
                duplicate_numbers.append(issue.number)
                continue
            seen.add(issue.number)
            unique_issues.append(issue)

        if reject_duplicates and duplicate_numbers:
            raise ValueError(
                f"Duplicate issue IDs submitted in queue: {sorted(set(duplicate_numbers))}"
            )

        now = utc_now_iso()
        checkpoints: list[IssueCheckpoint] = []
        for pos, issue in enumerate(unique_issues):
            row = conn.execute(
                "SELECT payload_json FROM issue_checkpoints WHERE run_id = ? AND issue_number = ?",
                (run_id, issue.number),
            ).fetchone()
            if row is not None:
                cp = IssueCheckpoint.from_dict(json.loads(row["payload_json"]))
                changed = False
                if cp.issue_data is None:
                    cp.issue_data = issue_to_dict(issue)
                    changed = True
                if cp.queue_position != pos:
                    cp.queue_position = pos
                    changed = True
                if changed:
                    cp.updated_at = now
                    conn.execute(
                        """
                        UPDATE issue_checkpoints
                        SET queue_position = ?, payload_json = ?, updated_at = ?
                        WHERE run_id = ? AND issue_number = ?
                        """,
                        (
                            cp.queue_position,
                            json.dumps(cp.to_dict(), sort_keys=True),
                            cp.updated_at,
                            run_id,
                            issue.number,
                        ),
                    )
                checkpoints.append(cp)
                continue

            cp = IssueCheckpoint(
                run_id=run_id,
                issue_number=issue.number,
                issue_title=issue.title,
                issue_url=issue.url,
                stage=Stage.PENDING,
                queue_position=pos,
                issue_data=issue_to_dict(issue),
                updated_at=now,
            )
            conn.execute(
                """
                INSERT INTO issue_checkpoints (
                    run_id, issue_number, stage, outcome, queue_position, payload_json, updated_at
                )
                VALUES (?, ?, ?, NULL, ?, ?, ?)
                """,
                (
                    run_id,
                    issue.number,
                    Stage.PENDING.value,
                    pos,
                    json.dumps(cp.to_dict(), sort_keys=True),
                    now,
                ),
            )
            checkpoints.append(cp)
        return checkpoints, duplicate_numbers

    def initialize_queue(
        self,
        run_id: str,
        issues: list[GitHubIssue],
        *,
        reject_duplicates: bool = False,
    ) -> tuple[list[IssueCheckpoint], list[int]]:
        """Atomically persist idempotent PENDING checkpoints for a queue before execution."""
        with self._connect() as conn:
            return self._initialize_queue_conn(
                conn,
                run_id,
                issues,
                reject_duplicates=reject_duplicates,
            )

    def start_run_and_initialize_queue(
        self,
        run_id: str,
        issues: list[GitHubIssue],
        *,
        reject_duplicates: bool = True,
    ) -> tuple[list[IssueCheckpoint], list[int]]:
        """Atomically insert/mark the run record AND all queued PENDING checkpoints in one transaction."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (run_id, started_at, status)
                VALUES (?, ?, 'running')
                ON CONFLICT(run_id) DO UPDATE SET status = 'running'
                """,
                (run_id, utc_now_iso()),
            )
            return self._initialize_queue_conn(
                conn,
                run_id,
                issues,
                reject_duplicates=reject_duplicates,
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

    def list_issue_checkpoints(self, issue_number: int) -> list[IssueCheckpoint]:
        """Return all persisted checkpoints for `issue_number` ordered newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT payload_json FROM issue_checkpoints
                WHERE issue_number = ?
                ORDER BY updated_at DESC, rowid DESC
                """,
                (issue_number,),
            ).fetchall()
            return [IssueCheckpoint.from_dict(json.loads(row["payload_json"])) for row in rows]

    def list_checkpoints(self, run_id: str) -> list[IssueCheckpoint]:
        """List all issue checkpoints for a run in queue order."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT payload_json FROM issue_checkpoints
                WHERE run_id = ?
                ORDER BY queue_position ASC, issue_number ASC
                """,
                (run_id,),
            ).fetchall()
            return [IssueCheckpoint.from_dict(json.loads(row["payload_json"])) for row in rows]

    def list_incomplete_issues(self, run_id: str) -> list[IssueCheckpoint]:
        """List issue checkpoints in resumable (non-terminal) stages."""
        return [
            cp
            for cp in self.list_checkpoints(run_id)
            if cp.stage not in (Stage.DONE, Stage.FAILED)
        ]

    def find_latest_checkpoint_for_issue(
        self,
        issue_number: int,
        *,
        exclude_run_id: str = "",
    ) -> IssueCheckpoint | None:
        """Return the most recently updated checkpoint for `issue_number`, optionally excluding one run."""
        with self._connect() as conn:
            if exclude_run_id:
                row = conn.execute(
                    """
                    SELECT payload_json FROM issue_checkpoints
                    WHERE issue_number = ? AND run_id != ?
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (issue_number, exclude_run_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT payload_json FROM issue_checkpoints
                    WHERE issue_number = ?
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (issue_number,),
                ).fetchone()
            if not row:
                return None
            return IssueCheckpoint.from_dict(json.loads(row["payload_json"]))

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

    def record_exec_bit_approval(
        self, *, issue_number: int, baseline_commit: str, path: str, blob_sha: str, approved_by: str
    ) -> None:
        """Durably record one operator approval for an executable entry (exact match only)."""
        if not re.fullmatch(r"[0-9a-f]{40}", baseline_commit or "") or not re.fullmatch(r"[0-9a-f]{40}", blob_sha or ""):
            raise ValueError("baseline_commit and blob_sha must be 40-character lowercase hex SHA-1 values")
        if not path or path.startswith("/") or "\0" in path:
            raise ValueError("path must be a repository-relative path")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO exec_bit_approvals
                    (issue_number, baseline_commit, path, blob_sha, approved_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (issue_number, baseline_commit, path, blob_sha, approved_by, utc_now_iso()),
            )

    def record_exec_bit_approval_uses(
        self, uses: list[tuple[int, str, str, str]], *, run_id: str, attempt: int
    ) -> None:
        """Durably journal (issue, baseline, path, blob) approvals relied on by one import (U4).

        Each use must match a stored approval exactly; otherwise nothing is written and ValueError
        is raised, so the import is rolled back.
        """
        with self._connect() as conn:
            for issue_number, baseline_commit, path, blob_sha in uses:
                ok = conn.execute(
                    "SELECT 1 FROM exec_bit_approvals WHERE issue_number=? AND baseline_commit=? AND path=? AND blob_sha=?",
                    (issue_number, baseline_commit, path, blob_sha),
                ).fetchone()
                if not ok:
                    raise ValueError(f"no stored approval for {path!r} (issue #{issue_number})")
            conn.executemany(
                """
                INSERT INTO exec_bit_approval_uses
                    (issue_number, baseline_commit, path, blob_sha, run_id, attempt, used_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [(*u, run_id, attempt, utc_now_iso()) for u in uses],
            )

    def list_exec_bit_approval_uses(self, issue_number: int) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT issue_number, baseline_commit, path, blob_sha, run_id, attempt FROM exec_bit_approval_uses "
                "WHERE issue_number = ? ORDER BY id",
                (issue_number,),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_exec_bit_approvals(self, issue_number: int, baseline_commit: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT issue_number, baseline_commit, path, blob_sha FROM exec_bit_approvals
                WHERE issue_number = ? AND baseline_commit = ?
                """,
                (issue_number, baseline_commit),
            ).fetchall()
        return [dict(r) for r in rows]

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

    def _lock_owner_is_stale(self, row: sqlite3.Row, *, now_dt: datetime, ttl_seconds: float) -> bool:
        """Decide conservatively whether an *expired* lock's owner can be recovered.

        * same host, PID dead -> stale
        * same host, PID alive but its start identity differs from the recorded one -> PID reused -> stale
        * same host, PID alive with matching (or unknowable) identity -> owner alive -> NOT stale, unless
          the lock has no recorded identity (legacy row) and its heartbeat is older than 3x TTL
        * other host -> stale only once the heartbeat is older than 3x TTL
        """
        row_pid = int(row["pid"] or 0)
        row_host = str(row["hostname"] or "")
        row_start = str(row["pid_start"] or "")
        heartbeat = _parse_utc(str(row["heartbeat_at"])) or _parse_utc(str(row["expires_at"]))
        grace_elapsed = heartbeat is not None and (now_dt - heartbeat).total_seconds() > 3.0 * max(
            1.0, ttl_seconds
        )
        # A lease past its absolute maximum hold (plus one TTL) is recoverable even if its owner is
        # alive: the owner can no longer renew it (N4), so it is a hung worker, not a publisher.
        hold_until = _parse_utc(str(row["max_hold_until"] or "")) if "max_hold_until" in row.keys() else None
        if hold_until is not None and (now_dt - hold_until).total_seconds() > max(1.0, ttl_seconds):
            return True
        if row_host and row_host != socket.gethostname():
            return grace_elapsed
        if row_pid <= 0 or not _pid_is_alive(row_pid):
            return True
        if row_start:
            current_start = _process_start_identity(row_pid)
            if current_start and current_start != row_start:
                return True
            return False
        return grace_elapsed

    def acquire_publication_lock(
        self,
        issue_number: int,
        *,
        run_id: str,
        worker_id: str,
        ttl_seconds: float = 300.0,
        pid: int | None = None,
        lease_token: str | None = None,
        max_hold_seconds: float = DEFAULT_MAX_LEASE_HOLD_SECONDS,
    ) -> bool:
        """Atomically acquire a per-issue publication lock without holding SQLite open across subprocesses."""
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat(timespec="milliseconds")
        expires_iso = (now_dt + timedelta(seconds=max(0.2, ttl_seconds))).isoformat(timespec="milliseconds")
        owner_pid = os.getpid() if pid is None else int(pid)
        owner_start = _own_start_identity() if owner_pid == os.getpid() else _process_start_identity(owner_pid)
        token = lease_token or uuid.uuid4().hex
        hold_until_iso = (now_dt + timedelta(seconds=max(1.0, max_hold_seconds))).isoformat(timespec="milliseconds")

        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM publication_locks WHERE issue_number = ?",
                (int(issue_number),),
            ).fetchone()
            if row is not None:
                same_owner = str(row["run_id"]) == run_id and str(row["worker_id"]) == worker_id
                exp_dt = _parse_utc(str(row["expires_at"]))
                expired = exp_dt is not None and exp_dt <= now_dt
                # N7: the same (run, worker) may not silently replace its own *live* lease held under
                # a different token (e.g. a second thread/attempt); that would orphan the first holder.
                if same_owner and not expired and str(row["lease_token"] or "") != token:
                    conn.execute("ROLLBACK")
                    return False
                if not same_owner and (
                    not expired or not self._lock_owner_is_stale(row, now_dt=now_dt, ttl_seconds=ttl_seconds)
                ):
                    conn.execute("ROLLBACK")
                    return False
                conn.execute("DELETE FROM publication_locks WHERE issue_number = ?", (int(issue_number),))
            conn.execute(
                """
                INSERT INTO publication_locks (
                    issue_number, run_id, worker_id, pid, acquired_at, heartbeat_at, expires_at,
                    hostname, pid_start, lease_token, max_hold_until
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(issue_number),
                    run_id,
                    worker_id,
                    owner_pid,
                    now_iso,
                    now_iso,
                    expires_iso,
                    socket.gethostname(),
                    owner_start,
                    token,
                    hold_until_iso,
                ),
            )
            conn.execute("COMMIT")
            return True
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def renew_publication_lock(
        self,
        issue_number: int,
        *,
        worker_id: str,
        lease_token: str,
        ttl_seconds: float,
    ) -> bool:
        """Extend the lease only if `(worker_id, lease_token)` still owns it; False means the lease was lost.

        Renewal is refused once the lease's absolute `max_hold_until` has passed (N4), so a worker
        stuck in a hung subprocess cannot keep the lease alive forever through its heartbeat thread.
        """
        now_dt = datetime.now(timezone.utc)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT max_hold_until FROM publication_locks WHERE issue_number = ? AND worker_id = ? AND lease_token = ?",
                (int(issue_number), worker_id, lease_token),
            ).fetchone()
            if row is None:
                return False
            hold_until = _parse_utc(str(row["max_hold_until"] or ""))
            if hold_until is not None and now_dt >= hold_until:
                return False
            new_exp = now_dt + timedelta(seconds=max(0.2, ttl_seconds))
            if hold_until is not None:
                new_exp = min(new_exp, hold_until)
            cur = conn.execute(
                """
                UPDATE publication_locks
                SET heartbeat_at = ?, expires_at = ?
                WHERE issue_number = ? AND worker_id = ? AND lease_token = ?
                """,
                (
                    now_dt.isoformat(timespec="milliseconds"),
                    new_exp.isoformat(timespec="milliseconds"),
                    int(issue_number),
                    worker_id,
                    lease_token,
                ),
            )
            return cur.rowcount == 1

    def release_publication_lock(
        self,
        issue_number: int,
        *,
        run_id: str,
        worker_id: str,
        lease_token: str | None = None,
    ) -> None:
        """Release a publication lock only if still owned by `(run_id, worker_id[, lease_token])`."""
        with self._connect() as conn:
            if lease_token:
                conn.execute(
                    """
                    DELETE FROM publication_locks
                    WHERE issue_number = ? AND run_id = ? AND worker_id = ? AND lease_token = ?
                    """,
                    (int(issue_number), run_id, worker_id, lease_token),
                )
            else:
                conn.execute(
                    """
                    DELETE FROM publication_locks
                    WHERE issue_number = ? AND run_id = ? AND worker_id = ?
                    """,
                    (int(issue_number), run_id, worker_id),
                )

    def publication_lock_remaining_seconds(
        self, issue_number: int, *, worker_id: str, lease_token: str
    ) -> float | None:
        """Seconds left before the lease's absolute `max_hold_until` (None if not owned)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT max_hold_until FROM publication_locks WHERE issue_number = ? AND worker_id = ? AND lease_token = ?",
                (int(issue_number), worker_id, lease_token),
            ).fetchone()
        if row is None:
            return None
        hold_until = _parse_utc(str(row["max_hold_until"] or ""))
        if hold_until is None:
            return float("inf")
        return (hold_until - datetime.now(timezone.utc)).total_seconds()

    def begin_publication_activity(
        self, issue_number: int, *, run_id: str, worker_id: str, lease_token: str
    ) -> None:
        """Claim the durable publication fence for `issue_number` under a held lease (R6).

        Another worker's fence is taken over only if that worker is provably gone (same host and
        its PID is dead or was reused). A live owner - even one whose lease expired because it is
        stuck inside a GitHub call - blocks every other publisher (fail closed, retried later).
        """
        from noxx.publication_errors import PublicationLockError

        now_iso = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            lock = conn.execute(
                "SELECT lease_token FROM publication_locks WHERE issue_number = ? AND worker_id = ?",
                (int(issue_number), worker_id),
            ).fetchone()
            if lock is None or str(lock["lease_token"] or "") != lease_token:
                conn.execute("ROLLBACK")
                raise PublicationLockError(
                    f"Cannot start publication of issue #{issue_number}: the lease is not held by {worker_id!r}."
                )
            row = conn.execute(
                "SELECT * FROM publication_activity WHERE issue_number = ?", (int(issue_number),)
            ).fetchone()
            if row is not None and str(row["lease_token"]) != lease_token:
                owner_pid = int(row["pid"] or 0)
                same_host = str(row["hostname"] or "") == socket.gethostname()
                recorded_start = str(row["pid_start"] or "")
                gone = same_host and (
                    owner_pid <= 0
                    or not _pid_is_alive(owner_pid)
                    or (bool(recorded_start) and _process_start_identity(owner_pid) not in ("", recorded_start))
                )
                if not gone:
                    conn.execute("ROLLBACK")
                    raise PublicationLockError(
                        f"An earlier publication of issue #{issue_number} by run={row['run_id']!r} "
                        f"worker={row['worker_id']!r} (pid {owner_pid}, phase {row['phase']!r}) may still be "
                        "in progress; its lease expiry does not authorize a concurrent publisher. Refusing."
                    )
                conn.execute("DELETE FROM publication_activity WHERE issue_number = ?", (int(issue_number),))
            if row is None or str(row["lease_token"]) != lease_token:
                conn.execute(
                    """
                    INSERT INTO publication_activity (
                        issue_number, run_id, worker_id, lease_token, pid, pid_start, hostname, started_at, phase
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'started')
                    """,
                    (
                        int(issue_number),
                        run_id,
                        worker_id,
                        lease_token,
                        os.getpid(),
                        _own_start_identity(),
                        socket.gethostname(),
                        now_iso,
                    ),
                )
            conn.execute("COMMIT")
        except PublicationLockError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def publication_activity_owned(self, issue_number: int, *, lease_token: str, phase: str = "") -> bool:
        """True iff `lease_token` owns the publication fence; records `phase` when given."""
        with self._connect() as conn:
            if phase:
                cur = conn.execute(
                    "UPDATE publication_activity SET phase = ? WHERE issue_number = ? AND lease_token = ?",
                    (phase, int(issue_number), lease_token),
                )
                return cur.rowcount == 1
            row = conn.execute(
                "SELECT 1 FROM publication_activity WHERE issue_number = ? AND lease_token = ?",
                (int(issue_number), lease_token),
            ).fetchone()
            return row is not None

    def end_publication_activity(self, issue_number: int, *, lease_token: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM publication_activity WHERE issue_number = ? AND lease_token = ?",
                (int(issue_number), lease_token),
            )

    def get_publication_activity(self, issue_number: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM publication_activity WHERE issue_number = ?", (int(issue_number),)
            ).fetchone()
            return dict(row) if row is not None else None

    def get_publication_lock(self, issue_number: int) -> dict[str, Any] | None:
        """Inspect current publication lock metadata for `issue_number`, if any."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM publication_locks WHERE issue_number = ?",
                (int(issue_number),),
            ).fetchone()
            return dict(row) if row is not None else None

    @contextmanager
    def publication_lock(
        self,
        issue_number: int,
        *,
        run_id: str,
        worker_id: str,
        ttl_seconds: float = 300.0,
        wait_seconds: float = 0.0,
        heartbeat: bool = True,
        max_hold_seconds: float = DEFAULT_MAX_LEASE_HOLD_SECONDS,
    ) -> Iterator[PublicationLease]:
        """Hold a per-issue publication lease for preflight->commit->push->PR->journal.

        Waits up to `wait_seconds` for a conflicting live owner, renews the lease from a heartbeat
        thread while held, and releases (token-checked) on success and on exception.
        """
        from noxx.publication_errors import PublicationLockError

        token = uuid.uuid4().hex
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while not self.acquire_publication_lock(
            issue_number,
            run_id=run_id,
            worker_id=worker_id,
            ttl_seconds=ttl_seconds,
            lease_token=token,
            max_hold_seconds=max_hold_seconds,
        ):
            if time.monotonic() >= deadline:
                holder = self.get_publication_lock(issue_number) or {}
                raise PublicationLockError(
                    f"Issue #{issue_number} publication lock is currently held by "
                    f"run={holder.get('run_id')!r} worker={holder.get('worker_id')!r} "
                    f"(expires_at={holder.get('expires_at')!r})."
                )
            time.sleep(min(0.25, max(0.02, deadline - time.monotonic())))
        try:
            self.begin_publication_activity(issue_number, run_id=run_id, worker_id=worker_id, lease_token=token)
        except BaseException:
            self.release_publication_lock(issue_number, run_id=run_id, worker_id=worker_id, lease_token=token)
            raise
        lease = PublicationLease(
            self,
            issue_number=issue_number,
            run_id=run_id,
            worker_id=worker_id,
            lease_token=token,
            ttl_seconds=ttl_seconds,
        )
        if heartbeat:
            lease.start_heartbeat()
        try:
            yield lease
        finally:
            lease.stop_heartbeat()
            # Normal and exceptional exits end the publication; only a crash or hang leaves the
            # fence behind (which is exactly when no other worker may proceed).
            self.end_publication_activity(issue_number, lease_token=token)
            self.release_publication_lock(
                issue_number,
                run_id=run_id,
                worker_id=worker_id,
                lease_token=token,
            )
