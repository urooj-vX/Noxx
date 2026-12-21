"""End-to-end issue repair with REAL Tirion in a disposable guest (Phase 6).

Same authority model as the Phase 4 mock pipeline (mock_pipeline.py), with the repair stage replaced:

  intake -> baseline_reproduction [guest-v4] -> repair [guest-v5: Tirion + provider broker]
         -> candidate_construction [host, Git objects] -> candidate_reproduction + verification [guest-v4]
         -> outcome

* Reproduction and verification run in FRESH guest-v4 VMs that contain no agent binary and no provider
  channel; only the repair VM (guest-v5) runs Tirion. Every guest input is the blob set of the commit under
  test, re-hashed inside the guest and compared on the host.
* Tirion's edits are exported by a wrapper in the SAME step (a step's files do not survive it) as a bounded
  JSON report. The host imports only modifications of existing regular files that pass the path policy;
  the reproducer and protected oracle paths may not change; deletions and link changes reject the repair;
  new files are recorded and NOT imported.
* Tirion's own result (final text, outcome, usage) is recorded as an untrusted claim and never consulted.
* Product outcome uses the existing three-way taxonomy: "reproduced and fixed" only when every gate passes,
  including the SonarQube Quality Gate. No Sonar analysis exists for VM candidates yet, so that gate is
  recorded as INCOMPLETE and a locally verified candidate is reported as "reproduced only".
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
from . import tirion_guest as tg
from .backend import job_files_from_commit
from .mock_pipeline import GuestStep, Issue, _repro_step


def _hash_step() -> GuestStep:
    """Guest-side digest of every input entry, comparable with the commit's blobs (Phase 8).

    A symlink (git mode 120000) is a blob holding its target path: hash the link text, never the file it points
    to, and include links to directories (os.walk lists those under dirs). The frozen Phase 5 version in
    mock_pipeline followed links, which reported a false mismatch for every symlink in a real repository."""
    code = ("import hashlib, json, os\nout = {}\nfor r, d, f in os.walk('.'):\n"
            "    for n in f + [x for x in d if os.path.islink(os.path.join(r, x))]:\n"
            "        p = os.path.relpath(os.path.join(r, n), '.')\n"
            "        data = os.fsencode(os.readlink(p)) if os.path.islink(p) else open(p, 'rb').read()\n"
            "        out[p] = hashlib.sha256(data).hexdigest()\nprint(json.dumps(out))")
    return GuestStep("input_hashes", ["python3", "-I", "-B", "-c", code], timeout=60)
from .provider_broker import ProviderService
from .supervisor import GuestJob, GuestStep, VmError, VmSupervisor

OUTCOMES = ("FIXED_VERIFIED", "NOT_REPRODUCED", "REPAIR_REJECTED", "REPAIR_FAILED", "VERIFICATION_FAILED")
MAX_REPORT_BYTES = 3 * 1024 * 1024
MAX_CHANGED_BYTES = 1024 * 1024
SONAR_INCOMPLETE = {"status": "INCOMPLETE", "reason": "no SonarQube analysis is available for VM candidates (Phase 6)"}

# Runs as the guest step user. Snapshots the workdir, runs relay+Tirion, snapshots again, prints a report.
_EXPORT = r'''
import base64, hashlib, json, os, subprocess, sys
a = json.loads(sys.argv[1])
SKIP = {".tirion", ".git", ".xdg"}
w = os.getcwd()
# Tirion's per-user data (mutation leases, runtime state) must live in this step's private workdir: the
# account's passwd home is not writable. The agent's view of HOME/TIRION_HOME is set here explicitly.
env = dict(os.environ, HOME=w, TIRION_HOME=w + "/.tirion", XDG_DATA_HOME=w + "/.xdg/data",
           XDG_STATE_HOME=w + "/.xdg/state", XDG_CACHE_HOME=w + "/.xdg/cache", XDG_RUNTIME_DIR=w + "/.xdg/run")
for k in ("XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR"):
    os.makedirs(env[k], mode=0o700, exist_ok=True)
os.makedirs("/tmp/noxx-home", mode=0o700, exist_ok=True)  # passwd home in guest-v5 (Tirion leases live here)
def snap():
    out = {}
    for r, d, f in os.walk("."):
        d[:] = sorted(x for x in d if not (r == "." and x in SKIP))
        for n in f:
            p = os.path.relpath(os.path.join(r, n), ".")
            if os.path.islink(p):
                out[p] = "link:" + os.readlink(p)
            elif os.path.isfile(p):
                out[p] = hashlib.sha256(open(p, "rb").read()).hexdigest()
            else:
                out[p] = "special"
    return out
before = snap()
p = subprocess.run(a["argv"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
after = snap()
changed, budget = {}, a["max_changed"]
for k in sorted(after):
    if k in before and after[k] != before[k] and not after[k].startswith(("link:", "special")):
        data = open(k, "rb").read()
        budget -= len(data)
        if budget < 0:
            break
        changed[k] = base64.b64encode(data).decode()
print(json.dumps({"tirion_rc": p.returncode, "changed": changed, "truncated": budget < 0,
                  "added": sorted(k for k in after if k not in before)[:200],
                  "deleted": sorted(k for k in before if k not in after)[:200],
                  "non_file_changes": sorted(k for k in after if k in before and after[k] != before[k]
                                             and after[k].startswith(("link:", "special")))[:200],
                  "tirion_result": p.stdout[-200000:].decode("utf-8", "replace"),
                  "tirion_stderr_tail": p.stderr[-6000:].decode("utf-8", "replace")}))
'''


def repair_prompt(issue: Issue) -> str:
    protected = ", ".join(issue.protected)
    return (f"You are fixing GitHub issue #{issue.id} in this repository.\n\nTitle: {issue.title}\n\n{issue.body}\n\n"
            f"Find the root cause in the source code and fix it with the smallest correct change. "
            f"The failing reproducer is `{issue.reproducer}`; run it with `python3 -I -B {issue.reproducer}`. "
            f"The existing tests run with `{' '.join(issue.tests)}` and must keep passing. "
            f"Do not modify, delete or add anything under: {protected}. Do not modify `{issue.reproducer}`. "
            f"Do not weaken or skip tests. When the reproducer passes, stop and summarise the change in one paragraph.")


@dataclasses.dataclass
class TirionRepairResult:
    issue: int
    outcome: str                 # one of OUTCOMES (VM pipeline)
    product_outcome: str         # "reproduced and fixed" | "reproduced only" | "couldn't reproduce"
    reason: str
    gates: dict[str, Any]
    transitions: list[dict[str, Any]]
    baseline: str
    candidate: str | None
    vm_runs: list[str]
    provider: dict[str, Any]
    tirion_claims: dict[str, Any]


class TirionPipeline:
    def __init__(self, repo: Path, *, repair_supervisor: VmSupervisor, verify_supervisor: VmSupervisor,
                 provider: ProviderService, model: str, ledger: Path, repair_seconds: int = 1200) -> None:
        if repair_supervisor.pins.get("image") == verify_supervisor.pins.get("image"):
            raise VmError("verification must run on a different guest image than the repair agent")
        self.repo, self.rsup, self.vsup, self.provider = repo, repair_supervisor, verify_supervisor, provider
        self.model, self.ledger, self.repair_seconds = model, ledger, repair_seconds

    def _verify_vm(self, rev: str, steps: list[GuestStep]):
        files = job_files_from_commit(self.repo, rev)
        rec = self.vsup.run(GuestJob(files, steps), max_seconds=180)
        if (self.vsup.runs / rec.run_id).exists():
            raise VmError("run directory survived teardown")
        return rec

    # ---- stage operations (used by run_issue and by the Omega stage runner, noxx.vm.stage_cli) ---------------
    def intake(self, issue: Issue, base: str) -> dict[str, Any]:
        base_entries = _ls_tree_full(self.repo, base)
        if issue.reproducer not in base_entries:
            return {"accepted": False, "reason": "reproducer missing from the baseline tree"}
        blob = base_entries[issue.reproducer][1]
        return {"accepted": True, "reproducer": issue.reproducer, "reproducer_blob": blob,
                "reproducer_sha256": hashlib.sha256(_cat_blobs(self.repo, [blob])[blob]).hexdigest()}

    def reproduce(self, issue: Issue, base: str, repro_sha256: str) -> dict[str, Any]:
        rec = self._verify_vm(base, [_hash_step(), _repro_step(issue)])
        rc = rec.results[1].rc
        seen = json.loads(rec.results[0].stdout)
        return {"rc": rc, "vm_run": rec.run_id, "reproducer_sha256_in_guest": seen.get(issue.reproducer),
                "reproducer_matches": seen.get(issue.reproducer) == repro_sha256, "baseline_failed": rc != 0,
                "output_tail": rec.results[1].stderr.decode("utf-8", "replace")[-1500:]}

    def repair(self, issue: Issue, base: str) -> dict[str, Any]:
        """One repair attempt in a fresh guest-v5. Never raises for VM/provider failures: returns status."""
        files = {**job_files_from_commit(self.repo, base), **tg.settings_files(self.model)}
        tstep = tg.tirion_step("tirion", repair_prompt(issue), self.model, timeout=self.repair_seconds)
        wrapper = GuestStep("repair", ["python3", "-I", "-B", "-c", _EXPORT,
                                       json.dumps({"argv": tstep.argv, "max_changed": MAX_CHANGED_BYTES})],
                            timeout=self.repair_seconds + 60, env=tstep.env, provider=True)
        try:
            rec = self.rsup.run(GuestJob(files, [wrapper]), cpus=2, memory_mib=3072, max_seconds=self.repair_seconds + 120,
                                ready_timeout=180, provider=self.provider)
        except VmError as e:
            r = getattr(e, "record", None)
            return {"status": "failed", "error": str(e)[:300], "error_type": type(e).__name__,
                    "provider": dict(r.provider if r else {}), "vm_run": r.run_id if r else None}
        out = rec.results[0]
        res: dict[str, Any] = {"vm_run": rec.run_id, "provider": dict(rec.provider)}
        if out.rc != 0 or len(out.stdout) > MAX_REPORT_BYTES:
            return {**res, "status": "failed", "error": f"repair wrapper exited {out.rc}",
                    "stderr_tail": out.stderr.decode("utf-8", "replace")[-1500:]}
        try:
            report = json.loads(out.stdout)
            changed = {str(p): base64.b64decode(b, validate=True) for p, b in report["changed"].items()}
        except (ValueError, KeyError, TypeError, AttributeError):
            return {**res, "status": "failed", "error": "malformed repair report"}
        try:
            tr = json.loads(report.get("tirion_result") or "{}")
        except ValueError:
            tr = {}
        tr = tr if isinstance(tr, dict) else {}
        claims = {"tirion_rc": report.get("tirion_rc"), "final_text": str(tr.get("final_text", ""))[:4000],
                  "outcome": tr.get("outcome"), "session_id": tr.get("session_id"),
                  "tools": tr.get("tools"), "usage_turn": (tr.get("usage") or {}).get("turn") if isinstance(tr.get("usage"), dict) else None,
                  "stderr_tail": str(report.get("tirion_stderr_tail", ""))[-3000:]}
        return {**res, "status": "proposed" if changed else "no_change", "changed": changed, "claims": claims,
                "truncated": bool(report.get("truncated")), "added_ignored": report.get("added", []),
                "deleted": report.get("deleted", []), "non_file_changes": report.get("non_file_changes", [])}

    def build_candidate(self, issue: Issue, base: str, changed: dict[str, bytes], repro_blob: str) -> dict[str, Any]:
        """Path policy + Git-object candidate. Returns {"status": "built"|"rejected", ...}."""
        base_entries = _ls_tree_full(self.repo, base)
        for path in changed:
            try:
                check_path(path, base_entries)
            except ImportRejected as e:
                return {"status": "rejected", "path": path, "reason": f"path policy: {e}"[:300]}
            if path == issue.reproducer or path.startswith(issue.protected):
                return {"status": "rejected", "path": path, "reason": f"repair modifies protected path {path!r}"}
            if path not in base_entries or base_entries[path][0] not in ("100644", "100755"):
                return {"status": "rejected", "path": path, "reason": f"repair changes a non-regular or new path {path!r}"}
        cand = build_candidate_commit(self.repo, base,
                                      {p: (base_entries[p][0] if base_entries[p][0] == "100755" else GIT_MODE_FILE, d)
                                       for p, d in changed.items()},
                                      message=f"noxx: Tirion candidate for issue {issue.id}")
        cand_entries = _ls_tree_full(self.repo, cand)
        if cand_entries[issue.reproducer][1] != repro_blob:
            return {"status": "rejected", "reason": "candidate reproducer differs from the baseline blob"}
        diff = {p: {"before_sha256": hashlib.sha256(_cat_blobs(self.repo, [base_entries[p][1]])[base_entries[p][1]]).hexdigest(),
                    "after_sha256": hashlib.sha256(d).hexdigest(), "bytes": len(d)} for p, d in changed.items()}
        return {"status": "built", "candidate": cand, "files": diff}

    def verify(self, issue: Issue, cand: str, repro_sha256: str) -> dict[str, Any]:
        cand_entries = _ls_tree_full(self.repo, cand)
        rec = self._verify_vm(cand, [_hash_step(), _repro_step(issue), GuestStep("tests", list(issue.tests), timeout=120)])
        seen = json.loads(rec.results[0].stdout)
        blobs = _cat_blobs(self.repo, [sha for _m, sha in cand_entries.values()])
        want = {p: hashlib.sha256(blobs[sha]).hexdigest() for p, (_m, sha) in cand_entries.items()}
        mism = sorted(set(want.items()) ^ set(seen.items()))
        r_rc, t_rc = rec.results[1].rc, rec.results[2].rc
        return {"vm_run": rec.run_id, "mismatches": mism, "repro_rc": r_rc, "tests_rc": t_rc,
                "reproducer_sha256": seen.get(issue.reproducer),
                "gates": {"reproducer_unchanged": seen.get(issue.reproducer) == repro_sha256 and not mism,
                          "reproducer_passes_on_candidate": r_rc == 0, "existing_tests_pass": t_rc == 0,
                          "candidate_bound": cand},
                "repro_tail": (rec.results[1].stdout + rec.results[1].stderr).decode("utf-8", "replace")[-1500:],
                "tests_tail": (rec.results[2].stdout + rec.results[2].stderr).decode("utf-8", "replace")[-1500:]}

    def run_issue(self, issue: Issue, base: str) -> TirionRepairResult:
        t: list[dict[str, Any]] = []
        runs: list[str] = []
        gates: dict[str, Any] = {"sonar_quality_gate": dict(SONAR_INCOMPLETE)}
        provider: dict[str, Any] = {}
        claims: dict[str, Any] = {}
        cand: str | None = None

        def step(stage: str, status: str, **ev: Any) -> None:
            t.append({"stage": stage, "status": status, "t": round(time.time(), 3), **ev})

        def finish(outcome: str, reason: str) -> TirionRepairResult:
            step("outcome", outcome, reason=reason)
            product = classify_product(outcome, gates)
            res = TirionRepairResult(issue.id, outcome, product, reason, gates, t, base, cand, runs, provider, claims)
            self.ledger.parent.mkdir(parents=True, exist_ok=True)
            with open(self.ledger, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(dataclasses.asdict(res), sort_keys=True) + "\n")
            return res

        # 1. intake
        it = self.intake(issue, base)
        if not it["accepted"]:
            step("intake", "rejected", reason="reproducer not in baseline")
            return finish("NOT_REPRODUCED", it["reason"])
        repro_blob, repro_sha256 = it["reproducer_blob"], it["reproducer_sha256"]
        step("intake", "accepted", baseline=base, reproducer=issue.reproducer, reproducer_blob=repro_blob,
             reproducer_sha256=repro_sha256)

        # 2. baseline reproduction (fresh guest-v4)
        rp = self.reproduce(issue, base, repro_sha256)
        runs.append(rp["vm_run"])
        step("baseline_reproduction", "reproduced" if rp["baseline_failed"] else "not_reproduced", rc=rp["rc"],
             vm_run=rp["vm_run"], reproducer_sha256_in_guest=rp["reproducer_sha256_in_guest"], output_tail=rp["output_tail"])
        gates["baseline_reproducer_failed"] = rp["baseline_failed"]
        if not rp["reproducer_matches"]:
            return finish("VERIFICATION_FAILED", "guest received a different reproducer than the baseline blob")
        if not rp["baseline_failed"]:
            return finish("NOT_REPRODUCED", "the reproducer passes on the baseline")

        # 3. repair (fresh guest-v5: real Tirion, provider broker; agent runs as guest uid 1000)
        r = self.repair(issue, base)
        provider.update(r.get("provider") or {})
        if r["status"] == "failed":
            if r.get("vm_run"):
                runs.append(r["vm_run"])
            step("repair", "failed", error=r["error"], provider=provider, **({"rc_tail": r["stderr_tail"]} if "stderr_tail" in r else {}))
            if r.get("error_type"):
                return finish("REPAIR_FAILED", f"repair VM failed closed: {r['error']}"[:300])
            return finish("REPAIR_FAILED", r["error"])
        runs.append(r["vm_run"])
        claims.update(r["claims"])
        changed = r["changed"]
        step("repair", r["status"], changed=sorted(changed), added_ignored=r["added_ignored"], deleted=r["deleted"],
             non_file_changes=r["non_file_changes"], provider=provider, vm_run=r["vm_run"], claims_recorded_not_trusted=True)
        if r["truncated"]:
            return finish("REPAIR_REJECTED", "the change set exceeds the import limit")
        if r["deleted"] or r["non_file_changes"]:
            return finish("REPAIR_REJECTED", "the repair deletes files or changes links/special files")
        if not changed:
            return finish("REPAIR_FAILED", "the agent changed no tracked file")

        # 4. candidate construction (host side, Git objects only)
        c = self.build_candidate(issue, base, changed, repro_blob)
        if c["status"] != "built":
            step("candidate_construction", "rejected", **{k: v for k, v in c.items() if k != "status"})
            return finish("REPAIR_REJECTED", c["reason"])
        cand = c["candidate"]
        step("candidate_construction", "built", candidate=cand, reproducer_blob_unchanged=True, files=c["files"])

        # 5 + 6. candidate reproduction and verification (fresh guest-v4, inputs = blobs of the candidate)
        v = self.verify(issue, cand, repro_sha256)
        runs.append(v["vm_run"])
        gates.update(v["gates"])
        step("candidate_reproduction", "passes" if v["repro_rc"] == 0 else "still_fails", rc=v["repro_rc"],
             vm_run=v["vm_run"], guest_observed_input_mismatches=v["mismatches"],
             reproducer_sha256=v["reproducer_sha256"], output_tail=v["repro_tail"])
        ok = v["repro_rc"] == 0 and v["tests_rc"] == 0 and not v["mismatches"]
        step("verification", "passed" if ok else "failed", tests_rc=v["tests_rc"], tests_tail=v["tests_tail"])
        outcome, reason = verification_outcome(v)
        return finish(outcome, reason)


def verification_outcome(v: dict[str, Any]) -> tuple[str, str]:
    if v["mismatches"]:
        return "VERIFICATION_FAILED", "guest inputs differ from the candidate blobs"
    if v["repro_rc"] != 0:
        return "VERIFICATION_FAILED", "the immutable reproducer still fails on the candidate"
    if v["tests_rc"] != 0:
        return "VERIFICATION_FAILED", "the existing tests fail on the candidate"
    return "FIXED_VERIFIED", "unchanged reproducer and existing tests pass on the candidate in a fresh guest"


REQUIRED_GATES = ("baseline_reproducer_failed", "reproducer_unchanged", "reproducer_passes_on_candidate",
                  "existing_tests_pass", "candidate_provenance_verified")


def failed_gates(outcome: str, gates: dict[str, Any]) -> list[str]:
    """Every reason the run is not 'reproduced and fixed', in a fixed order (empty only when it is)."""
    out = [] if outcome == "FIXED_VERIFIED" else [f"outcome {outcome}"]
    out += [k for k in REQUIRED_GATES if gates.get(k) is not True]
    sq = gates.get("sonar_quality_gate") or {}
    if sq.get("status") != "OK":
        out.append(f"sonar_quality_gate {sq.get('status', 'MISSING')}: {sq.get('reason', '')}".rstrip(": "))
    return out


def classify_product(outcome: str, gates: dict[str, Any]) -> str:
    """Noxx's three product outcomes. 'reproduced and fixed' needs EVERY gate, SonarQube included."""
    if outcome == "NOT_REPRODUCED":
        return "couldn't reproduce"
    return "reproduced and fixed" if not failed_gates(outcome, gates) else "reproduced only"
