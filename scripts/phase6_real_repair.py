#!/usr/bin/env python3
"""Phase 6: ONE real repair of the controlled fixture (issue #7) with real Tirion in a disposable VM and a
FREE OpenRouter model through the restricted provider broker. Sends real model requests only with
--i-understand-this-sends-real-requests.

  python3 -I -B scripts/phase6_real_repair.py --key-file ~/.config/noxx/openrouter.key \
      --model z-ai/glm-5.3:free --out "$TMPDIR/noxx-p6-real" --i-understand-this-sends-real-requests

Safety:
  * the key is read from an owner-only (0600) regular file at the moment of each request, by the host broker
    only; it is never in argv, the environment, logs, the guest, Git or the result files;
  * only an explicit ':free' model id is accepted; before anything is sent, OpenRouter's keyless public
    endpoint listing is checked: every endpoint of the model must have zero pricing and support tools;
  * per-run budget (requests, input/output tokens, wall clock) and a host-wide daily request quota
    (default 45 of OpenRouter's 50 free requests/day) are enforced by the broker, fail closed;
  * one repair attempt; no retries here; no PR, no push.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from noxx.vm.provider_broker import Budget, ProviderService, openrouter_free  # noqa: E402
from noxx.vm.supervisor import VmSupervisor, load_pins  # noqa: E402
from noxx.vm.tirion_pipeline import TirionPipeline  # noqa: E402
from _phase6_fixture import ISSUE, make_repo  # noqa: E402

QUOTA_FILE = Path.home() / ".noxx-dev" / "provider-quota" / "openrouter.json"


def keyless_model_check(model: str, allow_degraded: bool) -> dict:
    url = f"https://openrouter.ai/api/v1/models/{model}/endpoints"
    with urllib.request.urlopen(url, timeout=30) as r:  # noqa: S310 (fixed https URL, no credential)
        data = json.loads(r.read(2_000_000))["data"]
    eps = data.get("endpoints") or []
    if not eps:
        raise SystemExit(f"{model}: no endpoints listed; refusing")
    for e in eps:
        nonzero = {k: v for k, v in (e.get("pricing") or {}).items() if str(v) not in ("0", "0.0", "None")}
        if nonzero:
            raise SystemExit(f"{model}: endpoint {e.get('provider_name')} has non-zero pricing {nonzero}; refusing")
        if "tools" not in (e.get("supported_parameters") or []):
            raise SystemExit(f"{model}: endpoint {e.get('provider_name')} does not support tools; refusing")
    healthy = [e for e in eps if (e.get("status") or 0) >= 0]
    if not healthy and not allow_degraded:
        raise SystemExit(f"{model}: every endpoint is degraded right now (status < 0); retry later or pass --allow-degraded")
    return {"model": data.get("id"), "endpoints": [{k: e.get(k) for k in ("provider_name", "status", "uptime_last_30m",
                                                                          "context_length", "max_completion_tokens")}
                                                   for e in eps]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--key-file", type=Path, required=True)
    ap.add_argument("--model", default="z-ai/glm-5.3:free")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--max-requests", type=int, default=20)
    ap.add_argument("--max-input-tokens", type=int, default=400_000)
    ap.add_argument("--max-output-tokens", type=int, default=40_000)
    ap.add_argument("--repair-seconds", type=int, default=1200)
    ap.add_argument("--daily-limit", type=int, default=45)
    ap.add_argument("--allow-degraded", action="store_true")
    ap.add_argument("--i-understand-this-sends-real-requests", action="store_true", dest="go")
    a = ap.parse_args()
    profile = openrouter_free(a.model, a.key_file)          # refuses non-':free' ids and aliases
    budget = Budget(max_requests=a.max_requests, max_input_tokens=a.max_input_tokens,
                    max_output_tokens=a.max_output_tokens, max_seconds=float(a.repair_seconds))
    svc = ProviderService.real(profile, budget, quota_file=QUOTA_FILE, daily_limit=min(a.daily_limit, 50))
    svc.check_ready()                                        # key file safe + well-formed, quota left (no network)
    check = keyless_model_check(a.model, a.allow_degraded)
    plan = {"model": a.model, "budget": dataclasses.asdict(budget), "daily_limit": svc.quota.limit,
            "quota_used_today": svc.quota.used(), "model_check": check}
    print(json.dumps(plan, indent=1))
    if not a.go:
        print("dry run: pass --i-understand-this-sends-real-requests to make the real attempt")
        return 0
    a.out.mkdir(parents=True, exist_ok=False, mode=0o700)
    repo, base = make_repo(a.out)
    pipe = TirionPipeline(repo, repair_supervisor=VmSupervisor(pins=load_pins("tirion")),
                          verify_supervisor=VmSupervisor(), provider=svc, model=a.model,
                          ledger=a.out / "ledger.jsonl", repair_seconds=a.repair_seconds)
    t0 = time.time()
    res = pipe.run_issue(ISSUE, base)
    out = {"plan": plan, "seconds": round(time.time() - t0, 1), "result": dataclasses.asdict(res),
           "quota_used_today_after": svc.quota.used()}
    (a.out / "result.json").write_text(json.dumps(out, indent=1, sort_keys=True))
    print(json.dumps({k: out["result"][k] for k in ("outcome", "product_outcome", "reason", "gates", "candidate", "provider")},
                     indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
