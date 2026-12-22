import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { cpSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { listRuns, loadCandidateFiles, loadRun, readReportArtifact, sourceState } from "@/lib/server/runs";
import { checkSeal } from "@/lib/evidence/canonical";

const root = mkdtempSync(join(tmpdir(), "noxx-web-test-"));
const outside = mkdtempSync(join(tmpdir(), "noxx-web-outside-"));
const DEMO = join(process.cwd(), "evidence");

function liveCopy(name: string, from: string) {
  const dst = join(root, name, "state");
  cpSync(join(DEMO, from), dst, { recursive: true });
  // live state dirs carry spec.json, not the exported projection
  const issues = join(dst, "issues");
  for (const n of ["7", "161"]) {
    try {
      renameSync(join(issues, n, "spec.public.json"), join(issues, n, "spec.json"));
    } catch {
      /* not present */
    }
  }
  rmSync(join(dst, "EVIDENCE.json"));
  return dst;
}

beforeAll(() => {
  process.env.NOXX_RUNS_DIR = root;
  liveCopy("good", "inventory-fixed-gate-ok");
  const tampered = liveCopy("tampered", "inventory-fixed-gate-ok");
  const v = join(tampered, "issues/7/stages/verify.json");
  writeFileSync(v, readFileSync(v, "utf8").replace('"existing_tests_pass": true', '"existing_tests_pass": false').replace('"existing_tests_pass":true', '"existing_tests_pass":false'));
  const corrupt = liveCopy("corrupt", "semver-161-real-issue");
  writeFileSync(join(corrupt, "issues/161/report.json"), "{not json");
  writeFileSync(join(corrupt, "events.jsonl"), readFileSync(join(corrupt, "events.jsonl"), "utf8") + "garbage line\n{\"event\": 3}\n");
  // a run whose events.jsonl is a symlink to a file outside the root
  mkdirSync(join(root, "linked"));
  writeFileSync(join(outside, "events.jsonl"), '{"t":1,"ts":"x","event":"driver_started"}\n');
  symlinkSync(join(outside, "events.jsonl"), join(root, "linked", "events.jsonl"));
  // a directory symlink and a hostile name
  symlinkSync(outside, join(root, "escape"));
  mkdirSync(join(root, ".hidden"));
  writeFileSync(join(root, ".hidden", "events.jsonl"), "");
  // a local path in the events
  writeFileSync(join(root, "good", "state", "events.jsonl"), readFileSync(join(root, "good", "state", "events.jsonl"), "utf8") + JSON.stringify({ t: 1797859708, ts: "2026-12-21T13:28:28Z", event: "issue_not_eligible", issue: 99, reason: "no harness at /Users/someone/secret/path/harness" }) + "\n");
});
afterAll(() => {
  rmSync(root, { recursive: true, force: true });
  rmSync(outside, { recursive: true, force: true });
  delete process.env.NOXX_RUNS_DIR;
});

describe("live adapter boundaries", () => {
  it("lists only real state directories; symlinks and dot-names are ignored", async () => {
    const ids = (await listRuns("live")).map((r) => r.id).sort();
    expect(ids).toEqual(["corrupt", "good", "tampered"]);
  });

  it("never resolves traversal or unknown ids", async () => {
    for (const id of ["../evidence", "..", "good/../tampered", "%2e%2e", "escape", "linked", "/etc", "good\u0000"]) expect(await loadRun("live", id)).toBeNull();
    expect(await readReportArtifact("live", "../good", "md")).toBeNull();
  });

  it("detects a tampered sealed record and excludes nothing silently", async () => {
    const run = (await loadRun("live", "tampered"))!;
    expect(run.integrity.problems.some((p) => p.path === "issues/7/stages/verify.json" && p.problem.includes("seal mismatch"))).toBe(true);
    const good = (await loadRun("live", "good"))!;
    expect(good.integrity.problems).toEqual([]);
  });

  it("reports corrupt files and bad event lines instead of crashing", async () => {
    const run = (await loadRun("live", "corrupt"))!;
    expect(run.integrity.problems.map((p) => p.path)).toEqual(expect.arrayContaining(["issues/161/report.json", "events.jsonl"]));
    expect(run.issues[0]!.id).toBe(161);
  });

  it("scrubs local paths from every served value", async () => {
    const text = JSON.stringify(await loadRun("live", "good"));
    expect(text).not.toContain("/Users/someone");
    expect(text).toContain("‹local path›");
  });

  it("reports an unavailable runtime directory accurately", async () => {
    process.env.NOXX_RUNS_DIR = join(root, "does-not-exist");
    const s = await sourceState("live");
    expect(s).toMatchObject({ configured: true, available: false });
    process.env.NOXX_RUNS_DIR = root;
  });
});

describe("seal recomputation", () => {
  it("keeps Python number lexemes (0.0 is not 0)", () => {
    const body = '{"a":0.0,"b":"\\u00e9","c":[1,2.50]}';
    const sha = createHash("sha256").update(body).digest("hex");
    expect(checkSeal(`{"c": [1, 2.50], "b": "\\u00e9", "a": 0.0, "record_sha256": "${sha}"}`)).toEqual({ state: "verified", sha256: sha });
    expect(checkSeal(`{"a": 0, "b": "\\u00e9", "c": [1, 2.50], "record_sha256": "${sha}"}`).state).toBe("mismatch");
  });
});

describe("live candidate diff via git", () => {
  it("verifies blob hashes against the repair record, and flags a mismatch", async () => {
    const repo = join(root, "repo");
    mkdirSync(repo);
    const git = (...a: string[]) => execFileSync("git", ["-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", ...a]).toString().trim();
    git("init", "-q");
    writeFileSync(join(repo, "m.py"), "def f(x):\n    return x < 5\n");
    git("add", "m.py");
    git("commit", "-qm", "base");
    const base = git("rev-parse", "HEAD");
    writeFileSync(join(repo, "m.py"), "def f(x):\n    return x <= 5\n");
    git("commit", "-qam", "cand");
    const cand = git("rev-parse", "HEAD");
    const h = (s: string) => createHash("sha256").update(s).digest("hex");
    const st = join(root, "gitrun", "state");
    mkdirSync(join(st, "issues", "1", "stages"), { recursive: true });
    writeFileSync(join(st, "events.jsonl"), '{"t":1,"ts":"2026-01-01T00:00:00Z","event":"driver_started","resumed":false}\n');
    writeFileSync(join(st, "issues/1/spec.json"), JSON.stringify({ repo, baseline: base, issue: { id: 1, title: "t" } }));
    const rec = (after: string) => JSON.stringify({ stage: "repair", completed_at: 2, baseline: base, outputs: { candidate: cand, files: { "m.py": { before_sha256: h("def f(x):\n    return x < 5\n"), after_sha256: after } } } });
    writeFileSync(join(st, "issues/1/stages/repair.json"), rec(h("def f(x):\n    return x <= 5\n")));
    let files = (await loadCandidateFiles("live", "gitrun", 1))!;
    expect(files.files[0]!.before.verified && files.files[0]!.after.verified).toBe(true);
    writeFileSync(join(st, "issues/1/stages/repair.json"), rec("0".repeat(64)));
    files = (await loadCandidateFiles("live", "gitrun", 1))!;
    expect(files.files[0]!.after.verified).toBe(false);
  });
});

describe("tampered evidence never feeds a claim", () => {
  it("withdraws the outcome, fails the stage and proof items, and raises attention", async () => {
    const run = (await loadRun("live", "tampered"))!;
    const i = run.issues[0]!;
    expect(i.productOutcome).toBeNull();
    expect(i.outcome).toBeNull();
    expect(i.excludedRecords).toEqual(["issues/7/stages/verify.json"]);
    expect(i.stages.find((s) => s.name === "verify")!.status).toBe("failed");
    for (const k of ["integrity", "rerun", "regression", "revision", "sonar"]) expect(i.proof.find((p) => p.key === k)!.state).toBe("failed");
    expect(run.attention.some((a) => a.id === "integrity-7" && a.actionable)).toBe(true);
    const good = (await loadRun("live", "good"))!;
    expect(good.issues[0]!.productOutcome).toBe("reproduced and fixed");
  });
});

describe("a repair attempt the driver is still running", () => {
  const mk = (name: string, interrupted: boolean) => {
    const st = join(root, name);
    mkdirSync(join(st, "issues", "7", "attempts"), { recursive: true });
    const now = Date.now() / 1000;
    const ev = [
      { t: now - 30, ts: "x", event: "driver_started", resumed: false },
      { t: now - 20, ts: "x", event: "omega_run_started", issue: 7 },
      ...(interrupted ? [{ t: now - 5, ts: "x", event: "driver_interrupted", signal: "SIGTERM" }] : []),
    ];
    writeFileSync(join(st, "events.jsonl"), ev.map((e) => JSON.stringify(e)).join("\n") + "\n");
    writeFileSync(join(st, "issues/7/spec.json"), JSON.stringify({ issue: { id: 7, title: "t" } }));
    writeFileSync(join(st, "issues/7/attempts/1.started.json"), JSON.stringify({ attempt: 1, started_at: now - 10, pid: 1 }));
  };
  it("is in progress while the driver runs, and uncertain only once it is gone", async () => {
    mk("attempt-running", false);
    mk("attempt-interrupted", true);
    const running = (await loadRun("live", "attempt-running"))!;
    expect(running.issues[0]!.attempts[0]!.uncertain).toBe(false);
    expect(running.issues[0]!.disposition).not.toBe("blocked");
    expect(running.attention.some((a) => a.action?.kind === "authorize-replay")).toBe(false);
    const gone = (await loadRun("live", "attempt-interrupted"))!;
    expect(gone.issues[0]!.attempts[0]!.uncertain).toBe(true);
    expect(gone.attention.find((a) => a.action?.kind === "authorize-replay")?.action).toEqual({ kind: "authorize-replay", issue: 7, attempt: 1 });
  });
});

describe("the run API routes exist and answer", () => {
  // These files once sat under a directory the root .gitignore excluded, so a clean checkout had no live
  // updates and no report downloads. Importing them here makes CI's clean checkout fail if they go missing.
  it("head returns the run's head as JSON; artifact serves the backend's morning report", async () => {
    const head = await import("@/app/api/[source]/runs/[run]/head/route");
    const art = await import("@/app/api/[source]/runs/[run]/artifact/[name]/route");
    const h = await head.GET(new Request("http://127.0.0.1/x"), { params: Promise.resolve({ source: "demo", run: "inventory-fixed-gate-ok" }) });
    expect(h.status).toBe(200);
    expect(typeof (await h.json())).toBe("object");
    const md = await art.GET(new Request("http://127.0.0.1/x"), { params: Promise.resolve({ source: "demo", run: "inventory-fixed-gate-ok", name: "morning-report.md" }) });
    expect(md.status).toBe(200);
    expect(md.headers.get("content-type")).toContain("text/markdown");
    const bad = await art.GET(new Request("http://127.0.0.1/x"), { params: Promise.resolve({ source: "demo", run: "inventory-fixed-gate-ok", name: "../../etc/passwd" }) });
    expect(bad.status).toBe(404);
    const missing = await head.GET(new Request("http://127.0.0.1/x"), { params: Promise.resolve({ source: "demo", run: "no-such-run" }) });
    expect(missing.status).toBe(404);
  });
});
