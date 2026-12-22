/**
 * Repository onboarding and plan composition, through the module's public exports. GitHub is never contacted:
 * execFile answers the read-only `gh api` GETs from fixtures, and the backend's plan check answers from a stub.
 * The workspace, harness and plans directories are temporary.
 */
import { EventEmitter } from "node:events";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterAll, beforeEach, describe, expect, it, vi } from "vitest";

type Reply = { code: number; out?: string; err?: string };
const h = vi.hoisted(() => ({
  calls: [] as { file: string; args: string[]; opts: { env?: Record<string, string> } }[],
  gh: (_args: string[]): Reply => ({ code: 0, out: "" }),
  python: (_args: string[]): Reply => ({ code: 0, out: "" }),
  ghPath: "",
  noGh: false,
}));

vi.mock("node:child_process", async (orig) => {
  const actual = await orig<typeof import("node:child_process")>();
  return {
    ...actual,
    execFile: vi.fn((file: string, args: string[], opts: { env?: Record<string, string> }, cb: (e: unknown, out: string, err: string) => void) => {
      h.calls.push({ file, args, opts });
      const r = file === h.ghPath ? h.gh(args) : h.python(args);
      setImmediate(() => cb(r.code === 0 ? null : Object.assign(new Error("exit"), { code: r.code }), r.out ?? "", r.err ?? ""));
      return new EventEmitter();
    }),
  };
});
// Lets a test simulate a machine without the GitHub CLI, whatever is installed on this one.
vi.mock("node:fs", async (orig) => {
  const actual = await orig<typeof import("node:fs")>();
  return {
    ...actual,
    accessSync: (p: string, m?: number) => {
      if (h.noGh) throw Object.assign(new Error("ENOENT"), { code: "ENOENT" });
      return actual.accessSync(p, m);
    },
  };
});

import { composePlan, connectedRepos, connectRepo, ghReady, harnessDirs, listIssues, listPlanFiles, plansDirExists, providerKeys, workspaceDir, type ShiftRequest } from "@/lib/server/shift";
import type { ControlConfig } from "@/lib/server/control";

type Cfg = Extract<ControlConfig, { enabled: true }>;
const base = mkdtempSync(join(tmpdir(), "noxx-shift-test-"));
const ws = join(base, "ws");
const home = join(base, "home");
const cfg: Cfg = { enabled: true, home, runsDir: join(base, "runs"), plansDir: join(base, "plans"), operator: "alice", python: join(home, ".venv", "bin", "python") };
const REPO = "acme/widgets";
const HEAD = "c".repeat(40);
const saved = { ...process.env };

const repoMeta = (over: Record<string, unknown> = {}) => JSON.stringify({ full_name: REPO, private: false, has_issues: true, description: "Widgets", default_branch: "main", stargazers_count: 3, open_issues_count: 2, ...over });
/** Answers the two GETs connectRepo makes. */
function githubHas(meta: string | Reply, head: Reply = { code: 0, out: HEAD + "\n" }) {
  h.gh = (args) => (args[3]!.includes("/commits/") ? head : typeof meta === "string" ? { code: 0, out: meta } : meta);
}
function harness(n: number, entry: object | string, dir = join(ws, "harness", "acme__widgets")) {
  mkdirSync(dir, { recursive: true });
  writeFileSync(join(dir, `${n}.json`), typeof entry === "string" ? entry : JSON.stringify(entry));
  return dir;
}
const goodHarness = { reproducer: "tests/test_bug.py::test_it", tests: ["tests/"], expected_failure: "AssertionError", harness_files: { "tests/test_bug.py": "7/test_bug.py" } };
const req = (over: Partial<ShiftRequest> = {}): ShiftRequest => ({ repo: REPO, mode: "issues", issues: [7], hours: 6, provider: "disabled", maxRequests: 5, attempts: 1, repairMinutes: 20, ...over });
const plansWritten = () => (existsSync(cfg.plansDir) ? (statSync(cfg.plansDir), listPlanFiles(cfg)) : Promise.resolve([] as string[]));
const readPlan = async () => {
  const [f] = await listPlanFiles(cfg);
  return JSON.parse(readFileSync(join(cfg.plansDir, f!), "utf8")) as Record<string, unknown>;
};

