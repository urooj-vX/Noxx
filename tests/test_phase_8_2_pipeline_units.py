"""Phase 8.2: VM-free tests of the Tirion pipeline and the Omega stage runner orchestration branches.

[U] only. The guest is replaced by `GuestDouble`, a supervisor test double that never executes anything: it
answers each guest step with a result computed from the job it is given (the input-hash step returns the
SHA-256 of the files actually handed to the "guest", optionally tampered with) and with scripted exit codes.
That exercises the real host-side logic -- intake, reproducer binding, change-set import policy, candidate
construction from Git objects, guest-input mismatch detection, outcome classification, stage checkpointing,
budget/attempt accounting and the stage protocol -- without a VM. Real-VM coverage of the same code is in the
[B] tests of test_phase_6_provider and test_phase_7_orchestration.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _phase6_fixture import ISSUE, make_repo  # noqa: E402
from noxx.git_ops import _ls_tree_full  # noqa: E402
from noxx.vm import stage_cli as sc  # noqa: E402
from noxx.vm import tirion_pipeline as tp  # noqa: E402
from noxx.vm.run_store import RunStore, StageBusy  # noqa: E402
from noxx.vm.supervisor import GuestResult, VmBackendUnavailable, VmError, VmRunRecord  # noqa: E402

MODEL = "z-ai/glm-5.3:free"
FIXED = b'''"""Stock-level helpers."""


def restock_needed(levels, threshold):
    """Return the names of items whose stock level is at or below `threshold`, sorted by name.

    `levels` maps item name -> current stock level (int). An item exactly at the threshold must be restocked.
    """
    if threshold < 0:
        raise ValueError("threshold must be non-negative")
    return sorted(name for name, level in levels.items() if level <= threshold)


def total_units(levels):
    """Total number of units across all items."""
    return sum(levels.values())
'''


def record(run_id, results, provider=None):
    return VmRunRecord(run_id=run_id, results=results, hello={}, launcher_events=[], exit_code=0, teardown="ok",
                       console_tail="", evidence=[], input_disk_sha256_before="", input_disk_sha256_after="",
                       provider=provider or {})


class GuestDouble:
    """Test double for VmSupervisor. Never runs code: each step's result is computed or scripted."""

    def __init__(self, vm_dir: Path, image: str, *, rcs=None, tamper=None, repair=None, raises=None):
        self.pins = {"image": image}
        self.runs = vm_dir / "runs"
        self.runs.mkdir(parents=True, exist_ok=True)
        self.rcs = list(rcs or [])          # one list of step exit codes per run, consumed in order
        self.tamper = tamper or {}          # path -> bytes the "guest" reports instead of what it was given
        self.repair = repair                # report dict for the repair wrapper step
        self.raises = list(raises or [])    # exceptions to raise on successive runs (None = run normally)
        self.jobs, self.n = [], 0

    def recover(self):
        return None

    def run(self, job, **kw):
        self.jobs.append((job, kw))
        self.n += 1
        if self.raises:
            e = self.raises.pop(0)
            if e is not None:
                raise e
        rcs = self.rcs.pop(0) if self.rcs else [0] * len(job.steps)
        out = []
        for step, rc in zip(job.steps, rcs):
            if step.name == "input_hashes":
                seen = {p: hashlib.sha256(self.tamper.get(p, data)).hexdigest() for p, (_m, data) in job.files.items()}
                out.append(GuestResult(step.name, 0, json.dumps(seen).encode(), b"", 0.1))
            elif step.name == "repair":
                out.append(GuestResult(step.name, rc, json.dumps(self.repair).encode(), b"wrapper stderr", 1.0))
            else:
                out.append(GuestResult(step.name, rc, b"", b"AssertionError: expected ['b'] got []" if rc else b"", 0.1))
        return record(f"run-{self.pins['image']}-{self.n}", out, {"requests": 2, "served_model": MODEL})


