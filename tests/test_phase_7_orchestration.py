"""Phase 7: durable Omega orchestration of the disposable-VM pipeline.

[U] in-process tests of the run store, stage runner, broker hooks, fixture and the compiled Omega workflow
    (no VM, no network).
[B] REAL Omega (`omega serve`, SQLite store) + disposable VMs + REAL Tirion + the DETERMINISTIC PROVIDER
    FIXTURE (fake model, never real inference), with real SIGKILL interruption and restart. Skipped with the
    reason when the VM backend, guest-v5 or the built Omega project is unavailable.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _phase6_fixture import ISSUE, make_repo  # noqa: E402
from noxx.vm import stage_cli as sc  # noqa: E402
from noxx.vm.provider_fixture import FixtureUpstream  # noqa: E402
from noxx.vm.run_store import (BudgetExhausted, ReplayNotAuthorized, RunStore, StageBusy, StoreCorrupt,  # noqa: E402
                               canonical, seal)
from noxx.vm.tirion_pipeline import classify_product  # noqa: E402

MODEL = "z-ai/glm-5.3:free"
NODE = shutil.which("node", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")


def spec_for(repo: Path, base: str, run_id: str = "r1", **kw) -> dict:
    s = {"v": 1, "run_id": run_id, "repo": str(repo), "baseline": base,
         "issue": {"id": ISSUE.id, "title": ISSUE.title, "body": ISSUE.body, "reproducer": ISSUE.reproducer,
                   "tests": list(ISSUE.tests), "protected": list(ISSUE.protected)},
         "provider": {"mode": "fixture", "fixture": "issue7-fix", "model": MODEL},
         "budget": {"max_requests": 5}, "max_repair_attempts": 1}
    s.update(kw)
    return s


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory(prefix="p7u-")
        self.addCleanup(self.d.cleanup)
        self.tmp = Path(self.d.name)
        self.repo, self.base = make_repo(self.tmp / "w")
        self.spec = spec_for(self.repo, self.base)
        self.store = RunStore.create(self.tmp / "state", self.spec)
        sc.CANCEL.reason = None
        self.addCleanup(setattr, sc.CANCEL, "reason", None)

    def payload(self, **kw):
        p = {"issueNumber": ISSUE.id, "configPath": str(self.store.root / "spec.json"), "runId": "r1"}
        p.update(kw)
        return p


class RunStoreTests(Base):
    """[U] durable checkpoints fail closed."""

    def test_U_spec_is_pinned_and_tamper_fails_closed(self):
        self.assertEqual(self.store.spec()[0]["run_id"], "r1")
        p = self.store.root / "spec.json"
        os.chmod(p, 0o600)
        data = json.loads(p.read_text())
        data["issue"]["reproducer"] = "tests/test_stock.py"        # substitute a different reproducer
        p.write_text(json.dumps(data))
        with self.assertRaises(StoreCorrupt):
            self.store.spec()

    def test_U_loose_permissions_fail_closed(self):
        os.chmod(self.store.root / "spec.json", 0o644)
        with self.assertRaises(StoreCorrupt):
            self.store.spec()
        os.chmod(self.store.root / "spec.json", 0o600)
        os.chmod(self.store.root, 0o755)
        with self.assertRaises(StoreCorrupt):
            self.store.spec()
        os.chmod(self.store.root, 0o700)

    def test_U_records_are_sealed_chained_exclusive(self):
        t = self.store.commit("triage", {"actionable": True}, {})
        self.assertEqual(self.store.load("triage"), t)
        with self.assertRaises(StoreCorrupt):           # a completed stage is never overwritten
            self.store.commit("triage", {"actionable": False}, {})
        with self.assertRaises(StoreCorrupt):           # no skipping ahead
            self.store.commit("repair", {}, {})
        r = self.store.commit("reproduce", {"baseline_failed": True}, {})
        self.assertEqual(r["prev_record_sha256"], t["record_sha256"])
        # an edited record (hash no longer matches) is corruption
        p = self.store.stages / "reproduce.json"
        rec = json.loads(p.read_text())
        rec["outputs"]["baseline_failed"] = False
        os.chmod(p, 0o600)
        p.write_text(json.dumps(rec))
        with self.assertRaises(StoreCorrupt):
            self.store.load("reproduce")
        # a re-sealed record that does not chain to the triage record is corruption too
        rec["prev_record_sha256"] = "0" * 64
        p.write_text(canonical(seal(rec)).decode())
        with self.assertRaises(StoreCorrupt):
            self.store.load("reproduce")

    def test_U_record_from_another_run_is_refused(self):
        other = RunStore.create(self.tmp / "other", spec_for(self.repo, self.base, run_id="r2"))
        other.commit("triage", {"actionable": True}, {})
        shutil.copy(other.stages / "triage.json", self.store.stages / "triage.json")
        os.chmod(self.store.stages / "triage.json", 0o600)
        with self.assertRaises(StoreCorrupt):
            self.store.load("triage")

    def test_U_request_budget_persists_across_instances_and_attempts(self):
        self.assertEqual(self.store.reserve_request(), 1)
        self.assertEqual(RunStore(self.store.root).reserve_request(), 2)   # a "restarted" process
        for _ in range(3):
            RunStore(self.store.root).reserve_request()
        with self.assertRaises(BudgetExhausted):
            self.store.reserve_request()
        self.assertEqual(self.store.budget()["used"], 5)
        (self.store.root / "budget.json").write_text("{corrupt")
        with self.assertRaises(StoreCorrupt):
            self.store.reserve_request()

    def test_U_interrupted_attempt_needs_authorization_before_replay(self):
        n = self.store.begin_attempt(1)            # then the process "dies": no result recorded
        with self.assertRaises(ReplayNotAuthorized) as c:
            RunStore(self.store.root).begin_attempt(1)
        self.assertIn("uncertain", str(c.exception))
        self.store.authorize_replay(n, "operator", "test")
        self.assertEqual(self.store.begin_attempt(1), 2)
        self.store.finish_attempt(2, "provider_rate_limited", 3, {})
        with self.assertRaises(ReplayNotAuthorized):   # requests were sent: no silent replay
            self.store.begin_attempt(1)

    def test_U_attempt_that_sent_nothing_does_not_need_authorization(self):
        n = self.store.begin_attempt(1)
        self.store.finish_attempt(n, "vm_start_failed", 0, {})
        self.assertEqual(self.store.begin_attempt(1), 2)
        self.store.finish_attempt(2, "completed", 3, {})
        with self.assertRaises(StoreCorrupt):         # completed without a repair record
            self.store.begin_attempt(1)
        with self.assertRaises(StoreCorrupt):
            self.store.authorize_replay(2, "operator", "nothing to replay")

    def test_U_concurrent_stage_execution_is_refused(self):
        with self.store.stage_lock():
            with self.assertRaises(StageBusy):
                with RunStore(self.store.root).stage_lock():
                    pass


class StageRunnerTests(Base):
    """[U] idempotent stages, binding, failure classification, cancellation."""

    def test_U_completed_stage_is_reused_without_re_execution(self):
        calls = []

        def fake(store, spec, sha):
            calls.append(1)
            return store.commit("triage", {"actionable": True, "x": 1}, {})["outputs"]
        with mock.patch.dict(sc.STAGE_FNS, {"triage": fake}):
            a = sc.run_stage("triage", self.payload())
            b = sc.run_stage("triage", self.payload())
        self.assertEqual(len(calls), 1)
        self.assertFalse(a["reused_checkpoint"])
        self.assertTrue(b["reused_checkpoint"])
        self.assertEqual(a["record_sha256"], b["record_sha256"])

    def test_U_workflow_input_must_match_the_pinned_spec(self):
        for kw in ({"runId": "other"}, {"issueNumber": 8}, {"configPath": "spec.json"},
                   {"configPath": str(self.tmp / "x" / "other.json")}):
            with self.assertRaises(sc.StageFailure) as c:
                sc.load_run(self.payload(**kw))
            self.assertEqual(c.exception.kind, "spec_invalid")

    def test_U_failure_protocol_is_authenticated_and_non_retryable(self):
        env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src"), "NOXX_STAGE_PROTOCOL_TOKEN": "tok-123"}
        # Exactly as omega/src/workflow.ts spawns a stage: `python -m noxx.vm.stage_cli`, PYTHONPATH=src, cwd=root.
        # (No -I: it would ignore PYTHONPATH and only pass where Noxx happens to be pip-installed.)
        p = subprocess.run([sys.executable, "-m", "noxx.vm.stage_cli", "--stage", "triage"], cwd=str(ROOT),
                           input=json.dumps(self.payload(runId="forged")), capture_output=True, text=True, env=env,
                           timeout=60)
        self.assertEqual(p.returncode, 5)
        self.assertEqual(p.stdout, "")
        line = [ln for ln in p.stderr.splitlines() if ln.startswith(sc.PROTOCOL_PREFIX)][0]
        err = json.loads(line[len(sc.PROTOCOL_PREFIX):])
        self.assertEqual((err["failure_kind"], err["token"], err["exit_code"]), ("spec_invalid", "tok-123", 5))

    def test_U_vm_backend_unavailable_is_vm_start_failed(self):
        empty = self.tmp / "no-vm"
        empty.mkdir()
        spec = spec_for(self.repo, self.base, run_id="r9", vm_dir=str(empty))
        st = RunStore.create(self.tmp / "s9", spec)
        with self.assertRaises(sc.StageFailure) as c:
            sc.run_stage("triage", {"issueNumber": ISSUE.id, "configPath": str(st.root / "spec.json"), "runId": "r9"})
        self.assertEqual(c.exception.kind, "vm_start_failed")

    def _prime(self):
        self.store.commit("triage", {"actionable": True, "reproducer_blob": "b" * 40, "reproducer_sha256": "s" * 64}, {})
        self.store.commit("reproduce", {"baseline_failed": True}, {})

    def _repair_with(self, result: dict, spend: int = 0, during=None):
        class Pipe:
            def repair(_s, issue, base):
                for _ in range(spend):
                    self.store.reserve_request()
                if during:
                    during()
                return result
        fake_sup = mock.Mock(pins={"image": "guest-v5"})
        with mock.patch.object(sc, "_pipeline", return_value=(Pipe(), fake_sup, fake_sup)):
            return sc.stage_repair(self.store, self.spec, self.store.spec()[1])

    def test_U_provider_failures_are_classified_and_recorded(self):
        self._prime()
        for violation, kind in (("upstream_rate_limited", "provider_rate_limited"),
                                ("run_request_budget_exhausted", "request_budget_exhausted"),
                                ("output_token_budget_exhausted", "token_budget_exhausted"),
                                ("upstream_auth_failed", "provider_auth_failed"),
                                ("nonzero_reported_cost", "provider_cost_violation")):
            with self.subTest(violation=violation):
                st = RunStore.create(self.tmp / f"s-{violation}", spec_for(self.repo, self.base, run_id="r1"))
                st.commit("triage", {"actionable": True, "reproducer_blob": "b" * 40, "reproducer_sha256": "s" * 64}, {})
                st.commit("reproduce", {"baseline_failed": True}, {})
                self.store = st
                with self.assertRaises(sc.StageFailure) as c:
                    self._repair_with({"status": "failed", "error": f"provider broker violation: {violation}",
                                       "provider": {"violation": violation}}, spend=2)
                self.assertEqual(c.exception.kind, kind)
                fin = st.attempt_history()[0]["finished"]
                self.assertEqual((fin["status"], fin["requests_sent"]), (kind, 2))
                self.assertIsNone(st.load("repair"))     # nothing committed: a later attempt needs authorization
                summ = sc.summarize(st)
                self.assertEqual((summ["outcome"], summ["product_outcome"]), ("REPAIR_BLOCKED", "reproduced only"))
                with self.assertRaises(ReplayNotAuthorized):
                    st.begin_attempt(1)

    def test_U_cancellation_records_an_interrupted_attempt(self):
        self._prime()
        sup = mock.Mock()
        sc.CANCEL.supervisors[:] = [sup]
        with self.assertRaises(sc.Cancelled):
            self._repair_with({"status": "failed", "error": "cancelled: supervisor shutting down", "provider": {}},
                              spend=1, during=lambda: sc.CANCEL.trip("signal SIGTERM"))
        sup.cancel.set.assert_called()
        fin = self.store.attempt_history()[0]["finished"]
        self.assertEqual((fin["status"], fin["requests_sent"]), ("interrupted", 1))

    def test_U_agent_without_change_is_an_outcome_not_a_failure(self):
        self._prime()
        out = self._repair_with({"status": "no_change", "changed": {}, "claims": {"final_text": "Fixed!"},
                                 "provider": {}, "vm_run": "v1"})
        self.assertFalse(out["candidate_ready"])
        rep = json.loads((self.store.root / "report.json").read_text())
        self.assertEqual((rep["outcome"], rep["product_outcome"]), ("REPAIR_FAILED", "reproduced only"))

    def test_U_candidate_must_be_bound_to_baseline_and_reproducer(self):
        from noxx.git_ops import _ls_tree_full, build_candidate_commit
        blob = _ls_tree_full(self.repo, self.base)[ISSUE.reproducer][1]
        ok = build_candidate_commit(self.repo, self.base, {"inventory/stock.py": ("100644", b"x = 1\n")})
        sc._check_candidate_binding(self.repo, self.base, ok, ISSUE.reproducer, blob)
        evil = build_candidate_commit(self.repo, self.base, {ISSUE.reproducer: ("100644", b"pass\n")})
        with self.assertRaises(sc.StageFailure) as c:
            sc._check_candidate_binding(self.repo, self.base, evil, ISSUE.reproducer, blob)
        self.assertEqual(c.exception.kind, "invalid_candidate")
        grandchild = build_candidate_commit(self.repo, ok, {"inventory/stock.py": ("100644", b"x = 2\n")})
        with self.assertRaises(sc.StageFailure):
            sc._check_candidate_binding(self.repo, self.base, grandchild, ISSUE.reproducer, blob)

    def test_U_outcome_classification(self):
        ok_gates = {"baseline_reproducer_failed": True, "reproducer_unchanged": True,
                    "reproducer_passes_on_candidate": True, "existing_tests_pass": True,
                    "candidate_provenance_verified": True}
        self.assertEqual(classify_product("FIXED_VERIFIED", {**ok_gates, "sonar_quality_gate": sc.sonar_gate({}, "c")}),
                         "reproduced only")
        self.assertEqual(classify_product("FIXED_VERIFIED", {**ok_gates, "sonar_quality_gate": {"status": "OK"}}),
                         "reproduced and fixed")
        self.assertEqual(classify_product("FIXED_VERIFIED", {**ok_gates, "existing_tests_pass": False,
                                                             "sonar_quality_gate": {"status": "OK"}}), "reproduced only")
        self.assertEqual(classify_product("NOT_REPRODUCED", {}), "couldn't reproduce")
        self.assertEqual(classify_product("VERIFICATION_FAILED", {"sonar_quality_gate": {"status": "OK"}}), "reproduced only")

    def test_U_sonar_result_binds_only_to_the_exact_candidate(self):
        from noxx.models import SonarResult
        good = SonarResult(executed=True, passed=True, status="OK", analysis_id="A1", revision="c" * 40)
        self.assertEqual(sc.sonar_gate({}, "c" * 40, good)["status"], "OK")
        self.assertEqual(sc.sonar_gate({}, "d" * 40, good)["status"], "INCOMPLETE")       # other revision
        self.assertEqual(sc.sonar_gate({}, "c" * 40, SonarResult(executed=True, passed=True, status="OK",
                                                                 revision="c" * 40))["status"], "INCOMPLETE")
        self.assertEqual(sc.sonar_gate({}, "c" * 40, SonarResult(executed=True, passed=False, status="ERROR",
                                                                 analysis_id="A", revision="c" * 40))["status"],
                         "INCOMPLETE")
        self.assertEqual(sc.sonar_gate({}, "c" * 40)["status"], "INCOMPLETE")

    def test_U_signal_trips_cancellation_of_all_supervisors(self):
        c = sc._Cancel()
        a, b = mock.Mock(), mock.Mock()
        c.supervisors[:] = [a, b]
        c._on_signal(15, None)
        a.cancel.set.assert_called_once()
        b.cancel.set.assert_called_once()
        with self.assertRaises(sc.Cancelled):
            c.check()


class FixtureAndBrokerTests(unittest.TestCase):
    """[U] deterministic fixture and the broker's persistent-budget and auth-failure rules."""

    def test_U_fixture_is_deterministic_from_the_conversation(self):
        up = FixtureUpstream("issue7-fix", MODEL)

        def call(n_tools):
            msgs = [{"role": "user", "content": "x"}] + [{"role": "tool", "content": "r"}] * n_tools
            return b"".join(up.post("/x", {}, json.dumps({"messages": msgs}).encode(), timeout=1).chunks())
        self.assertIn(b"read_slice", call(0))
        self.assertIn(b"apply_patch", call(1))
        self.assertIn(b"inclusive", call(2))
        fresh = FixtureUpstream("issue7-fix", MODEL)   # another process, same conversation -> same reply
        self.assertEqual(call(1), b"".join(fresh.post("/x", {}, json.dumps(
            {"messages": [{"role": "user", "content": "x"}, {"role": "tool", "content": "r"}]}).encode(), timeout=1).chunks()))
        r = FixtureUpstream("rate-limited", MODEL).post("/x", {}, b"{}", timeout=1)
        self.assertEqual((r.status, r.rate_headers), (429, {"Retry-After": "1"}))
        self.assertEqual(FixtureUpstream("auth-failed", MODEL).post("/x", {}, b"{}", timeout=1).status, 401)
        with self.assertRaises(ValueError):
            FixtureUpstream("silent-success", MODEL)

    def _client(self, svc):
        from test_phase_6_provider import Client
        c = Client(svc)
        self.addCleanup(c.close)
        return c

    def _svc(self, script):
        from noxx.vm.provider_broker import Budget, ProviderService, openrouter_free
        return ProviderService(openrouter_free(MODEL, None), Budget(min_interval=0.0), upstream=FixtureUpstream(script, MODEL),
                               mode="fake", quota=None, key_loader=lambda: "k")

    def test_U_persistent_budget_refusal_stops_before_the_upstream(self):
        from test_phase_6_provider import body
        svc = self._svc("issue7-fix")
        svc.run_budget = mock.Mock(side_effect=BudgetExhausted("run request budget exhausted"))
        c = self._client(svc)
        self.assertEqual(c.request(body())[-1]["code"], "run_request_budget_exhausted")
        self.assertEqual(svc.upstream.calls, 0)

    def test_U_upstream_auth_failure_fails_closed_immediately(self):
        from test_phase_6_provider import body
        svc = self._svc("auth-failed")
        c = self._client(svc)
        self.assertEqual(c.request(body())[-1]["type"], "end")
        self.assertEqual(c.frames()[-1]["code"], "upstream_auth_failed")
        self.assertEqual(c.broker.violation, "upstream_auth_failed")