beforeEach(async () => {
  vi.useRealTimers();
  rmSync(base, { recursive: true, force: true });
  mkdirSync(home, { recursive: true });
  for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
  Object.assign(process.env, saved);
  delete process.env.NOXX_OPENROUTER_MODEL;
  delete process.env.NOXX_GEMINI_MODEL;
  process.env.NOXX_WORKSPACE_DIR = ws;
  process.env.NOXX_OPENROUTER_KEY_FILE = join(base, "keys", "openrouter.key");
  process.env.NOXX_GEMINI_KEY_FILE = join(base, "keys", "gemini.key");
  // a stand-in gh executable that is never actually run (execFile is replaced)
  h.ghPath = join(base, "bin", "gh");
  mkdirSync(join(base, "bin"));
  writeFileSync(h.ghPath, "#!/bin/sh\nexit 99\n", { mode: 0o755 });
  process.env.NOXX_GH = h.ghPath;
  h.noGh = false;
  h.calls.length = 0;
  h.gh = () => ({ code: 1, err: "unexpected gh call" });
  h.python = (args) => ({ code: 0, out: JSON.stringify({ ok: true, queue_id: JSON.parse(readFileSync(args[5]!, "utf8")).queue_id, provider: { mode: "disabled", model: null, key: null } }) });
});
afterAll(() => {
  rmSync(base, { recursive: true, force: true });
  for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
  Object.assign(process.env, saved);
});

async function connect() {
  githubHas(repoMeta());
  const r = await connectRepo(REPO);
  expect(r.ok).toBe(true);
  h.calls.length = 0;
}

describe("GitHub CLI readiness", () => {
  it("gives an actionable message when gh is not installed", async () => {
    h.noGh = true;
    expect(await ghReady()).toEqual({ ok: false, detail: "GitHub CLI not found. Install it (brew install gh) or set NOXX_GH to its absolute path, then run gh auth login." });
    expect(await connectRepo(REPO)).toEqual({ ok: false, status: 404, error: "GitHub could not be reached through gh. Check gh auth status." });
    expect(h.calls).toHaveLength(0);
  });
  it("ignores a relative NOXX_GH", async () => {
    h.noGh = false;
    process.env.NOXX_GH = "gh";
    h.gh = () => ({ code: 0 });
    h.python = () => ({ code: 0 }); // answers a system-installed gh, if this machine has one
    await ghReady();
    expect(h.calls.every((c) => c.file !== "gh" && c.file.startsWith("/"))).toBe(true);
  });
  it("distinguishes authenticated from not logged in, and runs gh with a system-only PATH and no prompts", async () => {
    h.gh = () => ({ code: 0 });
    expect(await ghReady()).toMatchObject({ ok: true });
    expect(h.calls[0]).toMatchObject({ file: h.ghPath, args: ["auth", "status"] });
    expect(h.calls[0]!.opts.env).toMatchObject({ PATH: "/usr/bin:/bin", GH_PROMPT_DISABLED: "1", NO_COLOR: "1" });
    expect(Object.keys(h.calls[0]!.opts.env!).sort()).toEqual(["GH_PROMPT_DISABLED", "HOME", "NO_COLOR", "PATH"]);
    h.gh = () => ({ code: 1, err: "not logged in" });
    expect(await ghReady()).toEqual({ ok: false, detail: "Run gh auth login. Noxx reads repositories and issues through the GitHub CLI." });
  });
});