def repair_report(changed: dict[str, bytes], **kw):
    return {"changed": {p: base64.b64encode(d).decode() for p, d in changed.items()}, "tirion_rc": 0,
            "tirion_result": json.dumps({"final_text": "Changed < to <=.", "outcome": "completed",
                                         "session_id": "s1", "tools": ["edit"], "usage": {"turn": 3}}),
            "tirion_stderr_tail": "", **kw}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory(prefix="p82-")
        self.addCleanup(self.d.cleanup)
        self.tmp = Path(self.d.name)
        self.repo, self.base = make_repo(self.tmp / "w")
        self.blob = _ls_tree_full(self.repo, self.base)[ISSUE.reproducer][1]

    def pipe(self, *, rsup=None, vsup=None):
        rsup = rsup or GuestDouble(self.tmp / "vm", "guest-v5")
        vsup = vsup or GuestDouble(self.tmp / "vm", "guest-v4", rcs=[[0, 1], [0, 0, 0]])
        return tp.TirionPipeline(self.repo, repair_supervisor=rsup, verify_supervisor=vsup, provider=None,  # type: ignore[arg-type]
                                 model=MODEL, ledger=self.tmp / "ledger.jsonl", repair_seconds=60), rsup, vsup


class TirionPipelineTests(Fixture):
    """[U] TirionPipeline.run_issue and its stage operations against the guest test double."""

    def test_U_same_image_for_repair_and_verify_is_refused(self):
        a = GuestDouble(self.tmp / "vm", "guest-v4")
        with self.assertRaises(VmError):
            tp.TirionPipeline(self.repo, repair_supervisor=a, verify_supervisor=a, provider=None,  # type: ignore[arg-type]
                              model=MODEL, ledger=self.tmp / "l")

    def test_U_full_repair_is_fixed_verified_but_not_fixed_without_sonar(self):
        pipe, rsup, vsup = self.pipe(rsup=GuestDouble(self.tmp / "vm", "guest-v5",
                                                      repair=repair_report({"inventory/stock.py": FIXED})))
        res = pipe.run_issue(ISSUE, self.base)
        self.assertEqual(res.outcome, "FIXED_VERIFIED")
        # every local gate passed, but no Sonar analysis exists for the candidate: never "reproduced and fixed"
        self.assertEqual(res.product_outcome, "reproduced only")
        self.assertEqual(res.gates["sonar_quality_gate"]["status"], "INCOMPLETE")
        self.assertEqual(len(res.vm_runs), 3)
        self.assertEqual(res.tirion_claims["final_text"], "Changed < to <=.")
        tree = _ls_tree_full(self.repo, res.candidate)
        self.assertEqual(tree[ISSUE.reproducer][1], self.blob)
        # the repair VM received the provider channel and the Tirion settings, the verify VM did not
        job, kw = rsup.jobs[0]
        self.assertIs(kw["provider"], None)   # the pipeline's provider (None in this double) is what is passed
        self.assertTrue(job.steps[0].provider)
        self.assertFalse(any(s.provider for j, _ in vsup.jobs for s in j.steps))
        ledger = [json.loads(x) for x in (self.tmp / "ledger.jsonl").read_text().splitlines()]
        self.assertEqual(ledger[-1]["outcome"], "FIXED_VERIFIED")

    def test_U_reproducer_missing_from_baseline_is_not_reproduced(self):
        pipe, _r, vsup = self.pipe()
        res = pipe.run_issue(tp.Issue(7, "t", "b", "tests/missing.py"), self.base)
        self.assertEqual((res.outcome, res.product_outcome), ("NOT_REPRODUCED", "couldn't reproduce"))
        self.assertEqual(vsup.n, 0)   # no VM was started

    def test_U_reproducer_passing_on_baseline_is_not_reproduced(self):
        pipe, rsup, _v = self.pipe(vsup=GuestDouble(self.tmp / "vm", "guest-v4", rcs=[[0, 0]]))
        res = pipe.run_issue(ISSUE, self.base)
        self.assertEqual(res.outcome, "NOT_REPRODUCED")
        self.assertEqual(rsup.n, 0)   # no repair VM, no provider request

    def test_U_guest_seeing_a_different_reproducer_fails_verification(self):
        vsup = GuestDouble(self.tmp / "vm", "guest-v4", rcs=[[0, 1]], tamper={ISSUE.reproducer: b"pass\n"})
        pipe, rsup, _v = self.pipe(vsup=vsup)
        res = pipe.run_issue(ISSUE, self.base)
        self.assertEqual(res.outcome, "VERIFICATION_FAILED")
        self.assertEqual(rsup.n, 0)

    def test_U_repair_failures_and_rejections(self):
        cases = [
            ("vm error", dict(raises=[VmError("provider broker violation: upstream_rate_limited")]), "REPAIR_FAILED"),
            ("wrapper rc", dict(rcs=[[3]], repair=repair_report({})), "REPAIR_FAILED"),
            ("malformed", dict(repair={"changed": {"x": "%%%not-base64"}}), "REPAIR_FAILED"),
            ("no change", dict(repair=repair_report({})), "REPAIR_FAILED"),
            ("truncated", dict(repair=repair_report({"inventory/stock.py": FIXED}, truncated=True)), "REPAIR_REJECTED"),
            ("deletes", dict(repair=repair_report({"inventory/stock.py": FIXED}, deleted=["README.md"])), "REPAIR_REJECTED"),
            ("protected", dict(repair=repair_report({"tests/test_stock.py": b"pass\n"})), "REPAIR_REJECTED"),
            ("reproducer", dict(repair=repair_report({ISSUE.reproducer: b"pass\n"})), "REPAIR_REJECTED"),
            ("new file", dict(repair=repair_report({"inventory/new.py": b"x = 1\n"})), "REPAIR_REJECTED"),
            ("traversal", dict(repair=repair_report({"../escape.py": b"x = 1\n"})), "REPAIR_REJECTED"),
        ]
        for name, kw, want in cases:
            with self.subTest(name):
                pipe, _r, vsup = self.pipe(rsup=GuestDouble(self.tmp / f"vm-{len(name)}", "guest-v5", **kw),
                                           vsup=GuestDouble(self.tmp / "vm", "guest-v4", rcs=[[0, 1]]))
                res = pipe.run_issue(ISSUE, self.base)
                self.assertEqual(res.outcome, want, res.reason)
                self.assertIsNone(res.candidate)
                self.assertEqual(vsup.n, 1)   # only the baseline reproduction ran: nothing unverified was built

    def test_U_unreadable_tirion_result_is_recorded_not_trusted(self):
        rep = repair_report({"inventory/stock.py": FIXED})
        rep["tirion_result"] = "{not json"
        pipe, _r, _v = self.pipe(rsup=GuestDouble(self.tmp / "vm", "guest-v5", repair=rep))
        res = pipe.run_issue(ISSUE, self.base)
        self.assertEqual(res.outcome, "FIXED_VERIFIED")
        self.assertEqual(res.tirion_claims["final_text"], "")

    def test_U_candidate_failures_are_verification_failed(self):
        for name, rcs, tamper, why in (
                ("still fails", [[0, 1], [0, 1, 0]], {}, "still fails"),
                ("tests fail", [[0, 1], [0, 0, 1]], {}, "existing tests fail"),
                ("input mismatch", [[0, 1], [0, 0, 0]], {"README.md": b"swapped"}, "differ")):
            with self.subTest(name):
                vsup = GuestDouble(self.tmp / "vm", "guest-v4", rcs=rcs)
                rsup = GuestDouble(self.tmp / "vm", "guest-v5", repair=repair_report({"inventory/stock.py": FIXED}))
                pipe, _r, _v = self.pipe(rsup=rsup, vsup=vsup)
                if tamper:
                    orig = vsup.run

                    def run(job, _orig=orig, **kw):
                        vsup.tamper = tamper if vsup.n >= 1 else {}
                        return _orig(job, **kw)
                    vsup.run = run   # type: ignore[method-assign]
                res = pipe.run_issue(ISSUE, self.base)
                self.assertEqual(res.outcome, "VERIFICATION_FAILED")
                self.assertIn(why, res.reason)
                self.assertEqual(res.product_outcome, "reproduced only")

    def test_U_run_directory_surviving_teardown_is_an_error(self):
        vsup = GuestDouble(self.tmp / "vm", "guest-v4")
        orig = vsup.run

        def leaky(job, **kw):
            rec = orig(job, **kw)
            (vsup.runs / rec.run_id).mkdir()
            return rec
        vsup.run = leaky  # type: ignore[method-assign]
        pipe, _r, _v = self.pipe(vsup=vsup)
        with self.assertRaises(VmError):
            pipe.reproduce(ISSUE, self.base, "x" * 64)

    def test_U_failed_gates_lists_every_reason(self):
        self.assertEqual(tp.failed_gates("FIXED_VERIFIED", {k: True for k in tp.REQUIRED_GATES}
                                         | {"sonar_quality_gate": {"status": "OK"}}), [])
        got = tp.failed_gates("VERIFICATION_FAILED", {"baseline_reproducer_failed": True})
        self.assertEqual(got[0], "outcome VERIFICATION_FAILED")
        self.assertIn("existing_tests_pass", got)
        self.assertTrue(got[-1].startswith("sonar_quality_gate MISSING"))


