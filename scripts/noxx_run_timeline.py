#!/usr/bin/env python3
"""Summarize a night-shift run from its own records (events.jsonl): read-only, deterministic, no network.

    python3 -I -B scripts/noxx_run_timeline.py STATE_DIR [--json] [--gap-minutes 15]

It reports only what the driver recorded:
- wall-clock span;
- each driver session and how it ended (finished, interrupted with a signal, or no end record = crashed);
- time with no driver running;
- GitHub polls, failed polls and rate limits;
- idle periods;
- issues ingested, admitted and not eligible;
- Omega runs and their outcomes;
- cancellations and replay authorizations (with who and why);
- the provider mode, and whether real inference was involved, as each driver session declared it.

Silences longer than --gap-minutes are listed with whether a driver was alive. Nothing is inferred beyond the
records, and nothing is padded.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path


def load(state: Path) -> tuple[list[dict], int]:
    ev, bad = [], 0
    with (state / "events.jsonl").open(encoding="utf-8") as f:
        for line in f:
            try:
                e = json.loads(line)
            except ValueError:
                bad += 1
                continue
            if isinstance(e, dict) and isinstance(e.get("t"), (int, float)) and isinstance(e.get("event"), str):
                ev.append(e)
            else:
                bad += 1
    ev.sort(key=lambda e: e["t"])
    return ev, bad


def iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hm(s: float) -> str:
    s = int(round(s))
    return f"{s // 3600}h{(s % 3600) // 60:02d}m{s % 60:02d}s"


def summarize(ev: list[dict], gap_minutes: float) -> dict:
    if not ev:
        return {"events": 0}
    sessions, cur, prev_t = [], None, ev[0]["t"]
    for e in ev:
        k = e["event"]
        if k == "driver_started":
            if cur:                      # a new start with no end record: the previous driver died without one
                # when it died is unknown; it was last seen at its last recorded event
                cur.update(end=None, last_seen=prev_t, ended="no end record (killed or crashed)")
                sessions.append(cur)
            cur = {"start": e["t"], "pid": e.get("pid"), "resumed": e.get("resumed"), "mode": e.get("mode"),
                   "provider_mode": e.get("provider_mode"), "real_inference": e.get("real_inference")}
        elif k in ("driver_finished", "driver_interrupted") and cur:
            cur.update(end=e["t"], ended="finished" if k == "driver_finished" else f"interrupted ({e.get('signal')})")
            sessions.append(cur)
            cur = None
        prev_t = e["t"]
    t0, t1 = ev[0]["t"], ev[-1]["t"]
    if cur:
        cur.update(end=None, last_seen=t1, ended="no end record (still running, killed or crashed)")
        sessions.append(cur)
    stop = lambda s: s["end"] if s["end"] is not None else s["last_seen"]  # noqa: E731
    alive = sum(stop(s) - s["start"] for s in sessions)   # at least this long; a crashed driver may have lived longer

    def driver_at(t: float) -> bool:
        return any(s["start"] <= t <= stop(s) for s in sessions)

    gaps = []
    for a, b in zip(ev, ev[1:]):
        if b["t"] - a["t"] >= gap_minutes * 60:
            gaps.append({"from": iso(a["t"]), "to": iso(b["t"]), "length": hm(b["t"] - a["t"]),
                         "after": a["event"], "before": b["event"],
                         "driver_alive": driver_at((a["t"] + b["t"]) / 2)})
    idle, open_idle = 0.0, None
    for e in ev:
        if e["event"] == "idle_started":
            open_idle = e["t"]
        elif e["event"] == "idle_ended" and open_idle is not None:
            idle += e["t"] - open_idle
            open_idle = None
    count = lambda k: sum(1 for e in ev if e["event"] == k)  # noqa: E731
    issues = {}
    for e in ev:
        n = e.get("issue")
        if isinstance(n, int):
            issues.setdefault(n, []).append(e["event"])
    return {
        "events": len(ev), "first": iso(t0), "last": iso(t1), "span": hm(t1 - t0),
        "driver_alive_at_least": hm(alive), "no_driver_recorded": hm(max(0.0, (t1 - t0) - alive)),
        "sessions": [{**s, "start": iso(s["start"]), "end": iso(s["end"]) if s["end"] else None,
                      "last_seen": iso(stop(s)), "length": hm(stop(s) - s["start"])} for s in sessions],
        "polls": count("watch_poll"), "poll_failures": count("watch_poll_failed"),
        "rate_limited": count("watch_rate_limited"), "idle": hm(idle),
        "issues_ingested": count("issue_ingested"), "issues_admitted": count("issue_admitted"),
        "issues_not_eligible": count("issue_not_eligible"),
        "omega_runs_started": count("omega_run_started"), "omega_runs_finished": count("omega_run_finished"),
        "cancels": [{k: e.get(k) for k in ("ts", "by", "reason")} for e in ev if e["event"] == "cancel_requested"],
        "replays_authorized": [{k: e.get(k) for k in ("ts", "issue", "attempt", "by", "reason")}
                               for e in ev if "replay_authorized" in e["event"]],
        "real_inference_declared": sorted({str(s.get("real_inference")) for s in sessions}),
        "provider_modes": sorted({str(s.get("provider_mode")) for s in sessions}),
        "per_issue_events": {str(n): len(v) for n, v in sorted(issues.items())},
        "silences": gaps,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("state_dir", type=Path)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--gap-minutes", type=float, default=15.0)
    a = ap.parse_args(argv)
    if not (a.state_dir / "events.jsonl").is_file():
        print(f"no events.jsonl in {a.state_dir}", file=sys.stderr)
        return 2
    ev, bad = load(a.state_dir)
    s = summarize(ev, a.gap_minutes)
    s["unreadable_lines"] = bad
    if a.json:
        print(json.dumps(s, indent=1))
        return 0
    if not ev:
        print("no events recorded")
        return 0
    print(f"{s['first']} → {s['last']}  span {s['span']}  driver alive ≥ {s['driver_alive_at_least']}")
    for x in s["sessions"]:
        print(f"  driver pid {x['pid']} {x['start']} → {x['end'] or 'last seen ' + x['last_seen']} ({x['length']}) resumed={x['resumed']} "
              f"provider={x['provider_mode']} real_inference={x['real_inference']}: {x['ended']}")
    print(f"  polls {s['polls']} (failed {s['poll_failures']}, rate-limited {s['rate_limited']}), idle {s['idle']}")
    print(f"  issues: ingested {s['issues_ingested']}, admitted {s['issues_admitted']}, not eligible "
          f"{s['issues_not_eligible']}; Omega runs started {s['omega_runs_started']}, finished {s['omega_runs_finished']}")
    for c in s["cancels"]:
        print(f"  cancel {c['ts']} by {c['by']}: {c['reason']}")
    for r in s["replays_authorized"]:
        print(f"  replay authorized {r['ts']} issue {r['issue']} attempt {r['attempt']} by {r['by']}: {r['reason']}")
    for g in s["silences"]:
        print(f"  silence {g['from']} → {g['to']} ({g['length']}) after {g['after']}, driver alive: {g['driver_alive']}")
    if bad:
        print(f"  {bad} unreadable line(s) in events.jsonl")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