describe("connectRepo", () => {
  it("rejects input that is not a GitHub repository without calling gh", async () => {
    for (const bad of ["https://gitlab.com/a/b", "a/../b", "not a repo"]) expect(await connectRepo(bad)).toMatchObject({ ok: false, status: 400 });
    expect(h.calls).toHaveLength(0);
  });
  it("maps GitHub's answers to specific refusals", async () => {
    githubHas({ code: 1, err: "gh: Not Found (HTTP 404)" });
    expect(await connectRepo(REPO)).toEqual({ ok: false, status: 404, error: "GitHub has no public repository acme/widgets." });
    githubHas({ code: 1, err: "error connecting to api.github.com" });
    expect(await connectRepo(REPO)).toEqual({ ok: false, status: 404, error: "GitHub could not be reached through gh. Check gh auth status." });
    githubHas("<html>");
    expect(await connectRepo(REPO)).toEqual({ ok: false, status: 502, error: "GitHub returned an unreadable answer." });
    githubHas(repoMeta({ private: true }));
    expect(await connectRepo(REPO)).toEqual({ ok: false, status: 422, error: "Only public repositories are supported for now." });
    githubHas(repoMeta({ has_issues: false }));
    expect(await connectRepo(REPO)).toEqual({ ok: false, status: 422, error: "This repository has GitHub issues turned off." });
    githubHas(repoMeta({ default_branch: "main;rm -rf" }));
    expect(await connectRepo(REPO)).toEqual({ ok: false, status: 502, error: "Unexpected default branch name." });
    githubHas(repoMeta(), { code: 0, out: "not-a-sha" });
    expect(await connectRepo(REPO)).toEqual({ ok: false, status: 502, error: "Could not read the default branch's head commit." });
    githubHas(repoMeta(), { code: 1, out: HEAD });
    expect(await connectRepo(REPO)).toMatchObject({ ok: false, status: 502 });
    expect(await connectedRepos()).toEqual([]);
  });
  it("reads only with GET, pins the head commit and persists the repository owner-only", async () => {
    githubHas(repoMeta({ description: "d".repeat(400), default_branch: "release/2.x" }));
    const r = await connectRepo("https://github.com/acme/widgets.git");
    expect(r).toMatchObject({ ok: true, repo: { repo: REPO, head: HEAD, defaultBranch: "release/2.x", stars: 3, openIssues: 2, url: "https://github.com/acme/widgets" } });
    expect((r as { repo: { description: string } }).repo.description).toHaveLength(300);
    expect(h.calls.map((c) => c.args.slice(0, 4))).toEqual([["api", "-X", "GET", "repos/acme/widgets"], ["api", "-X", "GET", "repos/acme/widgets/commits/release%2F2.x"]]);
    expect(statSync(join(ws, "workspace.json")).mode & 0o777).toBe(0o600);
    expect((await connectedRepos()).map((x) => x.repo)).toEqual([REPO]);
  });
  it("uses GitHub's canonical name and replaces an earlier connection case-insensitively", async () => {
    githubHas(repoMeta({ full_name: "Acme/Widgets" }));
    await connectRepo("acme/widgets");
    githubHas(repoMeta({ full_name: "acme/widgets", stargazers_count: 9 }));
    await connectRepo("ACME/WIDGETS");
    expect((await connectedRepos()).map((x) => [x.repo, x.stars])).toEqual([["acme/widgets", 9]]);
  });
  it("ignores a corrupt workspace file and entries that fail validation", async () => {
    mkdirSync(ws, { recursive: true });
    writeFileSync(join(ws, "workspace.json"), "{oops");
    expect(await connectedRepos()).toEqual([]);
    writeFileSync(join(ws, "workspace.json"), JSON.stringify({ repos: [{ repo: "ok/repo", head: HEAD }, { repo: "bad;repo/x", head: HEAD }, { repo: "ok/nohead", head: "123" }] }));
    expect((await connectedRepos()).map((r) => r.repo)).toEqual(["ok/repo"]);
  });
});