def spec_for(repo, base, **kw):
    s = {"v": 1, "run_id": "r1", "repo": str(repo), "baseline": base,
         "issue": {"id": ISSUE.id, "title": ISSUE.title, "body": ISSUE.body, "reproducer": ISSUE.reproducer,
                   "tests": list(ISSUE.tests), "protected": list(ISSUE.protected)},
         "provider": {"mode": "fixture", "fixture": "issue7-fix", "model": MODEL},
         "budget": {"max_requests": 5}, "max_repair_attempts": 1}
    s.update(kw)
    return s


class StageRunnerTests(Fixture):
    """[U] every stage of noxx.vm.stage_cli end to end over the durable RunStore, guests replaced by doubles."""

    def setUp(self):
        super().setUp()
        self.spec = spec_for(self.repo, self.base)
        self.store = RunStore.create(self.tmp / "state", self.spec)
        sc.CANCEL.reason = None
        self.addCleanup(setattr, sc.CANCEL, "reason", None)
        self.rsup = GuestDouble(self.tmp / "vm", "guest-v5", repair=repair_report({"inventory/stock.py": FIXED}))
        self.vsup = GuestDouble(self.tmp / "vm", "guest-v4", rcs=[[0, 1], [0, 0, 0]])
        p = mock.patch.object(sc, "_supervisors", side_effect=lambda spec: (self.rsup, self.vsup))
        p.start()
        self.addCleanup(p.stop)

    def payload(self):
        return {"issueNumber": ISSUE.id, "configPath": str(self.store.root / "spec.json"), "runId": "r1"}

    def run_all(self):
        return {s: sc.run_stage(s, self.payload()) for s in ("triage", "reproduce", "repair", "verify")}

    def test_U_all_four_stages_reach_fixed_verified_and_checkpoint(self):
        out = self.run_all()
        self.assertTrue(out["triage"]["actionable"])
        self.assertTrue(out["reproduce"]["baseline_failed"])
        self.assertTrue(out["repair"]["candidate_ready"])
        self.assertEqual(out["verify"]["outcome"], "FIXED_VERIFIED")
        self.assertEqual(out["verify"]["product_outcome"], "reproduced only")   # Sonar not configured
        self.assertIn("sonar_quality_gate INCOMPLETE", " ".join(out["verify"]["failed_gates"]))
        self.assertEqual(self.store.budget()["used"], 0)   # the double sent no provider request
        self.assertEqual(self.store.attempt_history()[0]["finished"]["status"], "completed")
        runs_before = (self.rsup.n, self.vsup.n)
        again = self.run_all()   # Omega re-executing every step after an interruption: no VM, no request
        self.assertTrue(all(v["reused_checkpoint"] for v in again.values()))
        self.assertEqual((self.rsup.n, self.vsup.n), runs_before)
        rep = json.loads((self.store.root / "report.json").read_text())
        self.assertEqual((rep["outcome"], rep["real_inference"]), ("FIXED_VERIFIED", False))

    def test_U_sonar_configured_candidate_is_analysed_and_bound(self):
        spec = spec_for(self.repo, self.base, run_id="rs", sonar={"enabled": True})
        self.store = RunStore.create(self.tmp / "state-s", spec)
        seen = {}

        def gate(spec_, repo, cand, client=None):
            seen["cand"] = cand
            return {"status": "OK", "candidate": cand, "analysis_id": "A-1"}
        with mock.patch("noxx.vm.sonar_gate.run_candidate_gate", side_effect=gate):
            out = {s: sc.run_stage(s, {**self.payload(), "runId": "rs"}) for s in ("triage", "reproduce", "repair", "verify")}
        self.assertEqual(seen["cand"], out["repair"]["candidate"])
        self.assertEqual(out["verify"]["product_outcome"], "reproduced and fixed")
        self.assertEqual(out["verify"]["failed_gates"], [])

    def test_U_failed_local_verification_is_never_analysed(self):
        self.vsup.rcs = [[0, 1], [0, 1, 0]]
        with mock.patch("noxx.vm.sonar_gate.run_candidate_gate") as gate:
            out = self.run_all()
        gate.assert_not_called()
        self.assertEqual(out["verify"]["outcome"], "VERIFICATION_FAILED")
        self.assertEqual(out["verify"]["gates"]["sonar_quality_gate"]["status"], "INCOMPLETE")

    def test_U_stage_order_is_enforced(self):
        for stage in ("reproduce", "repair", "verify"):
            with self.subTest(stage), self.assertRaises(sc.StageFailure) as c:
                sc.run_stage(stage, self.payload())
            self.assertEqual(c.exception.kind, "stage_order")

    def test_U_not_reproduced_writes_the_report_and_stops(self):
        self.vsup.rcs = [[0, 0]]
        sc.run_stage("triage", self.payload())
        out = sc.run_stage("reproduce", self.payload())
        self.assertFalse(out["baseline_failed"])
        rep = json.loads((self.store.root / "report.json").read_text())
        self.assertEqual((rep["outcome"], rep["product_outcome"]), ("NOT_REPRODUCED", "couldn't reproduce"))
        with self.assertRaises(sc.StageFailure):
            sc.run_stage("repair", self.payload())
        self.assertEqual(self.rsup.n, 0)

    def test_U_baseline_failure_for_the_wrong_reason_does_not_count(self):
        spec = spec_for(self.repo, self.base, run_id="rx")
        spec["issue"]["expected_failure"] = "KeyError: 'widget'"
        self.store = RunStore.create(self.tmp / "state-x", spec)
        p = {**self.payload(), "runId": "rx"}
        sc.run_stage("triage", p)
        out = sc.run_stage("reproduce", p)
        self.assertFalse(out["baseline_failed"])
        self.assertFalse(out["expected_failure_matched"])

    def test_U_reproducer_mismatch_in_guest_fails_the_stage(self):
        self.vsup.tamper = {ISSUE.reproducer: b"pass\n"}
        sc.run_stage("triage", self.payload())
        with self.assertRaises(sc.StageFailure) as c:
            sc.run_stage("reproduce", self.payload())
        self.assertEqual(c.exception.kind, "reproducer_mismatch")

    def test_U_disabled_provider_is_blocked_explicitly(self):
        spec = spec_for(self.repo, self.base, run_id="rd", provider={"mode": "disabled"})
        self.store = RunStore.create(self.tmp / "state-d", spec)
        p = {**self.payload(), "runId": "rd"}
        sc.run_stage("triage", p)
        sc.run_stage("reproduce", p)
        with self.assertRaises(sc.StageFailure) as c:
            sc.run_stage("repair", p)
        self.assertEqual(c.exception.kind, "provider_unavailable")
        self.assertEqual(self.rsup.n, 0)
        s = sc.summarize(self.store)
        self.assertEqual((s["outcome"], s["product_outcome"]), ("REPAIR_BLOCKED", "reproduced only"))
        self.assertIn("no inference provider", s["reason"])

    def test_U_rejected_change_set_is_an_outcome(self):
        self.rsup.repair = repair_report({"tests/test_stock.py": b"pass\n"})
        out = {s: sc.run_stage(s, self.payload()) for s in ("triage", "reproduce", "repair")}
        self.assertEqual(out["repair"]["candidate_status"], "rejected")
        rep = json.loads((self.store.root / "report.json").read_text())
        self.assertEqual(rep["outcome"], "REPAIR_REJECTED")
        for kw, status in ((dict(truncated=True), "rejected"), (dict(deleted=["README.md"]), "rejected")):
            with self.subTest(kw):
                st = RunStore.create(self.tmp / f"s-{status}-{len(kw)}-{list(kw)[0]}", spec_for(self.repo, self.base))
                st.commit("triage", self.store.load("triage")["outputs"], {})
                st.commit("reproduce", self.store.load("reproduce")["outputs"], {})
                self.rsup.repair = repair_report({"inventory/stock.py": FIXED}, **kw)
                self.assertEqual(sc.stage_repair(st, st.spec()[0], st.spec()[1])["candidate_status"], status)

    def test_U_repair_vm_failures_are_classified(self):
        for err, kind in (("VM did not become ready in 180s", "vm_start_failed"),
                          ("provider not ready: no key", "provider_unavailable"),
                          ("guest wall-clock limit reached", "stage_timeout"),
                          ("console reported a panic", "repair_failed")):
            with self.subTest(kind):
                st = RunStore.create(self.tmp / f"s-{kind}", spec_for(self.repo, self.base))
                st.commit("triage", {"actionable": True, "reproducer_blob": self.blob, "reproducer_sha256": "s"}, {})
                st.commit("reproduce", {"baseline_failed": True}, {})
                self.rsup.raises = [VmError(err)]
                with self.assertRaises(sc.StageFailure) as c:
                    sc.stage_repair(st, st.spec()[0], st.spec()[1])
                self.assertEqual(c.exception.kind, kind)
                self.assertEqual(st.attempt_history()[0]["finished"]["status"], kind)

    def test_U_vm_start_is_retried_once_and_nothing_else_is(self):
        self.vsup.raises = [VmError("VM did not become ready in 60s"), None]
        sc.run_stage("triage", self.payload())
        self.assertTrue(sc.run_stage("reproduce", self.payload())["baseline_failed"])
        self.assertEqual(self.vsup.n, 2)
        for exc, kind in ((VmError("VM did not become ready"), "vm_start_failed"),
                          (VmError("wall-clock limit"), "stage_timeout"),
                          (VmError("guest exited 2"), "vm_failed"),
                          (VmBackendUnavailable("no image"), "vm_start_failed")):
            with self.subTest(kind):
                calls = []

                def fn(_e=exc):
                    calls.append(1)
                    raise _e
                with self.assertRaises(sc.StageFailure) as c:
                    sc._vm_retry_once(fn)
                self.assertEqual(c.exception.kind, kind)
                self.assertEqual(len(calls), 2 if "did not become ready" in str(exc) and
                                 not isinstance(exc, VmBackendUnavailable) else 1)
        with self.assertRaises(sc.Cancelled):
            sc._vm_retry_once(lambda: (_ for _ in ()).throw(VmError("run cancelled")))

    def test_U_cancel_before_a_stage_starts_nothing(self):
        sc.run_stage("triage", self.payload())
        sc.CANCEL.reason = "signal SIGTERM"
        with self.assertRaises(sc.Cancelled):
            sc.run_stage("reproduce", self.payload())
        self.assertEqual(self.vsup.n, 0)

    def test_U_concurrent_execution_of_a_stage_is_refused(self):
        with self.store.stage_lock():
            with self.assertRaises(StageBusy):
                sc.run_stage("triage", self.payload())

    def test_U_recovery_failure_is_a_stage_failure(self):
        self.vsup.recover = mock.Mock(side_effect=VmError("stale VM could not be stopped"))
        with self.assertRaises(sc.StageFailure) as c:
            sc.run_stage("triage", self.payload())
        self.assertEqual(c.exception.kind, "vm_recovery_failed")

    def test_U_provider_modes(self):
        st = self.store
        svc = sc._provider(self.spec, st)
        self.assertEqual(svc.run_budget, st.reserve_request)
        with self.assertRaises(sc.StageFailure) as c:
            sc._provider(spec_for(self.repo, self.base, provider={"mode": "gemini", "model": "gemini-3.8-flash",
                                                                   "key_file": "/nonexistent", "quota_file": "/q"}), st)
        self.assertEqual(c.exception.kind, "spec_invalid")
        with self.assertRaises(sc.StageFailure):
            sc._provider(spec_for(self.repo, self.base, provider={"mode": "paid"}), st)
        key = self.tmp / "k"
        key.write_text("sk-or-v1-" + "0" * 64)
        key.chmod(0o600)
        with mock.patch.object(sc, "_provider", wraps=sc._provider):
            from noxx.vm import provider_broker as pb
            with mock.patch.object(pb.ProviderService, "real", return_value=mock.Mock()) as real:
                sc._provider(spec_for(self.repo, self.base, provider={"mode": "openrouter", "model": MODEL,
                                                                       "key_file": str(key), "quota_file": str(self.tmp / "q")}), st)
                sc._provider(spec_for(self.repo, self.base, provider={"mode": "gemini", "model": "gemini-3.8-flash",
                                                                       "key_file": str(key), "quota_file": str(self.tmp / "q"),
                                                                       "free_tier_no_billing_confirmed": True}), st)
        hosts = [c.args[0].host for c in real.call_args_list]
        self.assertEqual(hosts, ["openrouter.ai", "generativelanguage.googleapis.com"])
        self.assertEqual([c.kwargs["daily_limit"] for c in real.call_args_list], [45, 20])

    def test_U_report_reflects_an_uncertain_attempt(self):
        sc.run_stage("triage", self.payload())
        sc.run_stage("reproduce", self.payload())
        self.store.begin_attempt(1)        # a repair attempt whose process died before recording a result
        s = sc.summarize(self.store)
        self.assertEqual(s["outcome"], "REPAIR_BLOCKED")
        self.assertIn("uncertain", s["reason"])
        self.assertEqual(s["repair_attempts"][0]["status"], "uncertain")


