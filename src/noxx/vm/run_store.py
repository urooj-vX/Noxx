"""Phase 7: durable, tamper-evident per-run state for the Omega-orchestrated VM pipeline.

Omega owns workflow execution and its own checkpoints (and may re-execute a step after an interruption).
This store makes every Noxx stage safe to re-execute:

* `spec.json` is pinned at preparation (sha256 in `spec.sha256`, created exclusively); every stage refuses a
  spec that no longer matches, so a resumed run cannot be given a different repository, issue, reproducer,
  baseline, provider or budget.
* A completed stage writes exactly one record `stages/<stage>.json`, created exclusively (O_EXCL), never
  overwritten. Each record carries `run_id`, `issue`, `baseline`, the spec hash, the previous stage
  record's hash (a chain) and its own `record_sha256` over the canonical JSON. A re-executed stage returns
  the stored record without repeating work. A record that fails any check is corruption: fail closed.
* Repair attempts write an intent record BEFORE the provider can be contacted and a result record after.
  An attempt with an intent but no result has an uncertain outcome (the process died): it is never replayed
  without an explicit, recorded authorization.
* `budget.json` is the run's persistent provider request budget. The provider broker reserves from it
  BEFORE each upstream request (flock + fsync), so the count survives SIGKILL and spans attempts.
* `stage.lock` (flock) serializes stage executions of one run: a duplicate concurrent execution is refused.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import stat
import time
from pathlib import Path
from typing import Any, Iterator

STAGES = ("triage", "reproduce", "repair", "verify")
_PREV = {"triage": None, "reproduce": "triage", "repair": "reproduce", "verify": "repair"}
MAX_RECORD_BYTES = 8 * 1024 * 1024


class StoreError(RuntimeError):
    """Base class; `kind` is the stage-protocol failure kind."""
    kind = "checkpoint_corrupt"


class StoreCorrupt(StoreError):
    kind = "checkpoint_corrupt"


class StageBusy(StoreError):
    kind = "stage_busy"


class BudgetExhausted(StoreError):
    kind = "request_budget_exhausted"


class ReplayNotAuthorized(StoreError):
    kind = "replay_requires_authorization"


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _fsync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_exclusive(path: Path, data: bytes) -> None:
    """Atomically create `path` with `data`; FileExistsError if it already exists (never overwrites)."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(tmp, path)  # fails with FileExistsError if another writer won
    finally:
        os.unlink(tmp)
    _fsync_dir(path.parent)


def _read_regular(path: Path, limit: int = MAX_RECORD_BYTES) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise StoreCorrupt(f"{path.name}: not an owner-only regular file")
        if st.st_size > limit:
            raise StoreCorrupt(f"{path.name}: too large")
        return os.read(fd, limit + 1)
    finally:
        os.close(fd)


def seal(record: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in record.items() if k != "record_sha256"}
    return {**body, "record_sha256": sha256(canonical(body))}


class RunStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    # -- layout ---------------------------------------------------------------------------------------------
    @property
    def stages(self) -> Path:
        return self.root / "stages"

    @property
    def attempts(self) -> Path:
        return self.root / "attempts"

    def _check_dir(self, d: Path) -> None:
        st = os.lstat(d)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise StoreCorrupt(f"{d.name}: state directory must be an owner-only (0700) directory")

    @classmethod
    def create(cls, root: Path, spec: dict[str, Any]) -> "RunStore":
        root = Path(root)
        root.mkdir(mode=0o700, parents=False, exist_ok=False)
        os.chmod(root, 0o700)
        for sub in ("stages", "attempts"):
            (root / sub).mkdir(mode=0o700)
        s = cls(root)
        data = canonical(spec)
        _write_exclusive(root / "spec.json", data)
        _write_exclusive(root / "spec.sha256", sha256(data).encode())
        _write_exclusive(root / "budget.json", canonical({"run_id": spec["run_id"], "max_requests":
                                                          int(spec["budget"]["max_requests"]), "used": 0}))
        return s

    def spec(self) -> tuple[dict[str, Any], str]:
        for d in (self.root, self.stages, self.attempts):
            self._check_dir(d)
        data = _read_regular(self.root / "spec.json")
        pinned = _read_regular(self.root / "spec.sha256", 64).decode()
        if sha256(data) != pinned:
            raise StoreCorrupt("run spec does not match its pinned hash")
        try:
            spec = json.loads(data)
        except ValueError:
            raise StoreCorrupt("run spec is not JSON") from None
        return spec, pinned

    # -- stage records --------------------------------------------------------------------------------------
    def load(self, stage: str) -> dict[str, Any] | None:
        """The verified record of a completed stage, or None. Any inconsistency raises StoreCorrupt."""
        if stage not in STAGES:
            raise ValueError(stage)
        p = self.stages / f"{stage}.json"
        if not os.path.lexists(p):
            return None
        try:
            rec = json.loads(_read_regular(p))
        except ValueError:
            raise StoreCorrupt(f"{stage} record is not JSON") from None
        if not isinstance(rec, dict) or seal(rec) != rec:
            raise StoreCorrupt(f"{stage} record hash mismatch")
        spec, spec_sha = self.spec()
        if (rec.get("stage"), rec.get("run_id"), rec.get("issue"), rec.get("baseline"), rec.get("spec_sha256")) != (
                stage, spec["run_id"], spec["issue"]["id"], spec["baseline"], spec_sha):
            raise StoreCorrupt(f"{stage} record is bound to a different run, issue, baseline or spec")
        prev = _PREV[stage]
        if prev is not None:
            prec = self.load(prev)
            if prec is None or rec.get("prev_record_sha256") != prec["record_sha256"]:
                raise StoreCorrupt(f"{stage} record does not chain to the {prev} record")
        elif rec.get("prev_record_sha256") is not None:
            raise StoreCorrupt("triage record must not have a predecessor")
        return rec

    def commit(self, stage: str, outputs: dict[str, Any], provenance: dict[str, Any]) -> dict[str, Any]:
        """Write the one record of a completed stage. A second commit of the same stage is refused."""
        spec, spec_sha = self.spec()
        prev = _PREV[stage]
        prec = self.load(prev) if prev else None
        if prev and prec is None:
            raise StoreCorrupt(f"cannot complete {stage} before {prev}")
        rec = seal({"v": 1, "stage": stage, "run_id": spec["run_id"], "issue": spec["issue"]["id"],
                    "baseline": spec["baseline"], "spec_sha256": spec_sha,
                    "prev_record_sha256": prec["record_sha256"] if prec else None,
                    "completed_at": round(time.time(), 3), "outputs": outputs, "provenance": provenance})
        try:
            _write_exclusive(self.stages / f"{stage}.json", canonical(rec))
        except FileExistsError:
            raise StoreCorrupt(f"{stage} was already completed by another execution") from None
        return rec

    @contextlib.contextmanager
    def stage_lock(self) -> Iterator[None]:
        fd = os.open(self.root / "stage.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StageBusy("another execution of this run holds the stage lock") from None
            yield
        finally:
            os.close(fd)

    # -- persistent provider request budget -----------------------------------------------------------------
    def _budget_rw(self, fn) -> dict[str, Any]:
        p = self.root / "budget.json"
        fd = os.open(p, os.O_RDWR | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise StoreCorrupt("budget file is not an owner-only regular file")
            try:
                rec = json.loads(os.pread(fd, 4096, 0))
                used, mx = int(rec["used"]), int(rec["max_requests"])
            except (ValueError, KeyError, TypeError):
                raise StoreCorrupt("budget file is corrupt") from None
            if used < 0 or mx < 0:
                raise StoreCorrupt("budget file is corrupt")
            new = fn(rec)
            if new is not None:
                data = canonical(new)
                os.ftruncate(fd, 0)
                os.pwrite(fd, data, 0)
                os.fsync(fd)
                return new
            return rec
        finally:
            os.close(fd)

    def budget(self) -> dict[str, Any]:
        return self._budget_rw(lambda r: None)

    def reserve_request(self) -> int:
        """Count one upstream request BEFORE it is sent; refuse past the run's budget."""
        def f(r):
            if r["used"] >= r["max_requests"]:
                raise BudgetExhausted("run request budget exhausted (persistent across attempts)")
            return {**r, "used": r["used"] + 1}
        return self._budget_rw(f)["used"]

    # -- repair attempts ------------------------------------------------------------------------------------
    def _attempt_files(self) -> dict[int, dict[str, Path]]:
        out: dict[int, dict[str, Path]] = {}
        for p in self.attempts.iterdir():
            name = p.name
            if name.startswith("."):
                continue
            num, _, kind = name.partition(".")
            if not num.isdigit() or kind not in ("started.json", "finished.json", "replay-authorized.json"):
                raise StoreCorrupt(f"unexpected file in attempts/: {name[:60]}")
            out.setdefault(int(num), {})[kind.split(".")[0]] = p
        return out

    def _read_sealed(self, p: Path) -> dict[str, Any]:
        try:
            rec = json.loads(_read_regular(p))
        except ValueError:
            raise StoreCorrupt(f"{p.name} is not JSON") from None
        if not isinstance(rec, dict) or seal(rec) != rec:
            raise StoreCorrupt(f"{p.name} hash mismatch")
        return rec

    def attempt_history(self) -> list[dict[str, Any]]:
        hist = []
        for n, files in sorted(self._attempt_files().items()):
            if "started" not in files:
                raise StoreCorrupt(f"attempt {n} has no intent record")
            h = {"attempt": n, "started": self._read_sealed(files["started"])}
            if "finished" in files:
                h["finished"] = self._read_sealed(files["finished"])
            if "replay-authorized" in files:
                h["replay_authorized"] = self._read_sealed(files["replay-authorized"])
            hist.append(h)
        return hist

    def begin_attempt(self, max_attempts: int) -> int:
        """Record the intent of a new repair attempt. Rules:
        * an attempt with an intent but no result is UNCERTAIN (the process died mid-attempt): no new attempt
          until it is explicitly authorized for replay;
        * an attempt that ended without a candidate (interrupted, rate-limited, budget, ...) after sending at
          least one provider request also needs an authorization: provider requests are never repeated silently;
        * an attempt that sent no request does not count; `max_attempts` bounds the others (+ authorizations);
        * a 'completed' attempt means the repair stage record exists; seeing one here is corruption."""
        hist = self.attempt_history()
        counted = 0
        for h in hist:
            fin = h.get("finished")
            if fin is not None and fin.get("status") == "completed":
                raise StoreCorrupt(f"repair attempt {h['attempt']} completed but the repair stage record is missing")
            spent = fin is None or int(fin.get("requests_sent", 1)) > 0
            counted += 1 if spent else 0
            if spent and "replay_authorized" not in h:
                state = "has an uncertain outcome (no result recorded)" if fin is None else \
                    f"ended '{fin.get('status')}' after {fin.get('requests_sent')} provider request(s)"
                raise ReplayNotAuthorized(
                    f"repair attempt {h['attempt']} {state}; replaying needs explicit authorization "
                    f"(python -m noxx.vm.stage_cli authorize-replay --attempt {h['attempt']})")
        authorized = sum(1 for h in hist if "replay_authorized" in h)
        if counted >= max_attempts + authorized:
            raise ReplayNotAuthorized("no repair attempts left for this run")
        n = len(hist) + 1
        _write_exclusive(self.attempts / f"{n}.started.json", canonical(seal(
            {"attempt": n, "pid": os.getpid(), "started_at": round(time.time(), 3),
             "budget_used_before": self.budget()["used"]})))
        return n

    def finish_attempt(self, n: int, status: str, requests_sent: int, detail: dict[str, Any]) -> None:
        _write_exclusive(self.attempts / f"{n}.finished.json", canonical(seal(
            {"attempt": n, "status": status, "requests_sent": int(requests_sent),
             "finished_at": round(time.time(), 3), "detail": detail})))

    def authorize_replay(self, n: int, who: str, reason: str) -> dict[str, Any]:
        hist = {h["attempt"]: h for h in self.attempt_history()}
        if n not in hist:
            raise StoreCorrupt(f"no repair attempt {n}")
        h = hist[n]
        if "replay_authorized" in h:
            return h["replay_authorized"]
        fin = h.get("finished")
        if fin is not None and fin.get("status") == "completed":
            raise StoreCorrupt(f"attempt {n} completed; nothing to replay")
        rec = seal({"attempt": n, "authorized_by": who[:80], "reason": reason[:300],
                    "authorized_at": round(time.time(), 3), "budget_at_authorization": self.budget()})
        _write_exclusive(self.attempts / f"{n}.replay-authorized.json", canonical(rec))
        return rec