describe("listIssues and eligibility", () => {
  const issues = (items: unknown) => (h.gh = () => ({ code: 0, out: JSON.stringify(items) }));
  it("refuses an invalid repository and reports gh failures", async () => {
    expect(await listIssues(cfg, "a/b;c")).toEqual({ ok: false, error: "invalid repository" });
    h.gh = () => ({ code: 1, err: "boom" });
    expect(await listIssues(cfg, REPO)).toMatchObject({ ok: false, error: expect.stringMatching(/Could not read issues/) });
    h.gh = () => ({ code: 0, out: "nope" });
    expect(await listIssues(cfg, REPO)).toEqual({ ok: false, error: "GitHub returned an unreadable issue list." });
  });
  it("skips pull requests, marks issues eligible only with a valid operator harness, and says why", async () => {
    harness(7, goodHarness);
    harness(8, { reproducer: "x", tests: "not-a-list", harness_files: {} });
    harness(9, "{broken");
    mkdirSync(join(base, "elsewhere"));
    writeFileSync(join(base, "elsewhere", "10.json"), JSON.stringify(goodHarness));
    symlinkSync(join(base, "elsewhere", "10.json"), join(ws, "harness", "acme__widgets", "10.json"));
    issues([
      { number: 7, title: "Bug", labels: [{ name: "noxx" }, { name: "" }, {}], updated_at: "2026-12-01T00:00:00Z" },
      { number: 8, title: "Bad shape" },
      { number: 9, title: "Broken json" },
      { number: 10, title: "Symlinked harness" },
      { number: 11, title: "A pull request", pull_request: {} },
      { number: 0, title: "zero" },
      { title: "no number" },
      { number: 12, title: "t".repeat(400), labels: Array.from({ length: 12 }, (_, i) => ({ name: `l${i}` })) },
    ]);
    const r = await listIssues(cfg, REPO);
    expect(r.ok).toBe(true);
    if (!r.ok) return;
    expect(r.harnessDir).toBe(join(ws, "harness", "acme__widgets"));
    expect(r.issues.map((i) => [i.number, i.eligible])).toEqual([[7, true], [8, false], [9, false], [10, false], [12, false]]);
    expect(r.issues[0]).toEqual({ number: 7, title: "Bug", labels: ["noxx"], url: "https://github.com/acme/widgets/issues/7", updatedAt: "2026-12-01T00:00:00Z", eligible: true, harness: "tests/test_bug.py::test_it", reason: expect.stringMatching(/must fail on the current code/) });
    expect(r.issues[1]).toMatchObject({ harness: null, reason: expect.stringMatching(/Noxx never writes its own/) });
    expect(r.issues[4]!.title).toHaveLength(300);
    expect(r.issues[4]!.labels).toHaveLength(10);
    expect(h.calls[0]!.args).toEqual(["api", "-X", "GET", "repos/acme/widgets/issues", "-f", "state=open", "-f", "per_page=50", "-f", "sort=updated"]);
  });
  it("finds a harness bundled with the Noxx checkout when the workspace has none", async () => {
    harness(7, goodHarness, join(home, "examples", "harness", "acme__widgets"));
    issues([{ number: 7, title: "Bug" }]);
    const r = await listIssues(cfg, REPO);
    expect(r.ok && r.issues[0]!.eligible).toBe(true);
  });
  it("treats a non-array answer as no issues", async () => {
    issues({ message: "rate limited" });
    expect(await listIssues(cfg, REPO)).toMatchObject({ ok: true, issues: [] });
  });
});

