"""Development-only end-to-end issue pipeline on disposable guests with the MOCK LLM broker.

Stages (each recorded as a transition; every VM run is a fresh guest that is torn down afterwards):
  intake -> baseline_reproduction -> repair_proposal -> candidate_construction
         -> candidate_reproduction -> verification -> outcome

Authority: the outcome is decided ONLY by host-side checks on host-built Git objects and guest exit codes
of the immutable reproducer and the test command. The adapter's `claims` (and anything else the mock
model says about success) are recorded but never consulted. The reproducer and protected oracle paths
may not be changed by a proposal; the candidate reproducer must be byte-identical to the baseline blob,
and every guest input must equal the blob of the commit under test.
"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import time
from pathlib import Path
from typing import Any

from ..git_ops import GIT_MODE_FILE, _cat_blobs, _ls_tree_full, build_candidate_commit
from ..path_policy import ImportRejected, check_path
from .backend import job_files_from_commit
from .llm_broker import MockLlmService
from .supervisor import GuestJob, GuestStep, VmError, VmSupervisor

OUTCOMES = ("FIXED_VERIFIED", "NOT_REPRODUCED", "REPAIR_REJECTED", "REPAIR_FAILED", "VERIFICATION_FAILED")
MAX_PROPOSAL_BYTES = 1024 * 1024


@dataclasses.dataclass(frozen=True)
class Issue:
    id: int
    title: str
    body: str
    reproducer: str  # path in the baseline tree; immutable for the whole pipeline
    tests: tuple[str, ...] = ("python3", "-I", "-B", "run_tests.py")
    protected: tuple[str, ...] = ("tests/",)  # oracle paths a proposal may not touch


@dataclasses.dataclass
class PipelineResult:
    issue: int
    outcome: str
    reason: str
    transitions: list[dict[str, Any]]
    candidate: str | None
    vm_runs: list[str]


def _blob_sha(repo: Path, rev: str, path: str) -> str:
    entries = _ls_tree_full(repo, rev)
    return entries[path][1]


def _hash_step() -> GuestStep:
    code = ("import hashlib, json, os\nout = {}\nfor r, d, f in os.walk('.'):\n    for n in f:\n"
            "        p = os.path.relpath(os.path.join(r, n), '.')\n"
            "        out[p] = hashlib.sha256(open(p, 'rb').read()).hexdigest()\nprint(json.dumps(out))")
    return GuestStep("input_hashes", ["python3", "-I", "-B", "-c", code], timeout=60)


def _repro_step(issue: Issue) -> GuestStep:
    code = ("import runpy, sys; sys.path.insert(0, '.'); "
            f"runpy.run_path({issue.reproducer!r}, run_name='__main__')")
    return GuestStep("reproducer", ["python3", "-I", "-B", "-c", code], timeout=60)


class MockPipeline:
    def __init__(self, repo: Path, supervisor: VmSupervisor, llm: MockLlmService, ledger: Path) -> None:
        self.repo, self.sup, self.llm, self.ledger = repo, supervisor, llm, ledger

    def _vm(self, rev: str, steps: list[GuestStep], *, llm: bool = False, files: dict | None = None):
        files = files if files is not None else job_files_from_commit(self.repo, rev)
        digests = {p: hashlib.sha256(d).hexdigest() for p, (_m, d) in files.items()}
        rec = self.sup.run(GuestJob(files, steps), llm=self.llm if llm else None, max_seconds=120)
        if (self.sup.runs / rec.run_id).exists():
            raise VmError("run directory survived teardown")
        return rec, digests

    def run_issue(self, issue: Issue, base: str) -> PipelineResult:
        t: list[dict[str, Any]] = []
        runs: list[str] = []

        def step(stage: str, status: str, **ev: Any) -> None:
            t.append({"stage": stage, "status": status, "t": round(time.time(), 3), **ev})

        def finish(outcome: str, reason: str, candidate: str | None = None) -> PipelineResult:
            step("outcome", outcome, reason=reason)
            res = PipelineResult(issue.id, outcome, reason, t, candidate, runs)
            self.ledger.parent.mkdir(parents=True, exist_ok=True)
            with open(self.ledger, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(dataclasses.asdict(res), sort_keys=True) + "\n")
            return res

        # 1. intake
        base_entries = _ls_tree_full(self.repo, base)
        if issue.reproducer not in base_entries:
            step("intake", "rejected", reason="reproducer not in baseline")
            return finish("NOT_REPRODUCED", "reproducer missing from the baseline tree")
        repro_blob = base_entries[issue.reproducer][1]
        step("intake", "accepted", baseline=base, reproducer=issue.reproducer, reproducer_blob=repro_blob)

        # 2. baseline reproduction (fresh guest)
        rec, _ = self._vm(base, [_repro_step(issue)])
        runs.append(rec.run_id)
        rc = rec.results[0].rc
        step("baseline_reproduction", "reproduced" if rc != 0 else "not_reproduced", rc=rc, vm_run=rec.run_id)
        if rc == 0:
            return finish("NOT_REPRODUCED", "the reproducer passes on the baseline")

        # 3. repair proposal (fresh guest + mock LLM broker; adapter runs as guest uid 1000)
        issue_arg = json.dumps({"id": issue.id, "title": issue.title, "body": issue.body})
        try:
            rec, _ = self._vm(base, [GuestStep("repair", ["python3", "-I", "-B", "/noxx/llm_adapter.py", issue_arg],
                                               timeout=90, llm=True)], llm=True)
        except VmError as e:
            step("repair_proposal", "failed", error=str(e)[:300])
            return finish("REPAIR_FAILED", f"repair VM failed closed: {e}"[:300])
        runs.append(rec.run_id)
        out = rec.results[0]
        if out.rc != 0 or len(out.stdout) > MAX_PROPOSAL_BYTES:
            step("repair_proposal", "failed", rc=out.rc, llm=rec.llm)
            return finish("REPAIR_FAILED", f"adapter exited {out.rc}")
        try:
            report = json.loads(out.stdout)
            changed = {str(p): base64.b64decode(b, validate=True) for p, b in report["changed"].items()}
        except (ValueError, KeyError, TypeError, AttributeError):
            step("repair_proposal", "failed", reason="malformed adapter report")
            return finish("REPAIR_FAILED", "malformed adapter report")
        step("repair_proposal", "proposed", changed=sorted(changed), llm=rec.llm,
             claims_ignored=report.get("claims", {}), vm_run=rec.run_id)
        if not changed:
            return finish("REPAIR_FAILED", "the proposal changes nothing")

        # 4. candidate construction (host side, Git objects only)
        for path in changed:
            try:
                check_path(path, base_entries)
            except ImportRejected as e:
                step("candidate_construction", "rejected", path=path, reason=str(e)[:200])
                return finish("REPAIR_REJECTED", f"path policy: {e}"[:300])
            if path == issue.reproducer or path.startswith(issue.protected):
                step("candidate_construction", "rejected", path=path, reason="modifies the reproducer or oracle")
                return finish("REPAIR_REJECTED", f"proposal modifies protected path {path!r}")
            if path not in base_entries:
                step("candidate_construction", "rejected", path=path, reason="new files are not allowed in mock mode")
                return finish("REPAIR_REJECTED", f"proposal adds a new file {path!r}")
        cand = build_candidate_commit(self.repo, base, {p: (GIT_MODE_FILE, d) for p, d in changed.items()},
                                      message=f"noxx mock candidate for issue {issue.id}")
        cand_entries = _ls_tree_full(self.repo, cand)
        if cand_entries[issue.reproducer][1] != repro_blob:
            step("candidate_construction", "rejected", reason="reproducer blob changed")
            return finish("REPAIR_REJECTED", "candidate reproducer differs from the baseline blob")
        step("candidate_construction", "built", candidate=cand, reproducer_blob_unchanged=True)

        # 5 + 6. candidate reproduction and verification (fresh guest, inputs = blobs of C)
        files = job_files_from_commit(self.repo, cand)
        rec, _ = self._vm(cand, [_hash_step(), _repro_step(issue), GuestStep("tests", list(issue.tests), timeout=90)],
                          files=files)
        runs.append(rec.run_id)
        seen = json.loads(rec.results[0].stdout)  # what the guest actually received, hashed inside the guest
        blobs = _cat_blobs(self.repo, [sha for _m, sha in cand_entries.values()])
        want = {p: hashlib.sha256(blobs[sha]).hexdigest() for p, (_m, sha) in cand_entries.items()}
        mism = sorted(set(want.items()) ^ set(seen.items()))
        r_rc, t_rc = rec.results[1].rc, rec.results[2].rc
        step("candidate_reproduction", "passes" if r_rc == 0 else "still_fails", rc=r_rc, vm_run=rec.run_id,
             guest_observed_input_mismatches=mism, reproducer_sha256=seen.get(issue.reproducer))
        step("verification", "passed" if (r_rc == 0 and t_rc == 0 and not mism) else "failed", tests_rc=t_rc)
        if mism:
            return finish("VERIFICATION_FAILED", "guest inputs differ from the candidate blobs", cand)
        if r_rc != 0:
            return finish("VERIFICATION_FAILED", "the immutable reproducer still fails on the candidate", cand)
        if t_rc != 0:
            return finish("VERIFICATION_FAILED", "the test suite fails on the candidate", cand)
        return finish("FIXED_VERIFIED", "reproducer and tests pass on the candidate in a fresh guest", cand)
