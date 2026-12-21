"""Phase 8: one canonical execution path, a candidate-bound SonarQube gate and real GitHub issue intake.

[U] in-process tests only: no VM, no network. `gh`, the scanner and the Sonar API are replaced by local fakes.
The real Omega + VM paths are covered by tests/test_phase_7_orchestration.py [B] and the Phase 8 report's
recorded runs.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _phase6_fixture import ISSUE, make_repo  # noqa: E402
from noxx import cli  # noqa: E402
from noxx.config import SonarQubeConfig  # noqa: E402
from noxx.git_ops import _ls_tree_full, build_candidate_commit  # noqa: E402
from noxx.models import SonarResult  # noqa: E402
from noxx.sandbox import SandboxRunner  # noqa: E402
from noxx.sonarqube import SonarQubeClient  # noqa: E402
from noxx.vm import night_shift as ns  # noqa: E402
from noxx.vm import sonar_gate as sg  # noqa: E402
from noxx.vm import stage_cli as sc  # noqa: E402
from noxx.vm.run_store import RunStore, StoreCorrupt  # noqa: E402
from noxx.vm.tirion_pipeline import classify_product, failed_gates  # noqa: E402

OK_GATES = {"baseline_reproducer_failed": True, "reproducer_unchanged": True, "reproducer_passes_on_candidate": True,
            "existing_tests_pass": True, "candidate_provenance_verified": True}


class Tmp(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(prefix="p8u-")
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)


# ---- 1. one canonical path; the CLI cannot bypass VM isolation ------------------------------------------------
class CliIsolationTests(Tmp):
    def test_U_legacy_commands_refuse_before_config_pipeline_or_tirion(self):
        for argv in (["run-one", "--issue", "1"], ["run-queue"], ["resume"]):
            with self.subTest(argv=argv), \
                    mock.patch.object(cli, "load_config", side_effect=AssertionError("config read")), \
                    mock.patch.object(cli, "_build_pipeline", side_effect=AssertionError("pipeline built")), \
                    mock.patch.object(cli, "TirionCliRunner", side_effect=AssertionError("host tirion")):
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = cli.main([*argv, "--config", str(self.tmp / "absent.toml")])
                self.assertEqual(rc, 2)
                self.assertIn("night-shift", err.getvalue())

    def test_U_no_config_environment_or_argument_re_enables_the_legacy_pipeline(self):
        toml = self.tmp / "noxx.toml"
        toml.write_text('[cli]\nlegacy_host_pipeline = true\n[tirion]\nhost_execution = "test-double"\n')
        env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT / "src"),
               "NOXX_LEGACY_HOST_PIPELINE_FOR_TESTS": "1", "_LEGACY_HOST_PIPELINE_FOR_TESTS": "True"}
        p = subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]);"
                            "from noxx.cli import main; raise SystemExit(main(sys.argv[2:]))", str(ROOT / "src"),
                            "run-one", "--issue", "1", "--config", str(toml)],
                           env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("disabled", p.stderr)
        from noxx.config import load_config
        self.assertEqual(load_config(toml).tirion.host_execution, "refuse")

    def test_U_omega_project_serves_only_the_vm_workflow(self):
        manifest = json.loads((ROOT / "omega" / "omega.studio.json").read_text())
        wf = [e for e in manifest["entries"] if e["kind"] == "workflow"]
        self.assertEqual([(e["id"], e["export"]) for e in wf], [("noxx-vm-issue-pipeline", "vmIssuePipelineWorkflow")])
        src = (ROOT / "omega" / "src" / "workflow.ts").read_text()
        vm_part = src[src.index("export const vmIssuePipelineWorkflow"):]
        self.assertNotIn('"noxx.stage_cli"', vm_part.split("});", 1)[0])
        tool_src = src[src.index("function vmStageTool"):src.index("export const vmIssuePipelineWorkflow")]
        self.assertIn('"noxx.vm.stage_cli"', tool_src)          # every VM step runs the VM stage runner

    def test_U_vm_stage_runner_has_no_host_tirion_path(self):
        text = (ROOT / "src" / "noxx" / "vm" / "stage_cli.py").read_text()
        for forbidden in ("tirion_runner", "TirionCliRunner", "noxx.pipeline", "SandboxRunner("):
            self.assertNotIn(forbidden, text)

    def test_U_night_shift_command_is_wired_to_the_vm_driver(self):
        with mock.patch.object(ns, "main", return_value=7) as m:
            self.assertEqual(cli.main(["night-shift", "status", "--state-dir", "x"]), 7)
        m.assert_called_once_with(["status", "--state-dir", "x"])


# ---- 2. SonarQube bound to the exact candidate ---------------------------------------------------------------
def fake_scanner(tmp: Path, revision_echo_file: Path) -> Path:
    s = tmp / "fake-sonar-scanner.py"
    s.write_text(
        f"#!{sys.executable}\nimport pathlib, sys, json\n"
        f"pathlib.Path({str(revision_echo_file)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        "for a in sys.argv[1:]:\n"
        "    if a.startswith('-Dsonar.scanner.metadataFilePath='):\n"
        "        p = pathlib.Path(a.split('=', 1)[1]); p.parent.mkdir(parents=True, exist_ok=True)\n"
        "        p.write_text('projectKey=proj\\nserverUrl=http://localhost:9000\\nceTaskId=ce-1\\n')\n")
    s.chmod(0o755)
    return s


class _Resp:
    def __init__(self, d: dict[str, Any]) -> None:
        self.d = json.dumps(d).encode()

    def read(self) -> bytes:
        return self.d

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None


class SonarBindingTests(Tmp):
    def setUp(self):
        super().setUp()
        self.repo, self.base = make_repo(self.tmp / "w")
        self.cand = build_candidate_commit(self.repo, self.base, {"inventory/stock.py": ("100644", b"X = 1\n")})
        self.argv_file = self.tmp / "argv.json"

    def client(self, ce_revision: str, gate: str = "OK") -> tuple[SonarQubeClient, Any]:
        cfg = SonarQubeConfig(enabled=True, host_url="http://localhost:9000", project_key="proj",
                              scanner_binary=str(fake_scanner(self.tmp, self.argv_file)), token_env="P8_TEST_SONAR_TOKEN")

        def urlopen(req, timeout=30):
            if "/api/ce/task" in req.full_url:
                return _Resp({"task": {"id": "ce-1", "status": "SUCCESS", "analysisId": "AN-1", "componentKey": "proj",
                                       "revision": ce_revision}})
            # Phase 8.1: a gate is only OK if it evaluated at least one condition.
            return _Resp({"projectStatus": {"status": gate, "conditions": [
                {"metricKey": "new_violations", "status": gate, "comparator": "GT", "errorThreshold": "0",
                 "actualValue": "0" if gate == "OK" else "1"}]}})
        return SonarQubeClient(cfg, sandbox=SandboxRunner(self.tmp / "sb", require_os_sandbox=False)), urlopen

    def run_client(self, ce_revision: str, gate: str = "OK") -> SonarResult:
        c, urlopen = self.client(ce_revision, gate)
        src = self.tmp / f"src-{ce_revision[:6]}-{gate}"
        sg.materialize_commit(self.repo, self.cand, src)
        with mock.patch.dict(os.environ, {"P8_TEST_SONAR_TOKEN": "sqp_test"}), \
                mock.patch("urllib.request.urlopen", side_effect=urlopen):
            return c.check_quality_gate(worktree_dir=src, branch_name="", scm_revision=self.cand)

    def test_U_scan_pins_the_candidate_revision_and_binds_its_analysis(self):
        res = self.run_client(self.cand)
        argv = json.loads(self.argv_file.read_text())
        self.assertIn(f"-Dsonar.scm.revision={self.cand}", argv)
        self.assertIn("-Dsonar.scm.disabled=true", argv)
        self.assertEqual((res.status, res.analysis_id, res.revision, res.passed), ("OK", "AN-1", self.cand, True))
        bound = sc.bind_sonar_result(res, self.cand)
        self.assertEqual((bound["status"], bound["analysis_id"], bound["ce_task_id"]), ("OK", "AN-1", "ce-1"))

    def test_U_stale_or_mismatched_analysis_is_rejected(self):
        res = self.run_client(self.base)          # the server reports a different (e.g. the baseline's) revision
        self.assertEqual((res.status, res.passed), ("REVISION_MISMATCH", False))
        self.assertEqual(sc.bind_sonar_result(res, self.cand)["status"], "INCOMPLETE")
        res = self.run_client("")                 # no revision reported at all
        self.assertEqual(res.status, "REVISION_MISMATCH")
        stale = SonarResult(executed=True, passed=True, status="OK", analysis_id="OLD", revision=self.base)
        self.assertEqual(sc.bind_sonar_result(stale, self.cand)["status"], "INCOMPLETE")
        self.assertEqual(SonarQubeClient(SonarQubeConfig(enabled=True, project_key="p")).check_quality_gate(
            worktree_dir=self.tmp, branch_name="", scm_revision="abc123").status, "REVISION_INVALID")

    def test_U_failed_quality_gate_is_failed_not_incomplete_and_never_fixed(self):
        res = self.run_client(self.cand, gate="ERROR")
        self.assertFalse(res.passed)
        c, urlopen = self.client(self.cand, gate="ERROR")
        spec = {"sonar": {"enabled": True, "host_url": "http://localhost:9000", "project_key": "proj"}}
        with mock.patch.dict(os.environ, {"P8_TEST_SONAR_TOKEN": "sqp_test"}), \
                mock.patch("urllib.request.urlopen", side_effect=urlopen):
            gate = sg.run_candidate_gate(spec, self.repo, self.cand, client=c, work_root=self.tmp)
        self.assertEqual(gate["status"], "FAILED")
        self.assertEqual(classify_product("FIXED_VERIFIED", {**OK_GATES, "sonar_quality_gate": gate}), "reproduced only")
        self.assertTrue(any(x.startswith("sonar_quality_gate FAILED") for x in failed_gates("FIXED_VERIFIED",
                                                                                            {**OK_GATES, "sonar_quality_gate": gate})))

    def test_U_bound_ok_gate_is_the_only_way_to_reproduced_and_fixed(self):
        c, urlopen = self.client(self.cand)
        spec = {"sonar": {"enabled": True, "host_url": "http://localhost:9000", "project_key": "proj"}}
        with mock.patch.dict(os.environ, {"P8_TEST_SONAR_TOKEN": "sqp_test"}), \
                mock.patch("urllib.request.urlopen", side_effect=urlopen):
            gate = sg.run_candidate_gate(spec, self.repo, self.cand, client=c, work_root=self.tmp)
        self.assertEqual((gate["status"], gate["analysis_id"], gate["candidate"]), ("OK", "AN-1", self.cand))
        self.assertEqual(gate["materialized"]["commit"], self.cand)
        self.assertEqual(classify_product("FIXED_VERIFIED", {**OK_GATES, "sonar_quality_gate": gate}), "reproduced and fixed")
        for k in OK_GATES:
            with self.subTest(missing=k):
                self.assertEqual(classify_product("FIXED_VERIFIED", {**OK_GATES, k: False, "sonar_quality_gate": gate}),
                                 "reproduced only")
        self.assertEqual(list(self.tmp.glob("noxx-sonar-cand-*")), [])      # the materialized copy is removed

    def test_U_interrupted_or_erroring_analysis_is_incomplete_and_cleaned_up(self):
        class Boom:
            def check_quality_gate(self, **kw):
                raise TimeoutError("scanner interrupted")
        spec = {"sonar": {"enabled": True, "host_url": "http://localhost:9000", "project_key": "proj"}}
        gate = sg.run_candidate_gate(spec, self.repo, self.cand, client=Boom(), work_root=self.tmp)
        self.assertEqual(gate["status"], "INCOMPLETE")
        self.assertIn("TimeoutError", gate["reason"])
        self.assertEqual(list(self.tmp.glob("noxx-sonar-cand-*")), [])

    def test_U_unconfigured_or_unaccepted_scanner_is_incomplete(self):
        self.assertEqual(sc.sonar_gate({}, self.cand, repo=self.repo)["status"], "INCOMPLETE")
        gate = sg.run_candidate_gate({"sonar": {"enabled": True, "host_url": "http://localhost:9000", "project_key": "p"}},
                                     self.repo, self.cand)
        self.assertEqual(gate["status"], "INCOMPLETE")
        self.assertIn("accept_best_effort_scanner_forking", gate["reason"])

    def test_U_materialization_is_exact_and_refuses_unsafe_trees(self):
        dest = self.tmp / "m"
        man = sg.materialize_commit(self.repo, self.cand, dest)
        self.assertEqual((dest / "inventory" / "stock.py").read_bytes(), b"X = 1\n")
        self.assertFalse((dest / ".git").exists())
        self.assertEqual(man["files"], len(_ls_tree_full(self.repo, self.cand)))
        link = build_candidate_commit(self.repo, self.base, {"evil": ("120000", b"/etc/passwd")})
        man = sg.materialize_commit(self.repo, link, self.tmp / "m2")
        self.assertEqual(man["skipped_non_regular"], ["evil"])
        self.assertFalse((self.tmp / "m2" / "evil").exists())
        for bad in ("../x", "/abs", "a/.git/config", ".git/hooks/x"):
            with self.assertRaises(sg.MaterializeError):
                sg._safe_rel(bad)
        with self.assertRaises(FileExistsError):
            sg.materialize_commit(self.repo, self.cand, dest)     # never writes into an existing directory


# ---- 3. outcome rules ------------------------------------------------------------------------------------------
class OutcomeTests(unittest.TestCase):
    def test_U_baseline_must_fail_for_the_expected_reason(self):
        assertion = {"rc": 1, "output_tail": "FAIL: test_x\nAssertionError: ValueError not raised\nFAILED (failures=1)"}
        imp = {"rc": 1, "output_tail": "Traceback...\nModuleNotFoundError: No module named 'pkg_resources'\nFAILED (errors=1)"}
        syn = {"rc": 1, "output_tail": "  File \"x\"\nSyntaxError: invalid syntax"}
        self.assertTrue(sc.baseline_failure_reason(assertion, {})["failure_is_expected"])
        self.assertTrue(sc.baseline_failure_reason(assertion, {"expected_failure": "ValueError not raised"})["failure_is_expected"])
        r = sc.baseline_failure_reason(assertion, {"expected_failure": "KeyError"})
        self.assertEqual((r["failure_is_expected"], r["expected_failure_matched"]), (False, False))
        self.assertEqual(sc.baseline_failure_reason(imp, {})["failure_category"], "missing_dependency")
        self.assertFalse(sc.baseline_failure_reason(imp, {})["failure_is_expected"])
        self.assertFalse(sc.baseline_failure_reason(syn, {})["failure_is_expected"])
        self.assertFalse(sc.baseline_failure_reason({"rc": 0, "output_tail": "OK"}, {})["failure_is_expected"])

    def test_U_failed_gates_name_every_reason(self):
        g = {**OK_GATES, "existing_tests_pass": False, "candidate_provenance_verified": False,
             "sonar_quality_gate": {"status": "INCOMPLETE", "reason": "not configured"}}
        out = failed_gates("FIXED_VERIFIED", g)
        self.assertEqual(out[:2], ["existing_tests_pass", "candidate_provenance_verified"])
        self.assertIn("sonar_quality_gate INCOMPLETE: not configured", out)
        self.assertEqual(failed_gates("FIXED_VERIFIED", {**OK_GATES, "sonar_quality_gate": {"status": "OK"}}), [])
        self.assertEqual(classify_product("FIXED_VERIFIED", {k: True for k in OK_GATES if k != "candidate_provenance_verified"}
                                          | {"sonar_quality_gate": {"status": "OK"}}), "reproduced only")


# ---- 4. GitHub intake, plans, queue durability ------------------------------------------------------------------
def gh_runner(payload: dict[str, Any], rc: int = 0):
    def run(argv, **kw):
        assert argv[:2] == ["gh", "api"] and len(argv) == 3, argv      # read-only `gh api GET` only
        return subprocess.CompletedProcess(argv, rc, json.dumps(payload), "boom" if rc else "")
    return run


ISSUE_JSON = {"number": 161, "title": "Version() accepts non-ASCII digits", "body": "repro: Version('1.2.\u0663')",
              "html_url": "https://github.com/o/r/issues/161", "state": "open", "user": {"login": "someone"},
              "created_at": "2026-11-29T10:43:29Z", "updated_at": "2026-11-29T10:43:29Z"}


class QueueBase(Tmp):
    def plan(self, **kw) -> Path:
        (self.tmp / "h").mkdir(exist_ok=True)
        (self.tmp / "h" / "repro.py").write_text("raise SystemExit(1)\n")
        p = {"v": 1, "queue_id": "ns-test", "repo": {"github": "o/r", "commit": "a" * 40},
             "issues": [{"number": 7, "reproducer": "tests/test_noxx_issue_7.py", "tests": ["python3", "-m", "unittest"],
                         "harness_files": {"tests/test_noxx_issue_7.py": "h/repro.py"}}],
             "provider": {"mode": "disabled"}}
        p.update(kw)
        f = self.tmp / "plan.json"
        f.write_text(json.dumps(p))
        return f

    def _queue(self, repo: Path, base: str):
        plan = ns.load_plan(self.plan())
        plan["repo"]["commit"] = base
        state = self.tmp / "state"
        state.mkdir(mode=0o700)
        log = ns.EventLog(state)
        with mock.patch.object(ns, "acquire_repo", return_value=repo):
            q = ns.prepare_queue(plan, "p" * 64, state, log, fetch=lambda r, n: ns.fetch_issue(
                r, n, runner=gh_runner({**ISSUE_JSON, "number": n, "html_url": f"https://github.com/o/r/issues/{n}"})))
        return plan, state, log, q


class IntakeTests(QueueBase):
    def test_U_issue_provenance_is_recorded_and_checked(self):
        got = ns.fetch_issue("o/r", 161, runner=gh_runner(ISSUE_JSON))
        prov = got["provenance"]
        self.assertEqual((prov["url"], prov["state"], prov["author"]), ("https://github.com/o/r/issues/161", "open", "someone"))
        import hashlib
        self.assertEqual(prov["body_sha256"], hashlib.sha256(ISSUE_JSON["body"].encode()).hexdigest())
        for bad in ({**ISSUE_JSON, "pull_request": {}}, {**ISSUE_JSON, "number": 162},
                    {**ISSUE_JSON, "html_url": "https://evil.example/o/r/issues/161"}):
            with self.subTest(bad=list(set(bad) ^ set(ISSUE_JSON)) or bad["number"]), self.assertRaises(ns.PlanError):
                ns.fetch_issue("o/r", 161, runner=gh_runner(bad))
        with self.assertRaises(ns.PlanError):
            ns.fetch_issue("o/r", 161, runner=gh_runner({}, rc=1))

    def test_U_plan_validation_fails_closed(self):
        self.assertEqual(ns.load_plan(self.plan())["issues"][0]["harness_files"]["tests/test_noxx_issue_7.py"],
                         str((self.tmp / "h" / "repro.py").resolve()))
        it = {"number": 7, "reproducer": "tests/test_noxx_issue_7.py", "tests": [], "harness_files": {"tests/test_noxx_issue_7.py": "h/repro.py"}}
        for kw in ({"provider": {}}, {"provider": {"mode": "mock"}}, {"provider": {"mode": "fixture", "fixture": "issue7-fix"}},
                   {"fixture": True}, {"fixture": True, "repo": {"local_fixture": "/x", "commit": "a" * 40}}, {"issues": []}, {"issues": [it, it]},
                   {"repo": {"github": "o/r", "commit": "abc"}}, {"repo": {"github": "https://x/o/r", "commit": "a" * 40}},
                   {"issues": [{**it, "reproducer": "../x.py"}]}, {"issues": [{**it, "harness_files": {}}]},
                   {"issues": [{**it, "harness_files": {"tests/test_noxx_issue_7.py": "h/repro.py", ".git/hooks/post-checkout": "h/repro.py"}}]}):
            with self.subTest(kw=kw), self.assertRaises((ns.PlanError, KeyError, TypeError, ValueError)):
                ns.load_plan(self.plan(**kw))

    def test_U_harness_commit_only_adds_and_is_pinned(self):
        repo, base = make_repo(self.tmp / "w")
        src = self.tmp / "r.py"
        src.write_text("import unittest\n")
        h, digests = ns.harness_commit(repo, base, {"tests/test_noxx_new.py": src}, 7)
        self.assertEqual(subprocess.run(["git", "rev-parse", f"{h}^"], cwd=repo, capture_output=True, text=True).stdout.strip(), base)
        self.assertEqual(subprocess.run(["git", "rev-parse", "refs/noxx/harness/7"], cwd=repo, capture_output=True,
                                        text=True).stdout.strip(), h)
        self.assertIn("tests/test_noxx_new.py", digests)
        with self.assertRaises(ns.PlanError):            # never overwrites an upstream file (e.g. a real test)
            ns.harness_commit(repo, base, {ISSUE.reproducer: src}, 8)

    def test_U_queue_is_sealed_reused_and_bound_to_its_plan(self):
        repo, base = make_repo(self.tmp / "w")
        plan, state, log, q = self._queue(repo, base)
        spec, _ = RunStore(state / "issues" / "7").spec()
        self.assertEqual(spec["provenance"]["upstream_commit"], base)
        self.assertEqual(spec["provenance"]["issue"]["url"], "https://github.com/o/r/issues/7")
        self.assertEqual(spec["baseline"], q["issues"][0]["baseline"])
        self.assertIn("tests/test_noxx_issue_7.py", spec["issue"]["protected"])
        self.assertFalse(sc.summarize(RunStore(state / "issues" / "7"))["real_inference"])
        with mock.patch.object(ns, "acquire_repo", side_effect=AssertionError("re-acquired")):
            self.assertEqual(ns.prepare_queue(plan, "p" * 64, state, log), q)         # restart: reused, not rebuilt
            with self.assertRaises(ns.PlanError):
                ns.prepare_queue(plan, "q" * 64, state, log)                           # another plan: refused
        raw = json.loads((state / "queue.json").read_text())
        raw["issues"][0]["baseline"] = "b" * 40
        os.chmod(state / "queue.json", 0o600)
        (state / "queue.json").write_text(json.dumps(raw))
        with self.assertRaises(StoreCorrupt):
            ns.prepare_queue(plan, "p" * 64, state, log)
        lines = (state / "events.jsonl").read_text().splitlines()
        self.assertTrue(all("ts" in json.loads(x) and "t" in json.loads(x) for x in lines))
        self.assertIn("queue_sealed", (state / "night-shift.log").read_text())


# ---- 5. no duplicate dispatch or publication; provider-disabled runs --------------------------------------------
class FakeOmega:
    def __init__(self, status="succeeded"):
        self.calls, self.status = [], status

    def api(self, method, path, body=None, headers=None, timeout=60):
        self.calls.append((method, path, (headers or {}).get("Idempotency-Key")))
        if path.endswith("/runs") and method == "POST":
            return 202, {"id": "workflow_run_1"}
        return 200, {}

    def run_status(self, run_id):
        return self.status, {"steps": []}


class DispatchTests(QueueBase):
    def test_U_finished_issue_is_never_dispatched_again(self):
        repo, base = make_repo(self.tmp / "w")
        plan, state, log, q = self._queue(repo, base)
        store = RunStore(state / "issues" / "7")
        store.commit("triage", {"actionable": False, "reason": "x"}, {})
        sc.write_report(store)
        om = FakeOmega()
        self.assertEqual(ns.drive_issue(om, state, q, 7, log, 1000, 1000, deadline=1e18), "done")
        self.assertEqual(om.calls, [])
        before = (store.root / "report.json").read_bytes()
        sc.write_report(store)                       # a duplicate execution cannot produce a second outcome
        self.assertEqual((store.root / "report.json").read_bytes(), before)

    def test_U_dispatch_is_recorded_once_with_an_idempotency_key(self):
        repo, base = make_repo(self.tmp / "w")
        plan, state, log, q = self._queue(repo, base)
        om = FakeOmega(status="failed")
        ns.drive_issue(om, state, q, 7, log, 1000, 1000, deadline=1e18)
        posts = [c for c in om.calls if c[0] == "POST" and c[1].endswith("/runs")]
        self.assertEqual(posts, [("POST", "/threads/ns-test-issue-7/runs", "ns-test-issue-7-d1")])
        self.assertEqual(ns.dispatches(state, 7)[0]["omega_run_id"], "workflow_run_1")
        om2 = FakeOmega(status="failed")
        ns.drive_issue(om2, state, q, 7, log, 1000, 1000, deadline=1e18)             # restart after a failed run
        self.assertFalse([c for c in om2.calls if c[0] == "POST"])                    # no automatic re-dispatch
        with self.assertRaises(FileExistsError):
            ns._record_dispatch(state, 7, 1, {"omega_run_id": "other"})

    def test_U_driver_contains_no_publication_path(self):
        text = (ROOT / "src" / "noxx" / "vm" / "night_shift.py").read_text()
        for forbidden in ("publisher", "publication", "git push", '"push"', "pr create", "create_pull"):
            self.assertNotIn(forbidden, text)

    def test_U_disabled_provider_blocks_repair_without_attempt_or_vm(self):
        repo, base = make_repo(self.tmp / "w")
        plan, state, log, q = self._queue(repo, base)
        store = RunStore(state / "issues" / "7")
        store.commit("triage", {"actionable": True, "reproducer_blob": "b" * 40, "reproducer_sha256": "s" * 64}, {})
        store.commit("reproduce", {"baseline_failed": True}, {})
        with mock.patch.object(sc, "_pipeline", side_effect=AssertionError("VM started")), \
                self.assertRaises(sc.StageFailure) as c:
            sc.stage_repair(store, store.spec()[0], store.spec()[1])
        self.assertEqual(c.exception.kind, "provider_unavailable")
        self.assertEqual(store.attempt_history(), [])
        s = sc.summarize(store)
        self.assertEqual((s["outcome"], s["product_outcome"], s["real_inference"]), ("REPAIR_BLOCKED", "reproduced only", False))
        self.assertEqual(ns.issue_disposition(store), "pending")


class GuestHashStepTests(Tmp):
    def test_U_symlinks_hash_as_their_git_blob_and_directory_links_are_included(self):
        from noxx.vm.tirion_pipeline import _hash_step
        repo, base = make_repo(self.tmp / "w")
        cand = build_candidate_commit(repo, base, {"docs/link.rst": ("120000", b"../README.md"),
                                                   "pkg_link": ("120000", b"inventory")})
        work = self.tmp / "guest"
        sg_files = _ls_tree_full(repo, cand)
        from noxx.git_ops import _cat_blobs
        blobs = _cat_blobs(repo, [sha for _m, sha in sg_files.values()])
        for rel, (mode, sha) in sg_files.items():          # lay the tree out the way the guest receives it
            dst = work / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if mode == "120000":
                os.symlink(blobs[sha].decode(), dst)
            else:
                dst.write_bytes(blobs[sha])
        code = _hash_step().argv[-1]
        seen = json.loads(subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=work, capture_output=True,
                                         text=True, check=True).stdout)
        import hashlib
        want = {p: hashlib.sha256(blobs[sha]).hexdigest() for p, (_m, sha) in sg_files.items()}
        self.assertEqual(sorted(set(want.items()) ^ set(seen.items())), [])
        os.unlink(work / "docs" / "link.rst")
        os.symlink("../ELSEWHERE", work / "docs" / "link.rst")      # a re-pointed link is still a mismatch
        seen = json.loads(subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=work, capture_output=True,
                                         text=True, check=True).stdout)
        self.assertEqual([p for p, _ in sorted(set(want.items()) ^ set(seen.items()))], ["docs/link.rst", "docs/link.rst"])


class StaleServerTests(Tmp):
    def test_U_stale_record_never_signals_a_process_whose_start_time_differs(self):
        victim = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (victim.kill(), victim.wait()))
        state = self.tmp / "s"
        state.mkdir(mode=0o700)
        om = ns.Omega(state, ns.EventLog(state), sys.executable)
        (om.dir / "serve.pid.json").write_text(json.dumps({"pid": victim.pid, "lstart": "Thu Jan  1 00:00:00 1970"}))
        om.stop_stale()
        self.assertIsNone(victim.poll())                                  # pid reuse: untouched
        self.assertFalse((om.dir / "serve.pid.json").exists())
        (om.dir / "serve.pid.json").write_text(json.dumps({"pid": victim.pid, "lstart": ns.Omega._lstart(victim.pid)}))
        om.stop_stale()                                                   # genuinely ours: its group is stopped
        self.assertIsNotNone(victim.wait(timeout=30))


if __name__ == "__main__":
    unittest.main()
