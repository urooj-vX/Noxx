#!/usr/bin/env python3
"""Phase 8.1: real SonarQube Quality Gate on a FIXTURE-DRIVEN candidate.

The repair is FIXTURE-DRIVEN: a local synthetic repository and the deterministic provider fixture stand in for a
GitHub issue and a model (no real inference, no quota spent). Everything after the repair is real: the canonical
`noxx night-shift run` driver, Omega, disposable VMs for reproduce/repair/verify, and a real SonarQube server
that analyses the exact candidate commit (baseline first, as the new-code reference).

Afterwards, two controls run against the same real server:
  stale/mismatch   a real, bound analysis of the BASELINE is offered as the candidate's gate -> must be refused;
  negative         a commit adding a genuine reliability defect is analysed -> its gate must FAIL.

  .venv/bin/python -I -B scripts/phase8_sonar_fixture_demo.py --out DIR \\
      --sonar-url http://localhost:9000 --project-key noxx-fixture-candidates \\
      --token-file ~/.noxx-secrets/sonarqube-local.token
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _phase6_fixture import ISSUE, make_repo  # noqa: E402

PY = str(ROOT / ".venv" / "bin" / "python")
CMD = [PY, "-I", "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1]); from noxx.cli import main; "
       "raise SystemExit(main(sys.argv[2:]))", str(ROOT / "src"), "night-shift"]
ENV = {"PATH": "/opt/homebrew/bin:/usr/bin:/bin", "HOME": str(Path.home())}


def git(repo: Path, *a: str, env: dict | None = None) -> str:
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *a], cwd=repo, capture_output=True, text=True,
                          check=True, env={**ENV, **(env or {})}).stdout.strip()


def negative_commit(repo: Path, parent: str) -> str:
    """A child of `parent` that adds a genuine reliability defect (identical operands, python:S1764)."""
    wt = repo.parent / "negative-wt"
    git(repo, "worktree", "add", "--detach", str(wt), parent)
    (wt / "inventory_audit.py").write_text(
        "def stock_is_consistent(count):\n"
        "    # BUG: compares the value with itself, so this check can never fail\n"
        "    return count == count\n")
    git(wt, "add", "inventory_audit.py")
    ident = {"GIT_AUTHOR_NAME": "noxx-negative-control", "GIT_AUTHOR_EMAIL": "noxx@invalid",
             "GIT_COMMITTER_NAME": "noxx-negative-control", "GIT_COMMITTER_EMAIL": "noxx@invalid"}
    git(wt, "commit", "-q", "-m", "negative control: introduce an identical-operand comparison", env=ident)
    sha = git(wt, "rev-parse", "HEAD")
    git(repo, "worktree", "remove", "--force", str(wt))
    return sha


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--sonar-url", required=True)
    ap.add_argument("--project-key", required=True)
    ap.add_argument("--token-file", required=True)
    a = ap.parse_args()
    a.out.mkdir(parents=True, mode=0o700)
    repo, base = make_repo(a.out / "fixture-repo")
    harness = a.out / "harness"
    harness.mkdir()
    (harness / "repro.py").write_bytes(subprocess.run(["git", "show", f"{base}:{ISSUE.reproducer}"], cwd=repo,
                                                      capture_output=True, check=True).stdout)
    sonar = {"enabled": True, "host_url": a.sonar_url, "project_key": a.project_key, "token_file": a.token_file,
             "accept_best_effort_scanner_forking": True}
    plan = {"v": 1, "queue_id": "ns-sonar-fixture", "fixture": True,
            "repo": {"local_fixture": str(repo), "commit": base},
            "issues": [{"number": ISSUE.id, "fixture_issue": {"title": ISSUE.title, "body": ISSUE.body},
                        "reproducer": "tests/test_noxx_issue_7.py", "expected_failure": "AssertionError",
                        "tests": list(ISSUE.tests), "protected": list(ISSUE.protected),
                        "harness_files": {"tests/test_noxx_issue_7.py": str(harness / "repro.py")}}],
            "provider": {"mode": "fixture", "fixture": "issue7-fix", "model": "z-ai/glm-5.3:free"},
            "budget": {"max_requests": 10}, "repair_seconds": 600, "max_repair_attempts": 1, "sonar": sonar}
    pf = a.out / "plan.json"
    pf.write_text(json.dumps(plan, indent=2))
    state = a.out / "state"
    t0 = time.time()
    rc = subprocess.run(CMD + ["run", "--plan", str(pf), "--state-dir", str(state)], env=ENV,
                        stdout=open(a.out / "driver-console.log", "wb"), stderr=subprocess.STDOUT).returncode
    ev: dict = {"label": "FIXTURE-DRIVEN repair; real Omega, real VMs, real SonarQube analysis",
                "driver_rc": rc, "driver_seconds": round(time.time() - t0, 1)}
    issue = state / "issues" / str(ISSUE.id)
    from noxx.vm.run_store import RunStore
    from noxx.vm.sonar_gate import run_candidate_gate
    from noxx.vm.stage_cli import bind_sonar_result
    store = RunStore(issue)
    verify = store.load("verify") or {}
    out = verify.get("outputs") or {}
    gate = (out.get("gates") or {}).get("sonar_quality_gate") or {}
    spec, _ = store.spec()
    cand = out.get("candidate", "")
    ev["run"] = {"outcome": out.get("outcome"), "candidate": cand, "harness_baseline": spec["baseline"],
                 "sonar_gate": {k: gate.get(k) for k in ("status", "reason", "analysis_id", "ce_task_id",
                                                         "analysis_revision", "conditions", "baseline_analysis")},
                 "failed_gates": out.get("failed_gates")}
    rep = json.loads((state / "morning-report.json").read_text()) if (state / "morning-report.json").exists() else {}
    ev["morning_report_issue"] = (rep.get("issues") or [{}])[0]

    # Control 1 (stale / mismatched result): a REAL bound analysis of the baseline, offered for the candidate.
    from noxx.vm.sonar_gate import sonar_config_from_spec
    from noxx.sandbox import SandboxRunner
    from noxx.sonarqube import SonarQubeClient
    import tempfile
    from noxx.vm.sonar_gate import materialize_commit
    with tempfile.TemporaryDirectory(prefix="noxx-sonar-ctl-") as td:
        sb = SandboxRunner(Path(td) / "home", require_os_sandbox=True, best_effort_forking_profiles=["sonar_scanner"])
        cl = SonarQubeClient(sonar_config_from_spec(sonar), sandbox=sb)
        materialize_commit(repo, spec["baseline"], Path(td) / "src")
        stale = cl.check_quality_gate(worktree_dir=Path(td) / "src", branch_name="", scm_revision=spec["baseline"],
                                      project_version=f"stale-control-{spec['baseline'][:12]}")
    ev["control_stale_mismatch"] = {
        "real_analysis": {"analysis_id": stale.analysis_id, "revision": stale.revision, "status": stale.status},
        "offered_for_candidate": cand, "bound": bind_sonar_result(stale, cand)}

    # Control 2 (negative): a genuine defect on top of the candidate must FAIL the real gate.
    neg = negative_commit(repo, cand) if cand else ""
    ng = run_candidate_gate({"baseline": cand, "sonar": sonar}, repo, neg) if neg else {}
    ng2 = run_candidate_gate({"baseline": cand, "sonar": sonar}, repo, neg) if neg else {}   # re-evaluation (replay)
    ev["control_negative"] = {"commit": neg, "status": ng.get("status"), "reason": ng.get("reason"),
                              "analysis_id": ng.get("analysis_id"), "analysis_revision": ng.get("analysis_revision"),
                              "conditions": ng.get("conditions"), "gate_project_key": ng.get("gate_project_key"),
                              "re_evaluation": {"status": ng2.get("status"), "analysis_id": ng2.get("analysis_id"),
                                                "gate_project_key": ng2.get("gate_project_key")}}
    (a.out / "evidence.json").write_text(json.dumps(ev, indent=2))
    print(json.dumps(ev, indent=2))
    ok = (gate.get("status") == "OK" and gate.get("analysis_revision") == cand
          and ev["control_stale_mismatch"]["bound"]["status"] != "OK" and ng.get("status") == "FAILED" and ng2.get("status") == "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