describe("composePlan", () => {
  it("requires a connected repository and limits inside the allowed envelope", async () => {
    expect(await composePlan(cfg, req())).toEqual({ ok: false, status: 404, error: "Connect the repository first." });
    await connect();
    for (const over of [{ hours: 0 }, { hours: 13 }, { maxRequests: 21 }, { attempts: 4 }, { repairMinutes: 4 }, { repairMinutes: 61 }, { hours: 1.5 }]) {
      expect(await composePlan(cfg, req(over)), JSON.stringify(over)).toEqual({ ok: false, status: 400, error: "A limit is outside the allowed range." });
    }
    expect(await plansWritten()).toEqual([]);
  });
  it("issues mode: needs 1-10 positive issues, each with a harness that stays inside its directory", async () => {
    await connect();
    for (const issues of [[], [0], [-1], [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]]) expect(await composePlan(cfg, req({ issues }))).toEqual({ ok: false, status: 400, error: "Select between 1 and 10 issues." });
    expect(await composePlan(cfg, req({ issues: [7] }))).toEqual({ ok: false, status: 422, error: "Issue #7 has no reproducer harness, so it is not eligible." });
    harness(7, { ...goodHarness, harness_files: { "tests/x.py": "../../../etc/passwd" } });
    expect(await composePlan(cfg, req())).toEqual({ ok: false, status: 422, error: "Harness for #7 points outside its directory." });
    expect(await plansWritten()).toEqual([]);
  });
  it("issues mode: writes a plan pinned to the connected head, with absolute harness paths, and checks it with the backend", async () => {
    await connect();
    const dir = harness(7, goodHarness);
    const r = await composePlan(cfg, req({ issues: [7, 7], maxRequests: 4, attempts: 2, repairMinutes: 15, hours: 3 }));
    expect(r).toMatchObject({ ok: true, plan: { ok: true } });
    const [file] = await listPlanFiles(cfg);
    expect(file).toMatch(/^shift-widgets-\d{12}\.json$/);
    expect(r.ok && r.plan.file).toBe(file);
    expect(statSync(join(cfg.plansDir, file!)).mode & 0o777).toBe(0o600);
    const plan = await readPlan();
    expect(plan).toEqual({
      v: 1,
      queue_id: file!.slice(0, -5),
      repo: { github: REPO, commit: HEAD },
      provider: { mode: "disabled" },
      budget: { max_requests: 4, queue_max_requests: 8 }, // issues are deduplicated only after the queue budget is computed
      repair_seconds: 900,
      max_repair_attempts: 2,
      max_queue_seconds: 3 * 3600,
      issues: [{ number: 7, reproducer: goodHarness.reproducer, expected_failure: "AssertionError", tests: ["tests/"], protected: [], harness_files: { "tests/test_bug.py": join(dir, "7/test_bug.py") } }],
    });
    expect(h.calls.at(-1)!.file).toBe(cfg.python);
  });
  it("watch mode: needs a safe label and records the harness directory it will read", async () => {
    await connect();
    expect(await composePlan(cfg, req({ mode: "watch", issues: [] }))).toMatchObject({ ok: false, status: 400, error: expect.stringMatching(/label to watch/) });
    expect(await composePlan(cfg, req({ mode: "watch", label: "x;$(id)" }))).toMatchObject({ ok: false, status: 400 });
    const r = await composePlan(cfg, req({ mode: "watch", issues: [], label: "noxx", hours: 6 }));
    expect(r.ok).toBe(true);
    const plan = await readPlan();
    const hd = join(ws, "harness", "acme__widgets");
    expect(plan["watch"]).toEqual({ label: "noxx", duration_seconds: 21600, poll_seconds: 300, max_issues: 5, rate_limit_reserve: 200, harness_dir: hd });
    expect(plan["issues"]).toEqual([]);
    expect(plan["budget"]).toEqual({ max_requests: 5, queue_max_requests: 5 });
    expect(statSync(hd).isDirectory()).toBe(true);
  });
  it("gemini: free-tier no-billing is recorded as confirmed only when the operator confirmed it", async () => {
    await connect();
    process.env.NOXX_GEMINI_MODEL = "gemini-test-model";
    await composePlan(cfg, req({ mode: "watch", label: "noxx", provider: "gemini" }));
    expect((await readPlan())["provider"]).toEqual({ mode: "gemini", model: "gemini-test-model", key_file: join(base, "keys", "gemini.key"), quota_file: "~/.noxx-dev/provider-quota/gemini.json", free_tier_no_billing_confirmed: false });
    rmSync(cfg.plansDir, { recursive: true });
    await composePlan(cfg, req({ mode: "watch", label: "noxx", provider: "gemini", geminiNoBilling: true }));
    expect((await readPlan())["provider"]).toMatchObject({ mode: "gemini", free_tier_no_billing_confirmed: true });
  });
  it("openrouter: settings come from server configuration, with the free model and a daily cap by default", async () => {
    await connect();
    await composePlan(cfg, req({ mode: "watch", label: "noxx", provider: "openrouter" }));
    expect((await readPlan())["provider"]).toEqual({ mode: "openrouter", model: "prime-intellect/intellect-4:free", key_file: join(base, "keys", "openrouter.key"), quota_file: "~/.noxx-dev/provider-quota/openrouter.json", daily_limit: 45 });
  });
  it("relays the backend's verdict on the composed plan", async () => {
    await connect();
    h.python = () => ({ code: 0, out: JSON.stringify({ ok: false, error: `PlanError: bad harness under ${cfg.plansDir}` }) });
    const r = await composePlan(cfg, req({ mode: "watch", label: "noxx" }));
    expect(r).toMatchObject({ ok: true, plan: { ok: false, error: "PlanError: bad harness under $PLANS" } });
  });
  it("refuses a second plan for the same repository within the same minute with a clear 409, keeping the first", async () => {
    await connect();
    // Pin only Date (timers stay real) so both composes fall in the same minute.
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-22T08:00:10Z") });
    const first = await composePlan(cfg, req({ mode: "watch", label: "noxx" }));
    expect(first.ok).toBe(true);
    const saved = readdirSync(cfg.plansDir);
    const firstFile = join(cfg.plansDir, saved[0] ?? "missing");
    const before = readFileSync(firstFile, "utf8");
    const second = await composePlan(cfg, req({ mode: "watch", label: "other" }));
    expect(second).toMatchObject({ ok: false, status: 409 });
    expect((second as { error: string }).error).toContain("already composed this minute");
    expect(readdirSync(cfg.plansDir)).toEqual(saved);
    expect(readFileSync(firstFile, "utf8")).toBe(before);
    vi.useRealTimers();
  });
});

