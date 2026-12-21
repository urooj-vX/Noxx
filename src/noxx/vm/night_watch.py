"""Watch mode for `noxx night-shift run` (Phase 8.1).

A plan with a `watch` section monitors one GitHub repository for open issues that carry a label, for a
configured duration. It uses the same machinery as a fixed queue: the same `omega serve`, the same
`noxx-vm-issue-pipeline` workflow, the same per-issue RunStore, and `drive_issue` for every dispatch. There is no
second scheduler. Omega remains the only thing that runs stages.

Durable state (all under the state dir):
  watch.json            sealed once at the first start: the plan hash, the start time and the FIXED deadline.
                        A restart never extends the watch.
  watch-cursor.json     the ETag, poll times, backoff and the ineligible-issue memory. Atomically replaced; it only
                        paces polling.
  queue.d/<n>.json      one sealed, exclusive-create segment per discovered issue: the issue text and provenance,
                        the harness entry, and an immutable copy of its harness files (queue.d/<n>.harness/).
                        Exclusive creation is the dedup: an issue is queued at most once, ever.
  issues/<n>/           the RunStore. It is created only when the issue is admitted for dispatch, with a request cap
                        drawn from the queue budget (see admit_issue).

Eligibility: an open issue (not a pull request) that carries the label AND has an operator-supplied reproducer
harness at <watch.harness_dir>/<n>.json. Noxx never writes its own reproducer. A labelled issue without a harness
is recorded as "needs a reproducer harness" and reported; it is never dispatched.

Polling uses read-only `gh api` GETs with If-None-Match. A 304 costs no rate limit. The driver honours
Retry-After and X-RateLimit-Reset, keeps `rate_limit_reserve` requests in hand, and backs off exponentially on
errors. Idle time (nothing to dispatch) is logged as idle_started/idle_ended, with no synthetic activity.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from .run_store import RunStore, StoreCorrupt, canonical, seal

MAX_BACKOFF = 1800


# ---- listing --------------------------------------------------------------------------------------------------------
def parse_gh_http(out: str, rc: int, err: str) -> dict[str, Any]:
    """Parse `gh api -i` output: status line, headers, blank line, body. `gh` exits 1 on a 304, so the status line
    is authoritative, not the exit code."""
    text = (out or "").replace("\r\n", "\n")
    head, _, body = text.partition("\n\n")
    lines = head.split("\n")
    if not lines or not lines[0].startswith("HTTP/"):
        return {"status": None, "headers": {}, "items": None, "error": (err or out or f"gh rc={rc}").strip()[:300]}
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        return {"status": None, "headers": {}, "items": None, "error": f"unparseable status line {lines[0][:80]!r}"}
    headers = {}
    for ln in lines[1:]:
        k, sep, v = ln.partition(":")
        if sep:
            headers[k.strip().lower()] = v.strip()
    items = None
    error = ""
    if status == 200:
        if len(body) > 5_000_000:
            return {"status": None, "headers": headers, "items": None, "error": "listing too large"}
        try:
            items = json.loads(body)
        except json.JSONDecodeError as e:
            return {"status": None, "headers": headers, "items": None, "error": f"listing is not JSON: {e}"}
        if not isinstance(items, list):
            return {"status": None, "headers": headers, "items": None, "error": "listing is not a JSON array"}
    elif status != 304:
        error = (err or "").strip()[:300]
    return {"status": status, "headers": headers, "items": items, "error": error}


def gh_list_labeled(repo: str, label: str, etag: str, runner=subprocess.run) -> dict[str, Any]:
    cmd = ["gh", "api", "-i", "-X", "GET", f"repos/{repo}/issues", "-f", f"labels={label}", "-f", "state=open",
           "-f", "sort=created", "-f", "direction=asc", "-f", "per_page=50"]
    if etag:
        cmd += ["-H", f"If-None-Match: {etag}"]
    try:
        p = runner(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"status": None, "headers": {}, "items": None, "error": f"{type(e).__name__}: {e}"[:300]}
    return parse_gh_http(p.stdout, p.returncode, p.stderr)


def fixture_lister(feed: Path) -> Callable[[str, str, str], dict[str, Any]]:
    """TEST FIXTURE stand-in for GitHub: a local JSON file {"status"?, "headers"?, "items": [...]}, re-read on every
    poll so a test or demo can change it while the driver watches."""
    def _list(_repo: str, _label: str, _etag: str) -> dict[str, Any]:
        try:
            d = json.loads(feed.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            return {"status": None, "headers": {}, "items": None, "error": f"fixture feed unreadable: {e}"[:300]}
        st = int(d.get("status", 200))
        return {"status": st, "headers": {k.lower(): str(v) for k, v in (d.get("headers") or {}).items()},
                "items": d.get("items") if st == 200 else None, "error": d.get("error", "")}
    return _list


def eligibility(item: dict[str, Any], label: str) -> tuple[bool, str]:
    if not isinstance(item, dict) or not isinstance(item.get("number"), int) or item["number"] <= 0:
        return False, "malformed listing entry"
    if "pull_request" in item:
        return False, "pull request, not an issue"
    if item.get("state") != "open":
        return False, f"state {item.get('state')!r}"
    names = {str((lb or {}).get("name", "")) for lb in item.get("labels") or [] if isinstance(lb, dict)}
    if label not in names:
        return False, f"label {label!r} missing"
    return True, ""


# ---- durable watch state ---------------------------------------------------------------------------------------------
def _excl_write(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _atomic_json(path: Path, doc: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    _excl_write(tmp, json.dumps(doc, sort_keys=True).encode())
    os.replace(tmp, path)


def open_watch(state: Path, plan: dict[str, Any], plan_sha: str, now: float) -> dict[str, Any]:
    """The sealed watch record. Created once; the deadline it fixes survives every restart."""
    wf = state / "watch.json"
    if wf.exists():
        w = json.loads(wf.read_text())
        if seal({k: v for k, v in w.items() if k != "record_sha256"})["record_sha256"] != w.get("record_sha256"):
            raise StoreCorrupt("watch.json seal mismatch")
        if w["plan_sha256"] != plan_sha:
            from .night_shift import PlanError
            raise PlanError("this state dir belongs to a different plan; refusing to mix queues")
        return w
    w = seal({"v": 1, "queue_id": plan["queue_id"], "plan_sha256": plan_sha, "label": plan["watch"]["label"],
              "repo": plan["repo"].get("github") or "fixture:" + plan["repo"]["local_fixture"],
              "upstream_commit": plan["repo"]["commit"], "started_at": round(now, 3),
              "duration_seconds": int(plan["watch"]["duration_seconds"]),
              "deadline_at": round(now + int(plan["watch"]["duration_seconds"]), 3)})
    _excl_write(wf, canonical(w))
    return w


def load_cursor(state: Path) -> dict[str, Any]:
    try:
        return json.loads((state / "watch-cursor.json").read_text())
    except (OSError, json.JSONDecodeError):
        return {"etag": "", "next_poll_at": 0.0, "polls": 0, "failures": 0, "ineligible": {}}


def segments(state: Path) -> list[dict[str, Any]]:
    """Every queued issue, verified, in discovery order."""
    d = state / "queue.d"
    out = []
    if d.is_dir():
        for f in d.iterdir():
            if f.suffix != ".json" or not f.stem.isdigit():
                continue
            seg = json.loads(f.read_text())
            if seal({k: v for k, v in seg.items() if k != "record_sha256"})["record_sha256"] != seg.get("record_sha256"):
                raise StoreCorrupt(f"{f.name} seal mismatch")
            out.append(seg)
    return sorted(out, key=lambda s: (s["seq"], s["issue"]))


def enqueue(state: Path, plan_sha: str, n: int, fetched: dict[str, Any], entry: dict[str, Any], seq: int) -> dict[str, Any] | None:
    """Queue issue `n` exactly once. Harness files are copied into the state dir, so a later edit of the harness
    directory cannot change what this issue is judged against."""
    d = state / "queue.d"
    d.mkdir(mode=0o700, exist_ok=True)
    if (d / f"{n}.json").exists():
        return None
    snap = d / f"{n}.harness"
    if snap.exists():
        shutil.rmtree(snap)                     # a copy left by a crash before the segment was sealed
    snap.mkdir(mode=0o700)
    files, digests = {}, {}
    for i, (rel, src) in enumerate(sorted(entry["harness_files"].items())):
        data = Path(src).read_bytes()
        dst = snap / f"{i:03d}.bin"
        _excl_write(dst, data)
        files[rel] = str(dst)
        digests[rel] = hashlib.sha256(data).hexdigest()
    entry = dict(entry, harness_files=files)
    seg = seal({"v": 1, "issue": n, "seq": seq, "plan_sha256": plan_sha, "discovered_at": round(time.time(), 3),
                "url": fetched["provenance"]["url"], "fetched": fetched, "entry": entry, "harness_sha256": digests})
    try:
        _excl_write(d / f"{n}.json", canonical(seg))
    except FileExistsError:
        return None
    return seg


def _reserved(state: Path, except_issue: int) -> int:
    """Requests already committed to admitted issues: what a finished issue used, and the full cap of one that is
    not finished (it may still spend it)."""
    total = 0
    root = state / "issues"
    if not root.is_dir():
        return 0
    for d in root.iterdir():
        if not d.name.isdigit() or int(d.name) == except_issue or not (d / "spec.json").exists():
            continue
        st = RunStore(d)
        spec, _ = st.spec()
        cap = int((spec.get("budget") or {}).get("max_requests", 0))
        used = _used(d)
        total += used if (d / "report.json").exists() else max(cap, used)
    return total


def _used(d: Path) -> int:
    try:
        return int(json.loads((d / "budget.json").read_text()).get("used", 0))
    except (OSError, json.JSONDecodeError, ValueError):
        return 0


def admit_issue(plan: dict[str, Any], state: Path, seg: dict[str, Any], repo: Path, log) -> str:
    """Create the issue's RunStore (once), with a request cap taken from the remaining queue budget.
    Returns "admitted" or "budget_exhausted"."""
    from .night_shift import harness_commit, issue_spec
    n = seg["issue"]
    root = state / "issues" / str(n)
    if (root / "spec.json").exists():
        return "admitted"
    b = plan.get("budget") or {}
    per = int(b.get("max_requests", 20))
    cap = per
    if "queue_max_requests" in b:
        remaining = int(b["queue_max_requests"]) - _reserved(state, n)
        if remaining <= 0 and plan["provider"]["mode"] != "disabled":
            log("queue_budget_exhausted", issue=n, queue_max_requests=int(b["queue_max_requests"]),
                reserved=int(b["queue_max_requests"]) - remaining)
            return "budget_exhausted"
        cap = max(0, min(per, remaining))
    upstream = plan["repo"]["commit"]
    files = {rel: Path(src) for rel, src in seg["entry"]["harness_files"].items()}
    for rel, p in files.items():
        if hashlib.sha256(p.read_bytes()).hexdigest() != seg["harness_sha256"][rel]:
            raise StoreCorrupt(f"issue {n}: harness snapshot {rel} changed after it was queued")
    base, digests = harness_commit(repo, upstream, files, n)
    spec = issue_spec(dict(plan, budget=dict(b, max_requests=cap)), seg["entry"], seg["fetched"], repo, base,
                      upstream, digests)
    (state / "issues").mkdir(mode=0o700, exist_ok=True)
    RunStore.create(root, spec)
    log("issue_admitted", issue=n, max_requests=cap, baseline=base,
        queue_max_requests=b.get("queue_max_requests"))
    return "admitted"


# ---- the watch loop --------------------------------------------------------------------------------------------------
def run_watch(plan: dict[str, Any], plan_sha: str, state: Path, log, omega, stage_ms: int, repair_ms: int,
              stopped: Callable[[], bool], lister=None, fetch=None, clock=time.time, sleep=time.sleep,
              resumed: bool = False) -> dict[str, Any]:
    from .night_shift import acquire_repo, drive_issue, fetch_issue, issue_disposition, validate_issue_entry, PlanError, _git
    w = plan["watch"]
    label = w["label"]
    fx = plan.get("fixture") is True
    poll = int(w["poll_seconds"])
    reserve = int(w.get("rate_limit_reserve", 100))
    max_issues = int(w.get("max_issues", 10))
    hdir = Path(w["harness_dir"])
    watch = open_watch(state, plan, plan_sha, clock())
    deadline = float(watch["deadline_at"])
    upstream = plan["repo"]["commit"]
    if fx:
        repo = Path(plan["repo"]["local_fixture"])
        if _git(["rev-parse", "--verify", f"{upstream}^{{commit}}"], cwd=repo).strip() != upstream:
            raise PlanError("fixture commit not found")
        gh = None
        lister = lister or fixture_lister(Path(w["fixture_feed"]))
    else:
        gh = plan["repo"]["github"]
        repo = acquire_repo(gh, upstream, state / "repos" / gh.replace("/", "__"))
        lister = lister or gh_list_labeled
        fetch = fetch or fetch_issue
    log("watch_started", label=label, repo=gh or "TEST FIXTURE feed", poll_seconds=poll,
        deadline=_iso(deadline), remaining_seconds=round(deadline - clock(), 1), max_issues=max_issues,
        fixture=fx, resumed_watch=resumed)
    cur = load_cursor(state)
    results: dict[int, str] = {}
    settled: set[int] = set()
    idle_since: float | None = None
    stop_reason = "duration_reached"

    def poll_once() -> None:
        now = clock()
        r = lister(gh or "", label, cur.get("etag", ""))
        h = r.get("headers") or {}
        cur["polls"] = int(cur.get("polls", 0)) + 1
        cur["last_poll_at"] = round(now, 3)
        remaining = _int(h.get("x-ratelimit-remaining"))
        reset = _int(h.get("x-ratelimit-reset"))
        nxt = now + poll
        st = r.get("status")
        new: list[int] = []
        if st == 200:
            cur["failures"] = 0
            if h.get("etag"):
                cur["etag"] = h["etag"]
            have = {s["issue"] for s in segments(state)}
            for item in r["items"]:
                ok, why = eligibility(item, label)
                n = item.get("number") if isinstance(item, dict) else None
                if not isinstance(n, int) or n in have:
                    continue
                if ok:
                    hf = hdir / f"{n}.json"
                    if not hf.is_file():
                        ok, why = False, "needs a reproducer harness (none supplied at harness_dir)"
                if not ok:
                    if cur["ineligible"].get(str(n)) != why:
                        cur["ineligible"][str(n)] = why
                        log("issue_not_eligible", issue=n, reason=why)
                    continue
                if len(have) >= max_issues:
                    log("watch_max_issues_reached", issue=n, max_issues=max_issues)
                    break
                if remaining is not None and remaining <= reserve:
                    break                                   # keep the reserve; pick it up on a later poll
                try:
                    entry = validate_issue_entry(dict(json.loads(hf.read_text()), number=n), hdir)
                    fetched = _fixture_fetched(item) if fx else fetch(gh, n)
                except (PlanError, OSError, json.JSONDecodeError, KeyError, ValueError) as e:
                    why = f"harness or issue rejected: {e}"[:300]
                    if cur["ineligible"].get(str(n)) != why:
                        cur["ineligible"][str(n)] = why
                        log("issue_not_eligible", issue=n, reason=why)
                    continue
                seg = enqueue(state, plan_sha, n, fetched, entry, seq=len(have) + 1)
                if seg:
                    have.add(n)
                    new.append(n)
                    cur["ineligible"].pop(str(n), None)
                    log("issue_queued", issue=n, url=seg["url"], body_sha256=fetched["provenance"]["body_sha256"],
                        record_sha256=seg["record_sha256"])
        elif st == 304:
            cur["failures"] = 0
        elif st in (403, 429):
            ra = _int(h.get("retry-after"))
            if ra is not None:
                nxt = max(nxt, now + ra)
            if remaining == 0 and reset:
                nxt = max(nxt, reset + 1)
            if ra is None and remaining != 0:
                cur["failures"] = int(cur.get("failures", 0)) + 1
                nxt = max(nxt, now + min(MAX_BACKOFF, poll * 2 ** cur["failures"]))
            log("watch_rate_limited", http=st, retry_after=ra, ratelimit_remaining=remaining,
                next_poll=_iso(nxt))
        else:
            cur["failures"] = int(cur.get("failures", 0)) + 1
            nxt = now + min(MAX_BACKOFF, poll * 2 ** cur["failures"])
            log("watch_poll_failed", http=st, error=r.get("error", "")[:200], consecutive=cur["failures"],
                next_poll=_iso(nxt))
        if st in (200, 304) and remaining is not None and remaining <= reserve and reset:
            nxt = max(nxt, reset + 1)
            log("watch_rate_limit_reserve", ratelimit_remaining=remaining, reserve=reserve, next_poll=_iso(nxt))
        cur["next_poll_at"] = round(nxt, 3)
        _atomic_json(state / "watch-cursor.json", cur)
        log("watch_poll", http=st, new=new, ratelimit_remaining=remaining, next_poll=_iso(nxt),
            queued_total=len(segments(state)))

    try:
        while True:
            if stopped():
                stop_reason = "cancelled"
                break
            now = clock()
            if now >= deadline:
                break
            if now >= float(cur.get("next_poll_at", 0)):
                poll_once()
            for n in [x for x in settled if results.get(x) == "blocked"]:
                if issue_disposition(RunStore(state / "issues" / str(n))) == "authorized_replay":
                    settled.discard(n)          # an operator authorized the replay while the watch was running
                    log("issue_replay_authorized_during_watch", issue=n)
            pend = [s for s in segments(state) if s["issue"] not in settled]
            if pend:
                if idle_since is not None:
                    log("idle_ended", seconds=round(clock() - idle_since, 1))
                    idle_since = None
                seg = pend[0]
                n = seg["issue"]
                adm = admit_issue(plan, state, seg, repo, log)
                if adm != "admitted":
                    settled.add(n)
                    results[n] = adm
                    continue
                res = drive_issue(omega, state, {"queue_id": plan["queue_id"]}, n, log, stage_ms, repair_ms,
                                  deadline, should_stop=stopped)
                results[n] = res
                if res in ("unfinished",):
                    break                                   # the deadline passed mid-run; Omega keeps the run
                settled.add(n)
                continue
            if idle_since is None:
                idle_since = clock()
                log("idle_started", next_poll=_iso(float(cur.get("next_poll_at", 0))),
                    reason="no eligible queued issue; waiting for the next poll")
            wake = min(float(cur.get("next_poll_at", 0)), deadline)
            while clock() < wake and not stopped():
                sleep(min(1.0, max(0.0, wake - clock())))
    finally:
        if idle_since is not None:
            log("idle_ended", seconds=round(clock() - idle_since, 1))
        if stopped():
            stop_reason = "cancelled"
        log("watch_finished", reason=stop_reason, polls=cur.get("polls", 0), results=results,
            queued_total=len(segments(state)), deadline=_iso(deadline))
    return {"results": results, "reason": stop_reason}


def watch_queue(state: Path) -> dict[str, Any]:
    """The queue view used by the morning report and status: admitted issues (those with a RunStore)."""
    w = json.loads((state / "watch.json").read_text())
    segs = segments(state)
    return {"queue_id": w["queue_id"],
            "issues": [{"issue": s["issue"], "url": s["url"]} for s in segs
                       if (state / "issues" / str(s["issue"]) / "spec.json").exists()],
            "not_admitted": [{"issue": s["issue"], "url": s["url"], "title": s["fetched"]["title"]} for s in segs
                             if not (state / "issues" / str(s["issue"]) / "spec.json").exists()],
            "watch": w}


def watch_summary(state: Path, events: list[dict[str, Any]]) -> dict[str, Any]:
    w = json.loads((state / "watch.json").read_text())
    cur = load_cursor(state)
    idle = sum(float(e.get("seconds", 0)) for e in events if e["event"] == "idle_ended")
    # An idle period cut off by a crash has no idle_ended. It is reported as open, never invented.
    open_idle = 0
    depth = 0
    for e in events:
        if e["event"] == "idle_started":
            depth = 1
        elif e["event"] in ("idle_ended", "driver_started") and depth:
            if e["event"] == "driver_started":
                open_idle += 1
            depth = 0
    fin = [e for e in events if e["event"] == "watch_finished"]
    return {"label": w["label"], "repo": w["repo"], "started_at": _iso(w["started_at"]),
            "deadline_at": _iso(w["deadline_at"]), "duration_seconds": w["duration_seconds"],
            "polls": sum(1 for e in events if e["event"] == "watch_poll"),
            "polls_failed": sum(1 for e in events if e["event"] == "watch_poll_failed"),
            "rate_limited": sum(1 for e in events if e["event"] in ("watch_rate_limited", "watch_rate_limit_reserve")),
            "idle_seconds_logged": round(idle, 1), "idle_periods_cut_by_crash": open_idle + depth,
            "queued": sum(1 for e in events if e["event"] == "issue_queued"),
            "not_eligible": dict(cur.get("ineligible") or {}),
            "finished_reason": fin[-1]["reason"] if fin else None}


def request_cancel(state: Path, by: str, reason: str) -> dict[str, Any]:
    rec = {"by": by, "reason": reason, "requested_at": round(time.time(), 3)}
    try:
        _excl_write(state / "cancel.request", json.dumps(rec, sort_keys=True).encode())
    except FileExistsError:
        rec["note"] = "a cancel request was already pending"
    return rec


def consume_stale_cancel(state: Path, log) -> None:
    """A cancel request applies to the driver that was running when it was made. A new start archives it."""
    f = state / "cancel.request"
    if f.exists():
        dst = state / f"cancel.consumed-{int(time.time())}.json"
        os.replace(f, dst)
        log("cancel_request_archived_at_start", file=dst.name)


def _fixture_fetched(item: dict[str, Any]) -> dict[str, Any]:
    body = str(item.get("body") or "")
    n = int(item["number"])
    return {"number": n, "title": str(item.get("title", ""))[:500], "body": body[:60000],
            "provenance": {"source": "TEST FIXTURE feed (not a GitHub issue)", "url": f"fixture:issue/{n}",
                           "state": "fixture", "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
                           "fetched_at": _iso(time.time())}}


def _int(v: Any) -> int | None:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(t)))
