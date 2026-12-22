#!/usr/bin/env python3
"""Phase 6: exactly ONE real tool-calling compatibility request to a free model, sent through the
restricted provider broker (same validation, key handling, quota, cost and model checks as a VM run). The host
process plays the guest relay's side of the broker socket. No retry of any kind. Sends nothing without
--i-understand-this-sends-one-real-request.

  python3 -I -B scripts/phase6_compat_probe.py --key-file ~/.noxx-secrets/openrouter.key \
      --model prime-intellect/intellect-4:free --i-understand-this-sends-one-real-request

Gemini free tier (Google AI Studio key from a project with NO billing account linked):

  python3 -I -B scripts/phase6_compat_probe.py --provider gemini --free-tier-no-billing-confirmed \
      --key-file ~/.noxx-secrets/gemini.key --model gemini-helium --i-understand-this-sends-one-real-request

The report says whether the streamed tool call carried a Gemini thought signature (never its value): Gemini 3 and
later reject the next request of a tool-calling turn unless the client sends that signature back.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import secrets
import socket
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from noxx.vm.provider_broker import Budget, ProviderService, gemini_free, openrouter_free  # noqa: E402

QUOTA_FILE = Path.home() / ".noxx-dev" / "provider-quota" / "openrouter.json"
GEMINI_QUOTA_FILE = Path.home() / ".noxx-dev" / "provider-quota" / "gemini.json"
# The same per-provider quota files and daily limits as a night-shift run (stage_cli). Quota files are looked up
# by name when the probe runs.
PROVIDERS = {"openrouter": (openrouter_free, "QUOTA_FILE", 45), "gemini": (gemini_free, "GEMINI_QUOTA_FILE", 20)}
TOOLS = [{"type": "function", "function": {
    "name": "read_slice", "description": "Read a file of the repository.",
    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"],
                   "additionalProperties": False}}}]
MESSAGES = [
    {"role": "system", "content": "You are a coding agent. Use the provided tools to inspect files before answering."},
    {"role": "user", "content": "Issue #7: restock_needed() misses items exactly at the threshold. "
                                "Start by reading inventory/stock.py with the read_slice tool."}]


def scrub(v: object, n: int = 400) -> str:
    return re.sub(r"(sk-[A-Za-z0-9_-]{8,}|[A-Za-z0-9_-]{40,})", "[redacted]", str(v))[:n]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", choices=sorted(PROVIDERS), default="openrouter")
    ap.add_argument("--free-tier-no-billing-confirmed", action="store_true", dest="no_billing",
                    help="gemini only: you confirm the key's Google Cloud project has no billing account linked")
    ap.add_argument("--key-file", type=Path, required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--max-tokens", type=int, default=2048)
    ap.add_argument("--i-understand-this-sends-one-real-request", action="store_true", dest="go")
    a = ap.parse_args()
    if a.provider == "gemini" and not a.no_billing:
        ap.error("gemini needs --free-tier-no-billing-confirmed: the free tier is free only while the key's project "
                 "has no billing account linked, which no API call can prove")
    profile_of, quota_name, daily_limit = PROVIDERS[a.provider]
    quota_file = globals()[quota_name]
    budget = Budget(max_requests=1, max_consecutive_rate_limited=1, max_input_tokens=20_000,
                    max_output_tokens=a.max_tokens, max_tokens_per_request=a.max_tokens, max_seconds=300.0)
    svc = ProviderService.real(profile_of(a.model, a.key_file), budget, quota_file=quota_file, daily_limit=daily_limit)
    svc.check_ready()
    req = {"model": a.model, "messages": MESSAGES, "tools": TOOLS, "tool_choice": "auto", "stream": True,
           "max_tokens": a.max_tokens}
    if not a.go:
        print("dry run; would send:", json.dumps(req)[:300])
        return 0
    with tempfile.TemporaryDirectory(prefix="noxx-probe-") as d:
        token = secrets.token_hex(16)
        broker = svc.open(Path(d), token)
        broker.expect_peer(os.getpid())
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(str(broker.path))
        s.settimeout(330)
        rf = s.makefile("rb")
        t0 = time.time()
        s.sendall(json.dumps({"v": 1, "type": "request", "run": token, "seq": 1, "method": "POST",
                              "path": "/chat/completions",
                              "body_b64": base64.b64encode(json.dumps(req).encode()).decode()}).encode() + b"\n")
        frames, body = [], bytearray()
        while True:
            line = rf.readline()
            if not line:
                break
            f = json.loads(line)
            frames.append(f["type"])
            if f["type"] == "head":
                status = f["status"]
            if f["type"] == "data":
                body += base64.b64decode(f["b64"])
            if f["type"] == "error":
                frames.append(f["code"])
                break
            if f["type"] == "end":
                try:  # a closing error frame (rate limit, cost, model) can follow 'end'
                    s.settimeout(1.0)
                    nxt = rf.readline()
                    if nxt:
                        frames.append(json.loads(nxt).get("code"))
                except (socket.timeout, ValueError):
                    pass
                break
        secs = round(time.time() - t0, 2)
        s.close()
        summary = broker.summary()
        broker.close()
    content, reasoning, calls, finish, usage, signature = [], 0, {}, None, None, False
    for ln in body.decode("utf-8", "replace").splitlines():
        if not ln.startswith("data: ") or ln == "data: [DONE]":
            continue
        try:
            ev = json.loads(ln[6:])
        except ValueError:
            continue
        usage = ev.get("usage") or usage
        for ch in ev.get("choices") or []:
            dl = ch.get("delta") or {}
            finish = ch.get("finish_reason") or finish
            if dl.get("content"):
                content.append(dl["content"])
            if dl.get("reasoning"):
                reasoning += len(dl["reasoning"])
            for tc in dl.get("tool_calls") or []:
                c = calls.setdefault(tc.get("index", 0), {"name": "", "arguments": ""})
                google = ((tc.get("extra_content") or {}).get("google") or {}) if isinstance(tc, dict) else {}
                signature = signature or bool(google.get("thought_signature"))
                fn = tc.get("function") or {}
                c["name"] += fn.get("name") or ""
                c["arguments"] += fn.get("arguments") or ""
    out = {"provider": a.provider, "model_requested": a.model, "http_status": locals().get("status"), "seconds": secs, "frames": frames,
           "finish_reason": finish, "tool_calls": [{"name": scrub(c["name"], 60), "arguments": scrub(c["arguments"])}
                                                   for c in calls.values()],
           "content": scrub("".join(content)), "reasoning_chars": reasoning, "thought_signature_present": signature,
           "usage": {k: (usage or {}).get(k) for k in ("prompt_tokens", "completion_tokens", "cost",
                                                       "completion_tokens_details")},
           "broker": summary, "local_quota_used_today": svc.quota.used()}
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