@unittest.skipIf(NODE is None or not (ROOT / "omega" / "dist" / "workflow.js").is_file(), "node or omega/dist missing")
class OmegaWorkflowGraphTests(unittest.TestCase):
    """[U] the compiled VM workflow is loadable by Omega Studio and cannot retry on its own."""

    def test_U_vm_workflow_graph_is_plain_json_idempotent_and_never_retried(self):
        js = f"""
const m = await import({json.dumps(str(ROOT / "omega" / "dist" / "workflow.js"))});
const w = m.vmIssuePipelineWorkflow;
const fns = []; JSON.stringify(w.workflow, (k, v) => {{ if (typeof v === "function") fns.push(k); return v; }});
const tools = Object.fromEntries(w.tools.map((t) => [t.name, t.annotations]));
const retries = w.workflow.nodes.filter((n) => n.kind === "tool").map((n) => [n.id, n.config?.retry?.maxAttempts ?? null, typeof n.retryOn]);
console.log(JSON.stringify({{ fns, tools, retries, edges: w.workflow.edges.map((e) => [e.source, e.target, e.kind ?? null]) }}));
"""
        p = subprocess.run([NODE, "--input-type=module", "-e", js], capture_output=True, text=True, timeout=60,
                           env={"PATH": "/opt/homebrew/bin:/usr/bin:/bin"})
        self.assertEqual(p.returncode, 0, p.stderr)
        g = json.loads(p.stdout)
        self.assertEqual(g["fns"], [])                                    # Studio requires a JSON graph
        self.assertEqual(sorted(g["tools"]), ["noxx_vm_repair", "noxx_vm_reproduce", "noxx_vm_triage", "noxx_vm_verify"])
        self.assertTrue(all(a["idempotent"] is True for a in g["tools"].values()))
        self.assertEqual({r[0]: r[1:] for r in g["retries"]},
                         {s: [1, "undefined"] for s in ("triage", "reproduce", "repair", "verify")})
        self.assertIn(["repair", "verify", "branch"], g["edges"])
        manifest = json.loads((ROOT / "omega" / "omega.studio.json").read_text())
        self.assertIn({"id": "noxx-vm-issue-pipeline", "kind": "workflow",
                       "label": "Noxx VM Issue Pipeline (disposable VMs, real Tirion)", "module": "./src/workflow.ts",
                       "export": "vmIssuePipelineWorkflow"}, manifest["entries"])


