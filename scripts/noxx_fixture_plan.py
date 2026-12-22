#!/usr/bin/env python3
"""Create the deterministic FIXTURE plan used for onboarding and repeatable integration tests.

It builds the synthetic "inventory" repository from tests/_phase6_fixture.py (issue #7: items exactly at the
restock threshold are not reported), pins its failing test as the reproducer harness, and writes a plan marked
"fixture": true that uses the deterministic provider fixture. No GitHub, no model and no credentials are involved,
and every record of a run from this plan says it is a fixture. The VMs, Omega and verification are real.

  .venv/bin/python -I -B scripts/noxx_fixture_plan.py [--plans-dir ~/.noxx-dev/plans] [--work ~/.noxx-dev/fixtures]
      [--delay-seconds 0] [--name fixture-inventory]
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from _phase6_fixture import ISSUE, make_repo  # noqa: E402

HARNESS = "tests/test_noxx_issue_7.py"  # the pinned, immutable copy of the failing test (as in Phase 8)
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{2,40}$")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--plans-dir", type=Path, default=Path.home() / ".noxx-dev" / "plans")
    ap.add_argument("--work", type=Path, default=Path.home() / ".noxx-dev" / "fixtures")
    ap.add_argument("--name", default="fixture-inventory")
    ap.add_argument("--delay-seconds", type=float, default=0.0,
                    help="pause inside the fixture repair, to leave time to exercise cancel or recovery")
    a = ap.parse_args()
    if not NAME.match(a.name):
        ap.error("--name must be 3-41 characters of [a-z0-9-]")
    if not 0 <= a.delay_seconds <= 600:
        ap.error("--delay-seconds must be between 0 and 600")
    work = (a.work / a.name).expanduser()
    if work.exists():
        print(f"{work} already exists; choose another --name or remove it", file=sys.stderr)
        return 2
    a.plans_dir.expanduser().mkdir(parents=True, mode=0o700, exist_ok=True)
    work.mkdir(parents=True, mode=0o700)
    repo, base = make_repo(work / "repo")
    harness = work / "harness"
    harness.mkdir(mode=0o700)
    (harness / "repro.py").write_bytes(subprocess.run(["git", "show", f"{base}:{ISSUE.reproducer}"], cwd=repo,
                                                      capture_output=True, check=True).stdout)
    plan = {"v": 1, "queue_id": a.name, "fixture": True,
            "repo": {"local_fixture": str(repo), "commit": base},
            "issues": [{"number": ISSUE.id, "fixture_issue": {"title": ISSUE.title, "body": ISSUE.body},
                        "reproducer": HARNESS, "expected_failure": "AssertionError",
                        "tests": list(ISSUE.tests), "protected": list(ISSUE.protected),
                        "harness_files": {HARNESS: str(harness / "repro.py")}}],
            "provider": {"mode": "fixture", "fixture": "issue7-fix", "model": "z-ai/glm-5.3:free",
                         "delay_seconds": a.delay_seconds},
            "budget": {"max_requests": 10}, "repair_seconds": 600, "max_repair_attempts": 1}
    out = a.plans_dir.expanduser() / f"{a.name}.json"
    out.write_text(json.dumps(plan, indent=2) + "\n")
    out.chmod(0o600)
    print(json.dumps({"plan": str(out), "fixture_repo": str(repo), "baseline": base}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