class StageCliEntryTests(Fixture):
    """[U] the operator commands and the stage protocol of `python -m noxx.vm.stage_cli`."""

    def cli(self, *argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                mock.patch.object(sc.CANCEL, "install"):
            rc = sc.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_U_prepare_status_report_and_authorize_replay(self):
        spec = self.tmp / "spec-in.json"
        spec.write_text(json.dumps(spec_for(self.repo, self.base)))
        state = self.tmp / "st"
        rc, out, _ = self.cli("prepare", "--state-dir", str(state), "--spec-json", str(spec))
        self.assertEqual(rc, 0)
        cfg = json.loads(out)
        self.assertEqual(cfg["configPath"], str(state.resolve() / "spec.json"))
        rc, out, _ = self.cli("status", "--state-dir", str(state))
        self.assertEqual((rc, json.loads(out)["outcome"]), (0, "IN_PROGRESS"))
        store = RunStore(state.resolve())
        store.commit("triage", {"actionable": True, "reproducer_blob": self.blob, "reproducer_sha256": "s"}, {})
        store.commit("reproduce", {"baseline_failed": True}, {})
        store.begin_attempt(1)
        rc, out, _ = self.cli("authorize-replay", "--state-dir", str(state), "--attempt", "1", "--by", "operator",
                              "--reason", "the provider was never contacted")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["authorized_by"], "operator")
        rc, out, _ = self.cli("report", "--state-dir", str(state))
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["repair_attempts"][0]["replay_authorized"])
        self.assertEqual(json.loads((state / "report.json").read_text())["run_id"], "r1")

    def test_U_no_command_prints_help(self):
        rc, out, _ = self.cli()
        self.assertEqual(rc, 2)
        self.assertIn("usage", out)

    def test_U_stage_protocol_success_and_failures(self):
        store = RunStore.create(self.tmp / "st", spec_for(self.repo, self.base))
        payload = json.dumps({"issueNumber": ISSUE.id, "configPath": str(store.root / "spec.json"), "runId": "r1"})
        with mock.patch.dict(sc.STAGE_FNS, {"triage": lambda st, sp, sha: st.commit("triage", {"actionable": True}, {})["outputs"]}):
            rc, out, _ = self.cli("--stage", "triage", stdin=payload)
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out)["actionable"])
        for stdin, kind in (("[1]", "spec_invalid"), ("{bad", "internal_error")):
            with self.subTest(kind), mock.patch.dict("os.environ", {"NOXX_STAGE_PROTOCOL_TOKEN": "t0k"}):
                rc, out, err = self.cli("--stage", "triage", stdin=stdin)
                self.assertEqual((rc, out), (5, ""))
                line = next(x for x in err.splitlines() if x.startswith(sc.PROTOCOL_PREFIX))
                got = json.loads(line[len(sc.PROTOCOL_PREFIX):])
                self.assertEqual((got["failure_kind"], got["token"]), (kind, "t0k"))
        (store.root / "spec.json").write_text("{}")   # a tampered pinned spec is a store error, not a crash
        rc, _out, err = self.cli("--stage", "triage", stdin=payload)
        self.assertEqual(rc, 5)
        self.assertIn(sc.PROTOCOL_PREFIX, err)


if __name__ == "__main__":
    unittest.main()