def _real_omega_ready() -> str | None:
    if NODE is None or not (ROOT / "omega" / "node_modules" / ".bin" / "omega").exists():
        return "Omega CLI (omega/node_modules) not installed"
    if not (ROOT / ".venv" / "bin" / "python").exists():
        return "repository .venv missing (the Omega worker runs stages with it)"
    try:
        from noxx.vm.supervisor import VmSupervisor, load_pins
        VmSupervisor().check_available()
        VmSupervisor(pins=load_pins("tirion")).check_available()
    except Exception as e:  # noqa: BLE001
        return f"VM backend / guest-v5 not provisioned: {type(e).__name__}"
    return None


@unittest.skipIf(_real_omega_ready() is not None, _real_omega_ready() or "")
class RealOmegaInterruptionTests(unittest.TestCase):
    """[B] real Omega server + VMs + real Tirion + FAKE provider fixture; real SIGKILL and restart."""

    def scenario(self, name: str) -> dict:
        d = tempfile.mkdtemp(prefix="p7b-")
        self.addCleanup(shutil.rmtree, d, True)
        out = Path(d) / "run"
        p = subprocess.run([str(ROOT / ".venv" / "bin" / "python"), "-I", "-B", str(ROOT / "scripts" / "phase7_omega_demo.py"),
                            "--out", str(out), "--scenario", name], capture_output=True, text=True, timeout=1500,
                           env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())})
        self.assertEqual(p.returncode, 0, p.stdout[-3000:] + p.stderr[-3000:])
        ev = json.loads((out / "evidence.json").read_text())
        self.assertEqual(ev["vm_after"], {"runs": [], "ledger": [], "vz_processes": 0})   # clean teardown
        self.assertTrue(ev["duplicate_dispatch"]["same_run"])                            # Idempotency-Key honoured
        return ev

    @staticmethod
    def steps(snap: dict) -> dict:
        r = snap["omega_run"]
        r = r.get("run", r)
        return {s.get("nodeId"): s.get("status") for s in r["steps"]}, r["status"]

    def test_B_kill_during_repair_resumes_without_unauthorized_replay(self):
        ev = self.scenario("kill-during-repair")
        used_at_kill = ev["before_kill"]["budget"]["used"]
        self.assertGreaterEqual(used_at_kill, 2)
        self.assertEqual(self.steps(ev["after_restart"])[1], "interrupted")            # Omega's own durable state
        steps, status = self.steps(ev["after_continue"])
        self.assertEqual((status, steps["repair"]), ("failed", "failed"))
        self.assertEqual(ev["after_continue"]["budget"]["used"], used_at_kill)        # no request was replayed
        steps, status = self.steps(ev["after_rerun"])
        self.assertEqual(status, "succeeded")
        s = ev["noxx_summary"]
        self.assertEqual((s["outcome"], s["product_outcome"], s["real_inference"]), ("FIXED_VERIFIED", "reproduced only", False))
        self.assertEqual([a["status"] for a in s["repair_attempts"]], ["uncertain", "completed"])
        self.assertTrue(s["repair_attempts"][0]["replay_authorized"])
        self.assertEqual(s["budget"]["used"], used_at_kill + s["repair_attempts"][1]["requests_sent"])  # persisted

    def test_B_rate_limited_provider_fails_once_without_omega_retry(self):
        ev = self.scenario("rate-limited")
        steps, status = self.steps(ev["final"])
        self.assertEqual((status, steps["repair"]), ("failed", "failed"))
        self.assertEqual(ev["final"]["budget"]["used"], 3)                            # breaker after 3 x 429
        att = ev["final"]["attempts"]
        self.assertEqual(len(att), 1)
        self.assertEqual(att[0]["finished"]["status"], "provider_rate_limited")


if __name__ == "__main__":
    unittest.main()
