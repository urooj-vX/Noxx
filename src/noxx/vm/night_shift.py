"""Noxx Night Shift: the canonical execution path (Phase 8).

    noxx night-shift run     --plan PLAN.json --state-dir DIR      # start, or re-attach after a crash
    noxx night-shift status  --state-dir DIR
    noxx night-shift authorize-replay --state-dir DIR --issue N --attempt K --by NAME --reason TEXT
    noxx night-shift report  --state-dir DIR
    noxx night-shift cancel  --state-dir DIR --by NAME --reason TEXT   # graceful stop of a running driver

A plan with a `watch` section monitors a GitHub repository and label for a fixed duration (noxx.vm.night_watch).

The queue runs on real Omega (`omega serve`, SQLite store) using the `noxx-vm-issue-pipeline` workflow. Each
issue's stages run in disposable VMs, and Tirion runs only in a guest. All state is durable:
- the sealed queue file and the per-issue RunStore (sealed, chained stage records; the request budget; attempt
  intents);
- the Omega store and the dispatch records.
`run` is idempotent. After a crash or a pulled plug it re-attaches to the same Omega store:
- it continues interrupted runs and never re-dispatches finished issues;
- it never replays an uncertain repair attempt without a recorded authorization;
- it never retries rate-limit or budget failures on its own.

It publishes nothing: no push, no PR. The morning report lists each candidate for a human to review.

The plan file is operator-authored and lives outside the repository. See PHASE_8_REAL_WORLD_INTEGRATION_REPORT.md
for its format.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .run_store import RunStore, StoreCorrupt, canonical, seal

ROOT = Path(__file__).resolve().parents[3]
ENTRY = "noxx-vm-issue-pipeline"
TERMINAL = ("succeeded", "failed", "cancelled", "interrupted")
_GH_REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}\Z")
_HEX40 = re.compile(r"^[0-9a-f]{40}\Z")
WATCH_MIN_POLL = 60
_REL = re.compile(r"^(?!/)(?!.*(?:^|/)\.\.(?:/|$))(?!.*(?:^|/)\.git(?:/|$))[A-Za-z0-9_./-]{1,200}$")


_API_PATH = re.compile(r"(/[A-Za-z0-9_][A-Za-z0-9_.:-]{0,200}){1,6}(\?[A-Za-z0-9_=&.:-]{0,200})?")


class PlanError(Exception):
    pass


def now_iso(t: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


# ---- durable log ---------------------------------------------------------------------------------------------
def publishable(text: str, state: Path) -> str:
    """Logs and reports are written to be published (the hackathon's runs/ folder): the state directory is shown
    as $STATE and the account home as ~, so no machine path leaves the host. Applied to every line written."""
    from .supervisor import real_home
    for full, short in ((str(state.resolve()), "$STATE"), (str(state), "$STATE"), (str(real_home()), "~")):
        if full and full not in ("/", "."):
            text = text.replace(full, short)
    return text


class EventLog:
    """Append-only, fsynced, timestamped log: events.jsonl (machine) + night-shift.log (human)."""

    def __init__(self, state: Path) -> None:
        self.state = state
        self.jsonl, self.text = state / "events.jsonl", state / "night-shift.log"

    def __call__(self, event: str, **kw: Any) -> None:
        t = time.time()
        rec = json.loads(publishable(json.dumps({"t": round(t, 3), "ts": now_iso(t), "event": event, **kw},
                                                sort_keys=True), self.state))
        kw = {k: v for k, v in rec.items() if k not in ("t", "ts", "event")}
        line = f"{now_iso(t)}  {event}" + "".join(f"  {k}={json.dumps(v, sort_keys=True)[:300]}" for k, v in kw.items())
        for path, data in ((self.jsonl, json.dumps(rec, sort_keys=True)), (self.text, line)):
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                os.write(fd, (data + "\n").encode())
                os.fsync(fd)
            finally:
                os.close(fd)
        print(line, flush=True)


# ---- plan, ingestion and acquisition ------------------------------------------------------------------------
def load_plan(path: Path) -> dict[str, Any]:
    plan = json.loads(path.read_text(encoding="utf-8"))
    if plan.get("v") != 1 or not re.match(r"^[a-z0-9][a-z0-9-]{2,60}$", str(plan.get("queue_id", ""))):
        raise PlanError("plan needs v=1 and a queue_id of [a-z0-9-]")
    repo = plan.get("repo") or {}
    if not _HEX40.match(str(repo.get("commit", ""))):
        raise PlanError("plan.repo needs a full 40-hex commit")
    if plan.get("fixture") is True:
        # Explicitly identified TEST FIXTURE: a local repository and issue text taken from the plan. Every record
        # says so; it is never presented as a GitHub issue.
        if repo.get("github") or not Path(str(repo.get("local_fixture", ""))).is_absolute():
            raise PlanError("a fixture plan needs repo.local_fixture (absolute path) and no repo.github")
        if any(not isinstance(it.get("fixture_issue"), dict) for it in plan.get("issues") or []):
            raise PlanError("every issue of a fixture plan needs fixture_issue {title, body}")
    elif not _GH_REPO.match(str(repo.get("github", ""))) or "local_fixture" in repo:
        raise PlanError("plan.repo needs github 'owner/name' (local repositories are allowed only in fixture plans)")
    plan_dir = path.resolve().parent
    plan["issues"] = list(plan.get("issues") or [])
    if plan.get("watch") is not None:
        _validate_watch(plan, plan_dir)
    elif not plan["issues"]:
        raise PlanError("plan.issues is empty")
    seen = set()
    for i, it in enumerate(plan["issues"]):
        n = int(it["number"])
        if n in seen:
            raise PlanError(f"duplicate issue {n} in plan")
        seen.add(n)
        plan["issues"][i] = validate_issue_entry(it, plan_dir)
    b = plan.get("budget") or {}
    if "queue_max_requests" in b and (not isinstance(b["queue_max_requests"], int) or b["queue_max_requests"] < 0):
        raise PlanError("budget.queue_max_requests must be a non-negative integer")
    mode = (plan.get("provider") or {}).get("mode")
    if mode not in ("disabled", "fixture", "openrouter", "gemini"):
        raise PlanError("plan.provider.mode must be disabled, fixture, openrouter or gemini (no implicit default)")
    if mode == "gemini" and plan["provider"].get("free_tier_no_billing_confirmed") is not True:
        raise PlanError("gemini mode needs provider.free_tier_no_billing_confirmed=true: the free tier is free only "
                        "while the key's project has no billing linked, which Noxx cannot check")
    if "min_interval_seconds" in plan["provider"]:
        mi = plan["provider"]["min_interval_seconds"]
        # 12 s keeps a run under a 5 requests/minute free tier; 120 s is the slowest useful pacing.
        if mode not in ("openrouter", "gemini") or isinstance(mi, bool) or not isinstance(mi, (int, float)) \
                or not 12 <= mi <= 120:
            raise PlanError("provider.min_interval_seconds must be between 12 and 120, for a real provider only")
    if mode == "fixture" and plan.get("fixture") is not True:
        raise PlanError("the deterministic fixture model may only serve a plan marked \"fixture\": true "
                        "(never a real GitHub issue)")
    for key, lo, hi in _PLAN_LIMITS:
        if key in plan:
            v = plan[key]
            # bool is an int subclass; NaN and infinity fail the range check (an infinite deadline never ends)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not (lo <= v <= hi):
                raise PlanError(f"plan.{key} must be a number from {lo} to {hi}")
    return plan


# Bounds on the plan's timing and retry fields: they feed deadlines and loop conditions.
_PLAN_LIMITS = (("max_queue_seconds", 60, 86_400), ("stage_timeout_ms", 1_000, 21_600_000),
                ("repair_timeout_ms", 1_000, 21_600_000), ("repair_seconds", 10, 21_600),
                ("max_repair_attempts", 1, 10))


def validate_issue_entry(it: dict[str, Any], base_dir: Path) -> dict[str, Any]:
    """One issue's operator-supplied harness: a pinned reproducer (as a harness file) and the test command.
    Harness sources resolve relative to `base_dir` (the plan's directory, or the watch harness directory)."""
    it = dict(it)
    n = int(it["number"])
    if n <= 0:
        raise PlanError(f"issue number {n} is invalid")
    if not _REL.match(str(it.get("reproducer", ""))):
        raise PlanError(f"issue {n}: reproducer must be a safe repo-relative path")
    for rel in (it.get("harness_files") or {}):
        if not _REL.match(rel):
            raise PlanError(f"issue {n}: unsafe harness path {rel!r}")
    if it["reproducer"] not in (it.get("harness_files") or {}):
        raise PlanError(f"issue {n}: the reproducer must be supplied as a harness file (it is pinned and immutable)")
    if not isinstance(it.get("tests"), list) or not it["tests"] or not all(isinstance(x, str) for x in it["tests"]):
        raise PlanError(f"issue {n}: tests must be a non-empty argv list")
    it["harness_files"] = {rel: str((base_dir / Path(src).expanduser()).resolve())
                           for rel, src in (it.get("harness_files") or {}).items()}
    return it


def _validate_watch(plan: dict[str, Any], plan_dir: Path) -> None:
    w = plan["watch"]
    fx = plan.get("fixture") is True
    if not isinstance(w, dict) or not re.match(r"^[A-Za-z0-9 ._:/-]{1,50}$", str(w.get("label", ""))):
        raise PlanError("watch.label must be 1-50 characters of [A-Za-z0-9 ._:/-]")
    lo = 1 if fx else WATCH_MIN_POLL
    for k, lo_k, hi_k in (("poll_seconds", lo, 3600), ("duration_seconds", lo, 24 * 3600), ("max_issues", 1, 50),
                          ("rate_limit_reserve", 0, 4000)):
        if k in w and (not isinstance(w[k], int) or not lo_k <= w[k] <= hi_k):
            raise PlanError(f"watch.{k} must be an integer in [{lo_k}, {hi_k}]")
    for k in ("poll_seconds", "duration_seconds"):
        if k not in w:
            raise PlanError(f"watch.{k} is required (no implicit default)")
    hd = (plan_dir / Path(str(w.get("harness_dir", ""))).expanduser()).resolve()
    if not w.get("harness_dir") or not hd.is_dir():
        raise PlanError("watch.harness_dir must name an existing directory of <issue>.json harness files")
    w["harness_dir"] = str(hd)
    if fx:
        feed = (plan_dir / Path(str(w.get("fixture_feed", ""))).expanduser()).resolve()
        if not w.get("fixture_feed"):
            raise PlanError("a fixture watch plan needs watch.fixture_feed (a local JSON stand-in for GitHub)")
        w["fixture_feed"] = str(feed)
    elif "fixture_feed" in w:
        raise PlanError("watch.fixture_feed is allowed only in a plan marked \"fixture\": true")


def fetch_issue(repo: str, number: int, runner=subprocess.run) -> dict[str, Any]:
    """Read one GitHub issue with the host `gh` CLI (read-only). Returns the issue and its provenance."""
    p = runner(["gh", "api", f"repos/{repo}/issues/{int(number)}"], capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise PlanError(f"gh api failed for {repo}#{number}: {p.stderr.strip()[:200]}")
    raw = p.stdout
    if len(raw) > 2_000_000:
        raise PlanError("issue payload too large")
    d = json.loads(raw)
    if "pull_request" in d:
        raise PlanError(f"{repo}#{number} is a pull request, not an issue")
    if int(d.get("number", -1)) != int(number):
        raise PlanError("GitHub returned a different issue number")
    url = str(d.get("html_url", ""))
    if not url.startswith(f"https://github.com/{repo}/issues/"):
        raise PlanError(f"unexpected issue URL {url!r}")
    body = d.get("body") or ""
    return {"number": int(number), "title": str(d.get("title", ""))[:500], "body": body[:60000],
            "provenance": {"repo": repo, "url": url, "state": d.get("state"), "author": (d.get("user") or {}).get("login"),
                           "created_at": d.get("created_at"), "updated_at": d.get("updated_at"),
                           "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
                           "payload_sha256": hashlib.sha256(raw.encode()).hexdigest(), "fetched_at": now_iso(),
                           "body_truncated": len(body) > 60000}}


def _git(args: list[str], cwd: Path | None = None, timeout: int = 300) -> str:
    from ..git_ops import _clean_host_git_env
    env = _clean_host_git_env()
    env["GIT_LFS_SKIP_SMUDGE"] = "1"
    p = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.file.allow=never",
                        "-c", "core.fsmonitor=false", *args], cwd=cwd, env=env, capture_output=True, text=True,
                       timeout=timeout)
    if p.returncode != 0:
        raise PlanError(f"git {args[0]} failed: {p.stderr.strip()[:300]}")
    return p.stdout


def acquire_repo(github: str, commit: str, dest: Path) -> Path:
    """Clone (no checkout, no hooks, no LFS smudge, no tags) and verify `commit` exists. Reused when present."""
    if not (dest / ".git").is_dir():
        if dest.exists():
            raise PlanError(f"{dest} exists but is not a clone")
        _git(["clone", "--no-checkout", "--no-tags", "--quiet", f"https://github.com/{github}.git", str(dest)], timeout=600)
    if _git(["rev-parse", "--verify", f"{commit}^{{commit}}"], cwd=dest).strip() != commit:
        raise PlanError(f"commit {commit} not found in {github}")
    return dest


def harness_commit(repo: Path, upstream: str, files: dict[str, Path], issue: int) -> tuple[str, dict[str, str]]:
    """Baseline = upstream + one commit adding the operator-supplied reproducer/harness files (never edits)."""
    from ..git_ops import _ls_tree_full, build_candidate_commit
    existing = _ls_tree_full(repo, upstream)
    changes, digests = {}, {}
    for rel, src in sorted(files.items()):
        if rel in existing:
            raise PlanError(f"harness file {rel} already exists upstream; harness files may only add")
        data = Path(src).expanduser().read_bytes()
        changes[rel] = ("100644", data)
        digests[rel] = hashlib.sha256(data).hexdigest()
    base = build_candidate_commit(repo, upstream, changes, message=f"noxx harness for issue {issue} (operator-supplied)")
    _git(["update-ref", f"refs/noxx/harness/{issue}", base], cwd=repo)
    return base, digests


def issue_spec(plan: dict[str, Any], it: dict[str, Any], fetched: dict[str, Any], repo: Path, base: str,
               upstream: str, digests: dict[str, str]) -> dict[str, Any]:
    from .supervisor import default_vm_dir
    n = int(it["number"])
    prot = sorted(set(it.get("protected") or ["tests/"]) | set((it.get("harness_files") or {}).keys()))
    spec = {"v": 1, "run_id": f"{plan['queue_id']}-issue-{n}", "repo": str(repo), "baseline": base,
            "vm_dir": str(default_vm_dir()),
            "issue": {"id": n, "title": fetched["title"], "body": fetched["body"], "reproducer": it["reproducer"],
                      "tests": list(it["tests"]), "protected": prot, "expected_failure": it.get("expected_failure")},
            "provenance": {"issue": fetched["provenance"], "upstream_commit": upstream, "harness_commit": base,
                           "harness_files_sha256": digests, "reproducer_author": "operator (harness file)"},
            "provider": _resolve_home(plan["provider"], ("key_file", "quota_file")),
            "budget": plan.get("budget") or {"max_requests": 20},
            "repair_seconds": int(plan.get("repair_seconds", 1200)),
            "max_repair_attempts": int(plan.get("max_repair_attempts", 1))}
    if plan.get("sonar"):
        spec["sonar"] = _resolve_home(plan["sonar"], ("token_file",))
    return spec


def _resolve_home(section: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    """Expand a leading `~/` with the REAL account home, here in the driver: stages run under Omega's private
    HOME, where `~` would silently point inside the state directory."""
    from .supervisor import real_home
    out = dict(section)
    for k in keys:
        v = out.get(k)
        if isinstance(v, str) and (v == "~" or v.startswith("~/")):
            out[k] = str(real_home() / v[2:]) if v != "~" else str(real_home())
    return out


def prepare_queue(plan: dict[str, Any], plan_sha: str, state: Path, log: EventLog, fetch=fetch_issue) -> dict[str, Any]:
    qf = state / "queue.json"
    if qf.exists():
        q = json.loads(qf.read_text())
        if seal({k: v for k, v in q.items() if k != "record_sha256"})["record_sha256"] != q.get("record_sha256"):
            raise StoreCorrupt("queue.json seal mismatch")
        if q["plan_sha256"] != plan_sha:
            raise PlanError("this state dir belongs to a different plan; refusing to mix queues")
        return q
    upstream = plan["repo"]["commit"]
    if plan.get("fixture") is True:
        gh = None
        repo = Path(plan["repo"]["local_fixture"])
        if _git(["rev-parse", "--verify", f"{upstream}^{{commit}}"], cwd=repo).strip() != upstream:
            raise PlanError("fixture commit not found")
        log("acquire_repo", fixture=True, path=str(repo), commit=upstream)
    else:
        gh = plan["repo"]["github"]
        log("acquire_repo", repo=gh, commit=upstream)
        repo = acquire_repo(gh, upstream, state / "repos" / gh.replace("/", "__"))
    entries = []
    for it in plan["issues"]:
        n = int(it["number"])
        if gh is None:
            fi = it["fixture_issue"]
            fetched = {"number": n, "title": str(fi["title"]), "body": str(fi["body"]),
                       "provenance": {"source": "TEST FIXTURE from the plan (not a GitHub issue)", "url": f"fixture:issue/{n}",
                                      "state": "fixture", "body_sha256": hashlib.sha256(str(fi["body"]).encode()).hexdigest(),
                                      "fetched_at": now_iso()}}
        else:
            fetched = fetch(gh, n)
        log("issue_ingested", issue=n, url=fetched["provenance"]["url"], state=fetched["provenance"]["state"],
            body_sha256=fetched["provenance"]["body_sha256"])
        files = {rel: Path(src) for rel, src in (it.get("harness_files") or {}).items()}
        base, digests = harness_commit(repo, upstream, files, n)
        spec = issue_spec(plan, it, fetched, repo, base, upstream, digests)
        root = state / "issues" / str(n)
        if (root / "spec.json").exists():
            st = RunStore(root)
            old, _ = st.spec()
            if {k: v for k, v in old.items() if k != "issue"} != {k: v for k, v in spec.items() if k != "issue"}:
                raise PlanError(f"issue {n}: existing run state does not match this plan")
        else:
            (state / "issues").mkdir(mode=0o700, exist_ok=True)
            RunStore.create(root, spec)
        entries.append({"issue": n, "url": fetched["provenance"]["url"], "baseline": base, "upstream": upstream})
    q = seal({"v": 1, "queue_id": plan["queue_id"], "plan_sha256": plan_sha, "created_at": now_iso(), "issues": entries})
    fd = os.open(qf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(canonical(q))
        fh.flush()
        os.fsync(fh.fileno())
    log("queue_sealed", issues=[e["issue"] for e in entries], record_sha256=q["record_sha256"])
    return q


# ---- Omega -----------------------------------------------------------------------------------------------------
class Omega:
    """The real `omega serve` for omega/omega.studio.json, owned by this driver (own process group)."""

    def __init__(self, state: Path, log: EventLog, python: str) -> None:
        self.dir = state / "omega"
        self.dir.mkdir(mode=0o700, exist_ok=True)
        self.log, self.python, self.proc, self.url, self.n = log, python, None, None, 0
        self.token = self.dir / "omega.token"

    @staticmethod
    def _lstart(pid: int) -> str:
        """Start time of a live process ('' if absent or a zombie, which can no longer act)."""
        p = subprocess.run(["/bin/ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True)
        out = p.stdout.strip()
        if not out or out.split()[0].startswith("Z"):
            return ""
        return out.split(None, 1)[1].strip() if len(out.split(None, 1)) > 1 else ""

    def stop_stale(self) -> None:
        """A driver that died (kill -9, closed terminal) can leave its `omega serve` group running. Stop exactly
        that group (pid AND start time must match the record) before a second server could open the store."""
        rec_p = self.dir / "serve.pid.json"
        if not rec_p.exists():
            return
        rec = json.loads(rec_p.read_text())
        pid = int(rec["pid"])
        if rec.get("lstart") and self._lstart(pid) == rec["lstart"]:
            self.log("omega_stale_server_found", pid=pid, lstart=rec["lstart"])
            try:
                os.killpg(pid, signal.SIGTERM)
                for _ in range(120):
                    if self._lstart(pid) != rec["lstart"]:
                        break
                    time.sleep(0.5)
                else:
                    os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            self.log("omega_stale_server_stopped", pid=pid)
        rec_p.unlink()

    def start(self, stage_ms: int, repair_ms: int) -> None:
        self.stop_stale()
        self.n = len(list(self.dir.glob("serve-*.log"))) + 1
        out = self.dir / f"serve-{self.n}.log"
        home = self.dir / "home"
        home.mkdir(mode=0o700, exist_ok=True)
        env = {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", "HOME": str(home), "OMEGA_FI_TRACING": "off",
               "NOXX_ROOT": str(ROOT), "NOXX_PYTHON": self.python, "PYTHONDONTWRITEBYTECODE": "1",
               "NOXX_VM_STAGE_TIMEOUT_MS": str(stage_ms), "NOXX_VM_REPAIR_TIMEOUT_MS": str(repair_ms)}
        args = [str(ROOT / "omega" / "node_modules" / ".bin" / "omega"), "serve", "--project",
                str(ROOT / "omega" / "omega.studio.json"), "--port", "0", "--store", str(self.dir / "store.sqlite"),
                "--token-file", str(self.token), "--no-studio", "--grace-ms", "5000"]
        if not self.token.exists():
            args.append("--create-token-file")
        self.proc = subprocess.Popen(args, cwd=ROOT / "omega", env=env, stdout=open(out, "wb"),
                                     stderr=subprocess.STDOUT, start_new_session=True)
        (self.dir / "serve.pid.json").write_text(json.dumps({"pid": self.proc.pid, "lstart": self._lstart(self.proc.pid)}))
        deadline = time.time() + 120
        while time.time() < deadline:
            txt = out.read_text(errors="replace")
            m = re.search(r"URL\s+(http://127\.0\.0\.1:\d+)", txt)
            if m:
                self.url = m.group(1)
                st, entries = self.api("GET", "/entries")
                if st == 200:
                    ready = {e.get("id"): e.get("status") for e in (entries.get("entries") if isinstance(entries, dict) else entries) or []}
                    if ready.get(ENTRY) != "ready":
                        self.stop()
                        raise RuntimeError(f"Omega entry {ENTRY} is not ready: {ready}")
                    self.log("omega_started", pid=self.proc.pid, url=self.url, serve_log=out.name)
                    return
            if self.proc.poll() is not None:
                raise RuntimeError(f"omega serve exited {self.proc.returncode}; see {out}")
            time.sleep(0.5)
        self.stop()
        raise RuntimeError("omega serve did not become ready")

    def api(self, method: str, path: str, body: Any = None, headers: dict | None = None, timeout: int = 60):
        # Run and thread ids come back from Omega and from state files: only plain path segments reach the URL.
        if not _API_PATH.fullmatch(path) or ".." in path:
            raise RuntimeError(f"refusing an unexpected Omega API path: {path[:80]!r}")
        h = {"Authorization": "Bearer " + self.token.read_text().strip(), "Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(self.url + "/studio/v1" + path, method=method, headers=h,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read() or b"null")
            except ValueError:
                return e.code, None
        except (urllib.error.URLError, OSError) as e:
            return 0, {"error": str(e)[:200]}

    def run_status(self, run_id: str) -> tuple[str | None, dict]:
        st, r = self.api("GET", f"/runs/{run_id}")
        r = (r or {}).get("run", r) if isinstance(r, dict) else {}
        return (r or {}).get("status"), r or {}

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait(timeout=10)
            self.log("omega_stopped", pid=self.proc.pid)
        (self.dir / "serve.pid.json").unlink(missing_ok=True)


# ---- driving one issue -------------------------------------------------------------------------------------------
def _dispatch_path(state: Path, n: int, k: int) -> Path:
    return state / "dispatch" / f"{n}.{k}.json"


def dispatches(state: Path, n: int) -> list[dict[str, Any]]:
    out, k = [], 1
    while _dispatch_path(state, n, k).exists():
        out.append(json.loads(_dispatch_path(state, n, k).read_text()))
        k += 1
    return out


def _record_dispatch(state: Path, n: int, k: int, rec: dict[str, Any]) -> None:
    (state / "dispatch").mkdir(mode=0o700, exist_ok=True)
    fd = os.open(_dispatch_path(state, n, k), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(rec, fh, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())


def issue_disposition(store: RunStore) -> str:
    """done | blocked | authorized_replay | pending, from the issue's own durable records."""
    if (store.root / "report.json").exists():
        return "done"
    hist = store.attempt_history()
    if hist:
        last = hist[-1]
        if last.get("replay_authorized") and store.load("repair") is None:
            return "authorized_replay"
        if store.load("repair") is None and (last.get("finished") is None or last["finished"].get("status") != "completed"):
            return "blocked"
    return "pending"


def drive_issue(omega: Omega, state: Path, queue: dict[str, Any], n: int, log: EventLog, stage_ms: int, repair_ms: int,
                deadline: float, should_stop=lambda: False) -> str:
    from .stage_cli import summarize, write_report
    store = RunStore(state / "issues" / str(n))
    disp = issue_disposition(store)
    prior = dispatches(state, n)
    if disp == "done":
        log("issue_skipped_already_done", issue=n)
        return "done"
    thread = f"{queue['queue_id']}-issue-{n}"
    payload = {"issueNumber": n, "configPath": str(store.root / "spec.json"), "runId": store.spec()[0]["run_id"],
               "stageTimeoutMs": stage_ms, "repairTimeoutMs": repair_ms}
    run_id = prior[-1]["omega_run_id"] if prior else None
    status = omega.run_status(run_id)[0] if run_id else None
    if run_id and status == "interrupted":
        st, _ = omega.api("POST", f"/runs/{run_id}/continue", {}, {"Prefer": "respond-async"})
        log("omega_continue", issue=n, omega_run_id=run_id, http=st)
    elif run_id and status in ("running", "queued", "pending"):
        log("omega_reattach", issue=n, omega_run_id=run_id, status=status)
    elif run_id and disp == "authorized_replay":
        st, r = omega.api("POST", f"/runs/{run_id}/rerun", {}, {"Prefer": "respond-async"})
        new = (r or {}).get("id") or ((r or {}).get("run") or {}).get("id")
        if st not in (200, 201, 202) or not new:
            log("omega_rerun_failed", issue=n, http=st)
            return "blocked"
        _record_dispatch(state, n, len(prior) + 1, {"omega_run_id": new, "kind": "rerun_after_authorization",
                                                    "rerun_of": run_id, "t": now_iso()})
        log("omega_rerun_after_authorization", issue=n, omega_run_id=new, rerun_of=run_id)
        run_id = new
    elif run_id and disp == "blocked":
        log("issue_blocked_needs_operator", issue=n, omega_run_id=run_id, attempts=store.attempt_history()[-1:])
        return "blocked"
    elif run_id and status in ("failed", "cancelled", "succeeded"):
        pass   # finished earlier; fall through to classification below without re-dispatching
    else:
        omega.api("POST", "/threads", {"entryId": ENTRY, "threadId": thread, "ifExists": "do_nothing"})
        k = len(prior) + 1
        key = f"{thread}-d{k}"
        st, r = omega.api("POST", f"/threads/{thread}/runs", {"input": payload},
                          {"Prefer": "respond-async", "Idempotency-Key": key})
        new = (r or {}).get("id") or ((r or {}).get("run") or {}).get("id")
        if st not in (200, 201, 202) or not new:
            raise RuntimeError(f"Omega refused the run for issue {n}: HTTP {st}")
        _record_dispatch(state, n, k, {"omega_run_id": new, "kind": "initial" if k == 1 else "redispatch",
                                       "idempotency_key": key, "t": now_iso()})
        log("omega_run_started", issue=n, omega_run_id=new, thread=thread, idempotency_key=key)
        run_id = new
    status, run, cancel_sent = None, {}, None
    while time.time() < deadline or cancel_sent:
        status, run = omega.run_status(run_id)
        if status in TERMINAL:
            break
        if cancel_sent is None and should_stop():
            st, _ = omega.api("POST", f"/runs/{run_id}/cancel", {})
            log("omega_cancel_requested", issue=n, omega_run_id=run_id, http=st)
            cancel_sent = time.time()
        if cancel_sent and time.time() - cancel_sent > 180:
            break
        time.sleep(2)
    steps = [(s.get("nodeId"), s.get("status")) for s in run.get("steps") or []]
    log("omega_run_finished", issue=n, omega_run_id=run_id, status=status, steps=steps)
    if status not in ("succeeded", "failed", "cancelled"):
        return "unfinished"
    if cancel_sent:
        return "cancelled"
    if issue_disposition(store) in ("blocked",):
        err = next((str(s.get("error"))[:300] for s in run.get("steps") or [] if s.get("status") == "failed"), "")
        log("issue_blocked_needs_operator", issue=n, reason=err)
        return "blocked"
    if not (store.root / "report.json").exists():
        s = summarize(store)
        if s["outcome"] not in ("IN_PROGRESS",):
            write_report(store)
        else:
            err = next((str(s2.get("error"))[:300] for s2 in run.get("steps") or [] if s2.get("status") == "failed"), "")
            log("issue_failed_before_outcome", issue=n, reason=err)
            return "failed"
    return "done"


# ---- morning report -------------------------------------------------------------------------------------------------
def morning_report(state: Path, queue: dict[str, Any]) -> tuple[Path, Path]:
    from .stage_cli import summarize
    events = [json.loads(ln) for ln in (state / "events.jsonl").read_text().splitlines() if ln.strip()]
    rows = []
    for e in queue["issues"]:
        n = e["issue"]
        store = RunStore(state / "issues" / str(n))
        spec, _ = store.spec()
        s = summarize(store)
        ver = store.load("verify")
        rows.append({"issue": n, "url": e["url"], "title": spec["issue"]["title"], "summary": s,
                     "failed_gates": (ver or {}).get("outputs", {}).get("failed_gates"),
                     "disposition": issue_disposition(store), "dispatches": dispatches(state, n),
                     "provenance": spec.get("provenance")})
    restarts = [x for x in events if x["event"] == "driver_started" and x.get("resumed")]
    doc = {"v": 1, "queue_id": queue["queue_id"], "generated_at": now_iso(),
           "first_event": events[0]["ts"] if events else None, "last_event": events[-1]["ts"] if events else None,
           "driver_restarts": len(restarts), "issues": rows, "not_admitted": queue.get("not_admitted") or []}
    if queue.get("watch"):
        from .night_watch import watch_summary
        doc["watch"] = watch_summary(state, events)
    j = state / "morning-report.json"
    tmp = j.with_suffix(".tmp")
    tmp.write_text(publishable(json.dumps(doc, indent=2, sort_keys=True), state))
    os.replace(tmp, j)
    L = [f"# Noxx morning report: {queue['queue_id']}", "",
         f"Generated {doc['generated_at']}. The log runs from {doc['first_event']} to {doc['last_event']}, with "
         f"{doc['driver_restarts']} resumed start(s) of the driver.", ""]
    needs = []
    if doc.get("watch"):
        w = doc["watch"]
        L += ["## Watch", "",
              f"- Watched `{w['repo']}` for open issues labelled `{w['label']}`, from {w['started_at']} until "
              f"{w['deadline_at']} ({w['duration_seconds']} s planned). Finished: {w['finished_reason'] or 'not recorded (the driver did not exit cleanly)'}.",
              f"- {w['polls']} poll(s): {w['polls_failed']} failed, {w['rate_limited']} rate-limit pause(s). "
              f"{w['queued']} issue(s) queued.",
              f"- Idle (nothing eligible to run): {w['idle_seconds_logged']} s logged"
              + (f"; {w['idle_periods_cut_by_crash']} idle period(s) ended without a record (driver killed)" if w['idle_periods_cut_by_crash'] else "")
              + ".", ""]
        for n, why in sorted(w["not_eligible"].items(), key=lambda x: int(x[0])):
            L.append(f"- #{n} not run: {why}")
            if "harness" in why:
                needs.append(f"#{n}: labelled, but has no operator reproducer harness; Noxx did not run it")
        L.append("")
    for x in doc["not_admitted"]:
        L.append(f"- #{x['issue']} queued but not dispatched (queue budget exhausted or the watch ended first): {x['title']}")
        needs.append(f"#{x['issue']}: queued, not dispatched")
    for r in rows:
        s = r["summary"]
        L += [f"## #{r['issue']}: {r['title']}", f"{r['url']}", "",
              f"- **Outcome: {s['product_outcome'] or 'unfinished'}** ({s['outcome']}). {s.get('reason') or ''}",
              f"- Inference: provider `{s['provider_mode']}`, real model inference **{'yes' if s['real_inference'] else 'NO'}**",
              f"- Requests used: {s['budget']['used']}/{s['budget']['max_requests']}; repair attempts: "
              + (", ".join(f"#{a['attempt']} {a['status']}" for a in s['repair_attempts']) or "none")]
        if s.get("candidate"):
            L.append(f"- Candidate commit `{s['candidate']}` (unpublished; review with `git -C {Path(store.spec()[0]['repo'])} show {s['candidate'][:12]}`)")
        sq = (s.get("gates") or {}).get("sonar_quality_gate") or {}
        if sq:
            L.append(f"- SonarQube: **{sq.get('status')}** {sq.get('analysis_id', '')} {sq.get('reason', '')}".rstrip())
        if r["failed_gates"]:
            L.append("- Not 'reproduced and fixed' because: " + "; ".join(r["failed_gates"]))
        L.append("")
        if r["disposition"] == "blocked":
            needs.append(f"#{r['issue']}: a repair attempt ended without a result. Replaying it needs "
                         f"`noxx night-shift authorize-replay --issue {r['issue']} ...`")
        if s["outcome"] == "IN_PROGRESS":
            why = next((x.get("reason", "") for x in reversed(events)
                        if x.get("issue") == r["issue"] and x["event"] == "issue_failed_before_outcome"), "")
            needs.append(f"#{r['issue']}: the run stopped before an outcome; {why.splitlines()[0] if why else 'see night-shift.log'}")
            L.insert(len(L) - 1, f"- Stopped before an outcome: {why.splitlines()[0] if why else 'see night-shift.log'}")
        if s.get("product_outcome") == "reproduced and fixed":
            needs.append(f"#{r['issue']}: review candidate {s['candidate'][:12]}; nothing was pushed or opened")
        if sq.get("status") == "INCOMPLETE" and s.get("candidate"):
            needs.append(f"#{r['issue']}: SonarQube gate not bound ({sq.get('reason', '')})")
    L += ["## Needs you", ""] + ([f"- {x}" for x in needs] or ["- nothing"]) + [""]
    m = state / "morning-report.md"
    tmp = m.with_suffix(".tmp")
    tmp.write_text(publishable("\n".join(L), state))
    os.replace(tmp, m)
    return m, j


# ---- commands ------------------------------------------------------------------------------------------------------
def _vm_state() -> dict[str, Any]:
    from .supervisor import default_vm_dir
    vm = default_vm_dir()
    try:
        return {"runs": sorted(os.listdir(vm / "runs")),
                "ledger": sorted(x for x in os.listdir(vm / "ledger") if not x.startswith("."))}
    except OSError as e:
        return {"error": str(e)}


def cmd_run(a: argparse.Namespace) -> int:
    state = Path(a.state_dir).resolve()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.stat().st_uid != os.getuid() or state.stat().st_mode & 0o077:
        print("night-shift: state dir must be owner-only (0700)", file=sys.stderr)
        return 2
    lockfd = os.open(state / "driver.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lockfd)
        print("night-shift: another driver holds this state dir", file=sys.stderr)
        return 3
    try:
        return _run_locked(a, state)
    finally:
        os.close(lockfd)   # releases the driver lock


def _run_locked(a: argparse.Namespace, state: Path) -> int:
    log = EventLog(state)
    plan_raw = Path(a.plan).read_bytes()
    plan = load_plan(Path(a.plan))
    plan_sha = hashlib.sha256(plan_raw).hexdigest()
    from . import night_watch as nw
    watching = plan.get("watch") is not None
    resumed = (state / ("watch.json" if watching else "queue.json")).exists()
    log("driver_started", pid=os.getpid(), resumed=resumed, plan_sha256=plan_sha, mode="watch" if watching else "queue",
        provider_mode=plan["provider"]["mode"], real_inference=plan["provider"]["mode"] in ("openrouter", "gemini"),
        vm_state=_vm_state())
    nw.consume_stale_cancel(state, log)
    queue = None if watching else prepare_queue(plan, plan_sha, state, log)
    stage_ms = int(plan.get("stage_timeout_ms", 900_000))
    repair_ms = int(plan.get("repair_timeout_ms", 1_800_000))
    omega = Omega(state, log, a.python)
    stop = {"sig": None}

    def _on_signal(signum, _frm):
        stop["sig"] = signal.Signals(signum).name
        raise KeyboardInterrupt
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, _on_signal)
    results: dict[int, str] = {}
    cancelled = {"v": False}

    def stopped() -> bool:
        if not cancelled["v"] and (state / "cancel.request").exists():
            cancelled["v"] = True
            log("cancel_requested", request=json.loads((state / "cancel.request").read_text() or "{}"))
        return cancelled["v"] or stop["sig"] is not None
    try:
        if watching:
            nw.open_watch(state, plan, plan_sha, time.time())   # fixes the deadline before Omega starts
        omega.start(stage_ms, repair_ms)
        if watching:
            results = nw.run_watch(plan, plan_sha, state, log, omega, stage_ms, repair_ms, stopped,
                                   resumed=resumed)["results"]
        else:
            deadline = time.time() + float(plan.get("max_queue_seconds", 6 * 3600 + 1800))
            for e in queue["issues"]:
                if stopped():
                    break
                results[e["issue"]] = drive_issue(omega, state, queue, e["issue"], log, stage_ms, repair_ms, deadline,
                                                  should_stop=stopped)
    except KeyboardInterrupt:
        log("driver_interrupted", signal=stop["sig"])
    finally:
        omega.stop()
        m, _ = morning_report(state, nw.watch_queue(state) if watching else queue)
        log("driver_finished", results=results, morning_report=str(m), vm_state=_vm_state(),
            cancelled=cancelled["v"])
    return 130 if stop["sig"] is not None else (4 if cancelled["v"] else 0)


def _queue_of(state: Path) -> dict[str, Any]:
    if (state / "watch.json").exists():
        from .night_watch import watch_queue
        return watch_queue(state)
    return json.loads((state / "queue.json").read_text())


def cmd_cancel(a: argparse.Namespace) -> int:
    from .night_watch import request_cancel
    state = Path(a.state_dir).resolve()
    print(json.dumps(request_cancel(state, a.by, a.reason), sort_keys=True))
    return 0


def cmd_status(a: argparse.Namespace) -> int:
    state = Path(a.state_dir).resolve()
    q = _queue_of(state)
    from .stage_cli import summarize
    for e in q["issues"]:
        st = RunStore(state / "issues" / str(e["issue"]))
        s = summarize(st)
        print(json.dumps({"issue": e["issue"], "disposition": issue_disposition(st), "outcome": s["outcome"],
                          "product": s["product_outcome"], "budget": s["budget"], "dispatches": dispatches(state, e["issue"])},
                         sort_keys=True))
    return 0


def cmd_authorize(a: argparse.Namespace) -> int:
    state = Path(a.state_dir).resolve()
    st = RunStore(state / "issues" / str(int(a.issue)))
    rec = st.authorize_replay(int(a.attempt), a.by, a.reason)
    EventLog(state)("replay_authorized", issue=int(a.issue), attempt=int(a.attempt), by=a.by, reason=a.reason)
    print(json.dumps(rec, sort_keys=True))
    return 0


def cmd_report(a: argparse.Namespace) -> int:
    state = Path(a.state_dir).resolve()
    m, j = morning_report(state, _queue_of(state))
    print(m)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="noxx night-shift")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--plan", required=True)
    r.add_argument("--state-dir", required=True)
    r.add_argument("--python", default=str(ROOT / ".venv" / "bin" / "python"))
    for name in ("status", "report"):
        sub.add_parser(name).add_argument("--state-dir", required=True)
    z = sub.add_parser("authorize-replay")
    z.add_argument("--state-dir", required=True)
    z.add_argument("--issue", required=True, type=int)
    z.add_argument("--attempt", required=True, type=int)
    z.add_argument("--by", required=True)
    z.add_argument("--reason", required=True)
    c = sub.add_parser("cancel")
    c.add_argument("--state-dir", required=True)
    c.add_argument("--by", required=True)
    c.add_argument("--reason", required=True)
    a = ap.parse_args(argv)
    try:
        return {"run": cmd_run, "status": cmd_status, "authorize-replay": cmd_authorize, "report": cmd_report,
                "cancel": cmd_cancel}[a.cmd](a)
    except (PlanError, StoreCorrupt) as e:
        print(f"night-shift: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
