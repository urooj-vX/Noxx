"""Phase 7: Omega stage runner for the disposable-VM pipeline.

Invoked by the Omega workflow `noxxVmIssuePipeline` (omega/src/workflow.ts) as
    python -m noxx.vm.stage_cli --stage triage|reproduce|repair|verify      (payload JSON on stdin)
and by operators as
    python -m noxx.vm.stage_cli prepare ...        create a run (state dir + pinned spec + budget)
    python -m noxx.vm.stage_cli authorize-replay   record explicit authorization to replay an interrupted repair
    python -m noxx.vm.stage_cli status|report      read the durable state (deterministic, no VM, no network)

Four roles, no more: triage (deterministic intake), reproduce (guest-v4), repair (REAL Tirion in guest-v5
through the provider broker), verify (fresh guest-v4). Reports are produced by deterministic code.

Every stage is idempotent over the durable RunStore: a completed stage returns its sealed record without
repeating any VM run or provider request, so Omega may re-execute a step after an interruption safely.

Stage protocol (shared with omega/src/workflow.ts): success = one JSON object on stdout, exit 0. Failure =
an authenticated line `__NOXX_STAGE_ERROR_V1__={...,"token":<NOXX_STAGE_PROTOCOL_TOKEN>}` on stderr and exit
5; the workflow treats exit 5 as non-retryable. VM steps are configured with maxAttempts 1, so Omega
never retries a stage on its own; a stage that spends nothing (VM start) retries once internally.
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .mock_pipeline import Issue
from .run_store import RunStore, StoreError, canonical, sha256
from .supervisor import VmBackendUnavailable, VmError, VmSupervisor, load_pins

PROTOCOL_PREFIX = "__NOXX_STAGE_ERROR_V1__="
NONRETRYABLE_EXIT = 5
SONAR_INCOMPLETE = {"status": "INCOMPLETE",
                    "reason": "no SonarQube Quality Gate result is bound to this exact candidate revision"}
# provider broker violation code -> stage failure kind
VIOLATION_KIND = {
    "upstream_rate_limited": "provider_rate_limited",
    "request_budget_exhausted": "request_budget_exhausted",
    "run_request_budget_exhausted": "request_budget_exhausted",
    "daily_quota_exhausted": "request_budget_exhausted",
    "input_token_budget_exhausted": "token_budget_exhausted",
    "output_token_budget_exhausted": "token_budget_exhausted",
    "upstream_auth_failed": "provider_auth_failed",
    "nonzero_reported_cost": "provider_cost_violation",
    "served_model_mismatch": "provider_model_mismatch",
    "run_time_exhausted": "stage_timeout",
}


class StageFailure(Exception):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class Cancelled(StageFailure):
    def __init__(self, why: str) -> None:
        super().__init__("cancelled", why)


# ---- cancellation -------------------------------------------------------------------------------------------
class _Cancel:
    """SIGTERM/SIGINT/SIGHUP or parent death -> set the supervisors' cancel events (the supervise loop then
    cancels the provider broker and tears the VM down) and stop at the next stage checkpoint."""

    def __init__(self) -> None:
        self.reason: str | None = None
        self.supervisors: list[VmSupervisor] = []
        self._ppid = os.getppid()

    def install(self) -> None:
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, self._on_signal)
        threading.Thread(target=self._watch_parent, daemon=True).start()

    def _on_signal(self, signum, _frame) -> None:
        self.trip(f"signal {signal.Signals(signum).name}")

    def _watch_parent(self) -> None:
        while self.reason is None:
            if os.getppid() != self._ppid:
                os.kill(os.getpid(), signal.SIGTERM)  # the orchestrator died: do not outlive it
                return
            time.sleep(0.5)

    def trip(self, why: str) -> None:
        if self.reason is None:
            self.reason = why
        for s in self.supervisors:
            s.cancel.set()

    def check(self) -> None:
        if self.reason is not None:
            raise Cancelled(f"stage cancelled ({self.reason})")


CANCEL = _Cancel()


# ---- run spec -----------------------------------------------------------------------------------------------
def issue_of(spec: dict[str, Any]) -> Issue:
    i = spec["issue"]
    return Issue(int(i["id"]), str(i["title"]), str(i["body"]), str(i["reproducer"]),
                 tuple(i.get("tests") or ("python3", "-I", "-B", "run_tests.py")), tuple(i.get("protected") or ("tests/",)))


def load_run(payload: dict[str, Any]) -> tuple[RunStore, dict[str, Any], str]:
    cfg = Path(str(payload.get("configPath", "")))
    if cfg.name != "spec.json" or not cfg.is_absolute():
        raise StageFailure("spec_invalid", "configPath must be the absolute path of a run's spec.json")
    store = RunStore(cfg.parent)
    spec, spec_sha = store.spec()
    if payload.get("runId") != spec["run_id"] or payload.get("issueNumber") != spec["issue"]["id"]:
        raise StageFailure("spec_invalid", "workflow input does not match the pinned run spec (runId/issueNumber)")
    return store, spec, spec_sha


def _supervisors(spec: dict[str, Any]) -> tuple[VmSupervisor, VmSupervisor]:
    vm_dir = Path(spec["vm_dir"]) if spec.get("vm_dir") else None
    kw = {"vm_dir": vm_dir} if vm_dir else {}
    rsup, vsup = VmSupervisor(pins=load_pins("tirion"), **kw), VmSupervisor(**kw)
    CANCEL.supervisors[:] = [rsup, vsup]
    return rsup, vsup


REAL_PROVIDER_MODES = ("openrouter", "gemini")


def _provider(spec: dict[str, Any], store: RunStore):
    from .provider_broker import Budget, ProviderService, gemini_free, openrouter_free
    p, b = spec["provider"], spec["budget"]
    # Seconds between requests. Gemini's free tier allows 5 requests and 250K tokens a minute, and every turn
    # re-sends the whole conversation, so Gemini defaults to 3 requests a minute.
    default_interval = 20.0 if p["mode"] == "gemini" else Budget.min_interval
    budget = Budget(max_requests=int(b["max_requests"]), max_input_tokens=int(b.get("max_input_tokens", 400_000)),
                    max_output_tokens=int(b.get("max_output_tokens", 80_000)),
                    max_seconds=float(spec.get("repair_seconds", 1200)),
                    min_interval=float(p.get("min_interval_seconds", default_interval)))
    if p["mode"] == "fixture":
        from .provider_fixture import FixtureUpstream
        svc = ProviderService(openrouter_free(p["model"], None), budget,
                              upstream=FixtureUpstream(p["fixture"], p["model"], delay=float(p.get("delay_seconds", 0))),
                              mode="fake", quota=None, key_loader=lambda: "fixture-no-credential")
    elif p["mode"] == "openrouter":
        svc = ProviderService.real(openrouter_free(p["model"], Path(p["key_file"]).expanduser()), budget,
                                   quota_file=Path(p["quota_file"]).expanduser(), daily_limit=int(p.get("daily_limit", 45)))
    elif p["mode"] == "gemini":
        if p.get("free_tier_no_billing_confirmed") is not True:
            raise StageFailure("spec_invalid", "gemini mode needs provider.free_tier_no_billing_confirmed=true "
                                               "(the operator confirms the key's project has no billing linked)")
        svc = ProviderService.real(gemini_free(p["model"], Path(p["key_file"]).expanduser()), budget,
                                   quota_file=Path(p["quota_file"]).expanduser(), daily_limit=int(p.get("daily_limit", 20)))
    else:  # no silent fallback
        raise StageFailure("spec_invalid", f"unknown provider mode {p['mode']!r}")
    svc.run_budget = store.reserve_request
    return svc


def _pipeline(spec: dict[str, Any], store: RunStore, *, provider: bool):
    from .tirion_pipeline import TirionPipeline
    try:
        rsup, vsup = _supervisors(spec)
    except VmBackendUnavailable as e:   # missing/mismatched image, launcher or pins: nothing was spent
        raise StageFailure("vm_start_failed", str(e)[:300]) from None
    for s in (rsup, vsup):          # a VM left by a killed earlier execution is stopped first (pid+start time)
        try:
            s.recover()
        except VmError as e:
            raise StageFailure("vm_recovery_failed", str(e)[:300]) from None
    svc = _provider(spec, store) if provider else None
    pipe = TirionPipeline(Path(spec["repo"]), repair_supervisor=rsup, verify_supervisor=vsup, provider=svc,  # type: ignore[arg-type]
                          model=spec["provider"].get("model", ""), ledger=store.root / "pipeline-ledger.jsonl",
                          repair_seconds=int(spec.get("repair_seconds", 1200)))
    return pipe, rsup, vsup


def _vm_provenance(*sups: VmSupervisor) -> dict[str, Any]:
    out = {}
    for s in sups:
        p = s.pins
        out[p.get("image", "?")] = {k: p.get(k) for k in ("kernel_sha256", "initramfs_sha256", "launcher_sha256",
                                                          "tirion_executable_sha256", "tirion_release") if p.get(k)}
    return out


def _code_provenance() -> dict[str, str]:
    here = Path(__file__).resolve().parent
    return {n: hashlib.sha256((here / n).read_bytes()).hexdigest()
            for n in ("stage_cli.py", "run_store.py", "tirion_pipeline.py", "provider_broker.py", "supervisor.py",
                      "provider_fixture.py")}


def _vm_retry_once(fn):
    """VM start failures spend nothing: retry once; anything else propagates."""
    for attempt in (1, 2):
        CANCEL.check()
        try:
            return fn()
        except VmBackendUnavailable as e:
            raise StageFailure("vm_start_failed", str(e)[:300]) from None
        except VmError as e:
            msg = str(e)
            if "cancelled" in msg:
                raise Cancelled(msg[:200]) from None
            if "did not become ready" in msg and attempt == 1:
                continue
            kind = ("vm_start_failed" if "did not become ready" in msg else
                    "stage_timeout" if "wall-clock" in msg else "vm_failed")
            raise StageFailure(kind, msg[:300]) from None
    raise AssertionError("unreachable")


# ---- stages -------------------------------------------------------------------------------------------------
def stage_triage(store: RunStore, spec: dict[str, Any], spec_sha: str) -> dict[str, Any]:
    pipe, _r, _v = _pipeline(spec, store, provider=False)
    it = pipe.intake(issue_of(spec), spec["baseline"])
    out = {"actionable": bool(it["accepted"]), **it}
    return store.commit("triage", out, {"deterministic": True, "spec_sha256": spec_sha})["outputs"]


def stage_reproduce(store: RunStore, spec: dict[str, Any], spec_sha: str) -> dict[str, Any]:
    tri = store.load("triage")
    if tri is None or not tri["outputs"]["actionable"]:
        raise StageFailure("stage_order", "reproduce needs an actionable triage record")
    pipe, rsup, vsup = _pipeline(spec, store, provider=False)
    issue = issue_of(spec)
    rp = _vm_retry_once(lambda: pipe.reproduce(issue, spec["baseline"], tri["outputs"]["reproducer_sha256"]))
    if not rp["reproducer_matches"]:
        raise StageFailure("reproducer_mismatch", "the guest received a different reproducer than the triaged blob")
    out = {**rp, "reproducer_sha256": tri["outputs"]["reproducer_sha256"], **baseline_failure_reason(rp, issue_spec(spec))}
    # A baseline "failure" only counts when it fails for the expected reason (an assertion or a behavioural
    # exception, plus the issue's `expected_failure` text when given) -- never a syntax, import or harness error.
    out["baseline_failed"] = bool(rp["baseline_failed"] and out["failure_is_expected"])
    rec = store.commit("reproduce", out, {"vm": _vm_provenance(vsup), "vm_runs": [rp["vm_run"]]})
    if not out["baseline_failed"]:
        write_report(store)
    return rec["outputs"]


def issue_spec(spec: dict[str, Any]) -> dict[str, Any]:
    return spec.get("issue") or {}


def baseline_failure_reason(rp: dict[str, Any], issue: dict[str, Any]) -> dict[str, Any]:
    """Classify the baseline reproducer failure with the same rules as the legacy reproduce role."""
    from ..roles.reproduce import classify_reproducer_execution
    from ..sandbox import SandboxResult
    tail = rp.get("output_tail") or ""
    failed, status, category = classify_reproducer_execution(
        SandboxResult(command=["reproducer"], returncode=int(rp["rc"]), stdout="", stderr=tail), is_pytest=False)
    expected = issue.get("expected_failure") or ""
    text_ok = (not expected) or expected in tail
    return {"failure_category": category, "reproduction_status": status, "expected_failure": expected or None,
            "expected_failure_matched": text_ok if expected else None,
            "failure_is_expected": bool(failed and text_ok)}


def stage_repair(store: RunStore, spec: dict[str, Any], spec_sha: str) -> dict[str, Any]:
    rep = store.load("reproduce")
    if rep is None or not rep["outputs"]["baseline_failed"]:
        raise StageFailure("stage_order", "repair needs a reproduce record in which the baseline failed")
    if spec["provider"]["mode"] == "disabled":   # explicit: no model configured; never a silent mock
        raise StageFailure("provider_unavailable", "no inference provider is configured for this run (provider.mode = disabled)")
    tri = store.load("triage")
    pipe, rsup, vsup = _pipeline(spec, store, provider=True)
    issue = issue_of(spec)
    CANCEL.check()
    n = store.begin_attempt(int(spec.get("max_repair_attempts", 1)))  # intent BEFORE any provider contact
    used_before = store.budget()["used"]
    r: dict[str, Any] = {}
    try:
        r = pipe.repair(issue, spec["baseline"])
    finally:
        sent = store.budget()["used"] - used_before
        if CANCEL.reason is not None or "cancelled" in str(r.get("error", "")):
            store.finish_attempt(n, "interrupted", sent, {"reason": CANCEL.reason or r.get("error"),
                                                          "provider": r.get("provider", {})})
    if CANCEL.reason is not None or "cancelled" in str(r.get("error", "")):
        raise Cancelled(f"repair attempt {n} cancelled ({CANCEL.reason or r.get('error')})")
    prov = {k: v for k, v in (r.get("provider") or {}).items()}
    if r["status"] == "failed":
        violation = prov.get("violation") or ""
        kind = VIOLATION_KIND.get(violation)
        if kind is None:
            err = r.get("error", "")
            kind = ("vm_start_failed" if "did not become ready" in err or r.get("error_type") == "VmBackendUnavailable"
                    else "provider_unavailable" if "provider not ready" in err
                    else "stage_timeout" if "wall-clock" in err else "repair_failed")
        store.finish_attempt(n, kind, sent, {"error": r.get("error"), "provider": prov})
        raise StageFailure(kind, f"repair attempt {n}: {r.get('error')}"[:400])
    # The agent ran to completion: import or reject its change set (outcomes, not failures).
    changed = r.get("changed") or {}
    cand: dict[str, Any]
    if r.get("truncated"):
        cand = {"status": "rejected", "reason": "the change set exceeds the import limit"}
    elif r.get("deleted") or r.get("non_file_changes"):
        cand = {"status": "rejected", "reason": "the repair deletes files or changes links/special files"}
    elif not changed:
        cand = {"status": "no_change", "reason": "the agent changed no tracked file"}
    else:
        cand = pipe.build_candidate(issue, spec["baseline"], changed, tri["outputs"]["reproducer_blob"])
    out = {"attempt": n, "candidate_ready": cand["status"] == "built", "candidate": cand.get("candidate"),
           "candidate_status": cand["status"], "candidate_reason": cand.get("reason"), "files": cand.get("files", {}),
           "changed": sorted(changed), "added_ignored": r.get("added_ignored", []), "deleted": r.get("deleted", []),
           "non_file_changes": r.get("non_file_changes", []), "provider": prov,
           "tirion_claims_untrusted": r.get("claims", {}), "reproducer_blob": tri["outputs"]["reproducer_blob"]}
    store.finish_attempt(n, "completed", sent, {"candidate_status": cand["status"]})
    rec = store.commit("repair", out, {"vm": _vm_provenance(rsup), "vm_runs": [r["vm_run"]],
                                       "provider_mode": spec["provider"]["mode"],
                                       "real_inference": spec["provider"]["mode"] in REAL_PROVIDER_MODES,
                                       "budget_after": store.budget()})
    if not out["candidate_ready"]:
        write_report(store)
    return rec["outputs"]


def stage_verify(store: RunStore, spec: dict[str, Any], spec_sha: str) -> dict[str, Any]:
    rep = store.load("repair")
    if rep is None or not rep["outputs"]["candidate_ready"]:
        raise StageFailure("stage_order", "verify needs a repair record with a candidate")
    tri, repro = store.load("triage"), store.load("reproduce")
    pipe, rsup, vsup = _pipeline(spec, store, provider=False)
    issue = issue_of(spec)
    cand = rep["outputs"]["candidate"]
    _check_candidate_binding(Path(spec["repo"]), spec["baseline"], cand, issue.reproducer, tri["outputs"]["reproducer_blob"])
    v = _vm_retry_once(lambda: pipe.verify(issue, cand, tri["outputs"]["reproducer_sha256"]))
    from .tirion_pipeline import classify_product, failed_gates, verification_outcome
    outcome, reason = verification_outcome(v)
    gates = {"baseline_reproducer_failed": repro["outputs"]["baseline_failed"], **v["gates"],
             # binding (parent == baseline, reproducer blob unchanged) was checked above, the stage records are
             # sealed and chained, and the guest saw exactly the candidate's blobs (no input mismatches)
             "candidate_provenance_verified": not v["mismatches"]}
    if outcome == "FIXED_VERIFIED":
        CANCEL.check()
        gates["sonar_quality_gate"] = sonar_gate(spec, cand, repo=Path(spec["repo"]))
    else:
        gates["sonar_quality_gate"] = dict(SONAR_INCOMPLETE, candidate=cand,
                                           reason="not analysed: local verification did not pass")
    product = classify_product(outcome, gates)
    out = {"outcome": outcome, "reason": reason, "gates": gates, "product_outcome": product,
           "failed_gates": failed_gates(outcome, gates),
           "candidate": cand, **{k: v[k] for k in ("vm_run", "mismatches", "repro_rc", "tests_rc", "repro_tail", "tests_tail")}}
    store.commit("verify", out, {"vm": _vm_provenance(vsup), "vm_runs": [v["vm_run"]]})
    write_report(store)
    return out


def _check_candidate_binding(repo: Path, base: str, cand: str, reproducer: str, repro_blob: str) -> None:
    """The candidate must be a commit whose only parent is the baseline and whose reproducer blob is unchanged."""
    from ..git_ops import _ls_tree_full, _run_git_bytes
    try:
        parents = _run_git_bytes(["rev-list", "--parents", "-n", "1", cand], cwd=repo).decode().split()
        entries = _ls_tree_full(repo, cand)
    except Exception as e:  # noqa: BLE001
        raise StageFailure("invalid_candidate", f"candidate {cand[:12]} is not readable: {type(e).__name__}") from None
    if parents[1:] != [base]:
        raise StageFailure("invalid_candidate", "candidate is not a direct child of the pinned baseline")
    if entries.get(reproducer, ("", ""))[1] != repro_blob:
        raise StageFailure("invalid_candidate", "candidate reproducer blob differs from the triaged blob")


def bind_sonar_result(result: Any, candidate: str) -> dict[str, Any]:
    """Accept a SonarQube result (noxx.models.SonarResult) as this candidate's gate ONLY if it passed, was
    computed for exactly this revision and names its analysis. Anything else is INCOMPLETE, never OK."""
    rev = str(getattr(result, "revision", "") or "")
    analysis = str(getattr(result, "analysis_id", "") or "")
    if getattr(result, "executed", False) and getattr(result, "passed", False) and rev == candidate and analysis:
        return {"status": "OK", "candidate": candidate, "analysis_id": analysis,
                "ce_task_id": str(getattr(result, "ce_task_id", "") or ""), "project_key": str(getattr(result, "project_key", "") or "")}
    why = ("revision mismatch" if rev and rev != candidate else "no analysis id" if not analysis else
           f"gate status {getattr(result, 'status', '?')}")
    return dict(SONAR_INCOMPLETE, candidate=candidate, reason=f"{SONAR_INCOMPLETE['reason']} ({why})")


def sonar_gate(spec: dict[str, Any], candidate: str, result: Any = None, *, repo: Path | None = None,
               client: Any = None) -> dict[str, Any]:
    """SonarQube Quality Gate for a VM candidate: an explicit `result` is bound as given; otherwise, when the
    run's spec configures SonarQube, the exact candidate is materialized and analysed (noxx.vm.sonar_gate).
    Without either, the gate is INCOMPLETE."""
    if result is not None:
        return bind_sonar_result(result, candidate)
    if repo is None or not (spec.get("sonar") or {}).get("enabled"):
        return dict(SONAR_INCOMPLETE, candidate=candidate)
    from .sonar_gate import run_candidate_gate
    return run_candidate_gate(spec, repo, candidate, client=client)


# ---- deterministic report -----------------------------------------------------------------------------------
def summarize(store: RunStore) -> dict[str, Any]:
    spec, spec_sha = store.spec()
    recs = {s: store.load(s) for s in ("triage", "reproduce", "repair", "verify")}
    tri, rep, rpr, ver = (recs[s] for s in ("triage", "reproduce", "repair", "verify"))
    if tri is not None and not tri["outputs"]["actionable"]:
        outcome, product, reason = "NOT_REPRODUCED", "couldn't reproduce", tri["outputs"].get("reason")
    elif rep is not None and not rep["outputs"]["baseline_failed"]:
        outcome, product, reason = "NOT_REPRODUCED", "couldn't reproduce", "the reproducer passes on the baseline"
    elif rpr is not None and not rpr["outputs"]["candidate_ready"]:
        outcome = "REPAIR_REJECTED" if rpr["outputs"]["candidate_status"] == "rejected" else "REPAIR_FAILED"
        product, reason = "reproduced only", rpr["outputs"]["candidate_reason"]
    elif ver is not None:
        outcome, product, reason = ver["outputs"]["outcome"], ver["outputs"]["product_outcome"], ver["outputs"]["reason"]
    elif rep is not None and rpr is None and spec["provider"]["mode"] == "disabled":
        outcome, product = "REPAIR_BLOCKED", "reproduced only"
        reason = "reproduced in a disposable VM; repair not attempted because no inference provider is configured"
    elif rep is not None and rpr is None and store.attempt_history():
        last = store.attempt_history()[-1]
        status = (last.get("finished") or {}).get("status", "uncertain (no result recorded)")
        outcome, product = "REPAIR_BLOCKED", "reproduced only"
        reason = (f"repair attempt {last['attempt']} ended '{status}'; the run resumes only after a recorded "
                  f"replay authorization")
    else:
        outcome, product, reason = "IN_PROGRESS", None, "the pipeline has not reached a terminal stage"
    return {"run_id": spec["run_id"], "issue": spec["issue"]["id"], "baseline": spec["baseline"], "spec_sha256": spec_sha,
            "outcome": outcome, "product_outcome": product, "reason": reason,
            "provider_mode": spec["provider"]["mode"], "real_inference": spec["provider"]["mode"] in REAL_PROVIDER_MODES,
            "stages": {s: (None if r is None else {"record_sha256": r["record_sha256"], "completed_at": r["completed_at"],
                                                   "vm_runs": r["provenance"].get("vm_runs", [])}) for s, r in recs.items()},
            "candidate": (rpr or {}).get("outputs", {}).get("candidate"),
            "gates": (ver or {}).get("outputs", {}).get("gates"), "budget": store.budget(),
            "repair_attempts": [{"attempt": h["attempt"], "status": (h.get("finished") or {}).get("status", "uncertain"),
                                 "requests_sent": (h.get("finished") or {}).get("requests_sent"),
                                 "replay_authorized": "replay_authorized" in h} for h in store.attempt_history()]}


def write_report(store: RunStore) -> dict[str, Any]:
    s = summarize(store)
    data = canonical(s)
    p = store.root / "report.json"
    if p.exists():
        return json.loads(p.read_text())
    from .run_store import _write_exclusive
    try:
        _write_exclusive(p, data)
    except FileExistsError:
        pass
    return s


# ---- entry points -------------------------------------------------------------------------------------------
STAGE_FNS = {"triage": stage_triage, "reproduce": stage_reproduce, "repair": stage_repair, "verify": stage_verify}


def run_stage(stage: str, payload: dict[str, Any]) -> dict[str, Any]:
    store, spec, spec_sha = load_run(payload)
    with store.stage_lock():
        done = store.load(stage)
        if done is not None:  # idempotent re-execution: no VM, no provider request
            return {**done["outputs"], "reused_checkpoint": True, "record_sha256": done["record_sha256"]}
        out = STAGE_FNS[stage](store, spec, spec_sha)
        rec = store.load(stage)
        return {**out, "reused_checkpoint": False, "record_sha256": rec["record_sha256"] if rec else None}


def _fail(kind: str, message: str) -> int:
    tok = os.environ.get("NOXX_STAGE_PROTOCOL_TOKEN", "")
    print(PROTOCOL_PREFIX + json.dumps({"exit_code": NONRETRYABLE_EXIT, "error_type": "StageFailure",
                                        "failure_kind": kind, "message": message[:600], "token": tok}),
          file=sys.stderr)
    print(f"noxx-vm stage failed [{kind}]: {message[:600]}", file=sys.stderr)
    return NONRETRYABLE_EXIT


def main_stage(stage: str) -> int:
    CANCEL.install()
    try:
        payload = json.loads(sys.stdin.read(1_000_000) or "{}")
        if not isinstance(payload, dict):
            raise StageFailure("spec_invalid", "payload must be a JSON object")
        out = run_stage(stage, payload)
    except StageFailure as e:
        return _fail(e.kind, str(e))
    except StoreError as e:
        return _fail(e.kind, str(e))
    except Exception as e:  # noqa: BLE001 - every other failure is reported, never retried by Omega
        return _fail("internal_error", f"{type(e).__name__}: {e}")
    print(json.dumps(out, sort_keys=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m noxx.vm.stage_cli")
    ap.add_argument("--stage", choices=sorted(STAGE_FNS))
    sub = ap.add_subparsers(dest="cmd")
    pr = sub.add_parser("prepare")
    pr.add_argument("--state-dir", type=Path, required=True)
    pr.add_argument("--spec-json", type=Path, required=True, help="run spec without state paths (see report)")
    au = sub.add_parser("authorize-replay")
    au.add_argument("--state-dir", type=Path, required=True)
    au.add_argument("--attempt", type=int, required=True)
    au.add_argument("--by", required=True)
    au.add_argument("--reason", required=True)
    for n in ("status", "report"):
        sp = sub.add_parser(n)
        sp.add_argument("--state-dir", type=Path, required=True)
    a = ap.parse_args(argv)
    if a.stage:
        return main_stage(a.stage)
    if a.cmd == "prepare":
        spec = json.loads(a.spec_json.read_text())
        store = RunStore.create(a.state_dir.resolve(), spec)
        print(json.dumps({"configPath": str(store.root / "spec.json"), "spec_sha256": store.spec()[1]}))
        return 0
    if a.cmd is None:
        ap.print_help()
        return 2
    store = RunStore(a.state_dir.resolve())
    if a.cmd == "authorize-replay":
        print(json.dumps(store.authorize_replay(a.attempt, a.by, a.reason), sort_keys=True))
        return 0
    if a.cmd == "status":
        print(json.dumps(summarize(store), indent=1, sort_keys=True))
        return 0
    if a.cmd == "report":
        print(json.dumps(write_report(store), indent=1, sort_keys=True))
        return 0
    raise AssertionError(f"unhandled command {a.cmd!r}")


if __name__ == "__main__":
    sys.exit(main())