describe("workspace paths, saved plans and provider keys", () => {
  it("looks for harnesses in the workspace first, then the bundled examples, without duplicates", () => {
    expect(workspaceDir()).toBe(ws);
    const dirs = harnessDirs(cfg, REPO);
    expect(dirs[0]).toBe(join(ws, "harness", "acme__widgets"));
    expect(dirs[1]).toBe(join(home, "examples", "harness", "acme__widgets"));
    expect(new Set(dirs).size).toBe(dirs.length);
    expect(harnessDirs({ ...cfg, home: join(process.cwd(), "..") }, REPO)).toHaveLength(2);
  });
  it("lists saved plans newest first and reports whether the plans directory exists", async () => {
    expect(await plansDirExists(cfg)).toBe(false);
    expect(await listPlanFiles(cfg)).toEqual([]);
    mkdirSync(cfg.plansDir);
    for (const f of ["shift-a-202612220800.json", "shift-a-202612220900.json", "notes.txt"]) writeFileSync(join(cfg.plansDir, f), "{}");
    expect(await plansDirExists(cfg)).toBe(true);
    expect(await listPlanFiles(cfg)).toEqual(["shift-a-202612220900.json", "shift-a-202612220800.json"]);
  });
  it("reports key files as present and owner-only without reading them", async () => {
    mkdirSync(join(base, "keys"));
    writeFileSync(join(base, "keys", "gemini.key"), "k", { mode: 0o600 });
    writeFileSync(join(base, "keys", "openrouter.key"), "k");
    chmodSync(join(base, "keys", "openrouter.key"), 0o644);
    expect(await providerKeys()).toEqual({
      openrouter: { present: true, ownerOnly: false, path: join(base, "keys", "openrouter.key") },
      gemini: { present: true, ownerOnly: true, path: join(base, "keys", "gemini.key") },
    });
    rmSync(join(base, "keys", "gemini.key"));
    expect((await providerKeys()).gemini).toEqual({ present: false, ownerOnly: false, path: join(base, "keys", "gemini.key") });
  });
});
