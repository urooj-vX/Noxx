/**
 * The "New shift" journey: connect a public GitHub repository, read its open issues, decide eligibility the way
 * the backend does, and compose a plan from the operator's choices.
 *
 * Nothing here orchestrates. GitHub is read with the same read-only `gh api` GETs the backend uses (fixed argv,
 * no shell). Eligibility follows night_watch.eligibility plus the harness convention (<harness_dir>/<n>.json):
 * Noxx never writes a reproducer, so an issue without an operator-supplied harness is shown as not eligible and
 * why. The composed plan is written to the plans directory and validated by the backend's own load_plan before
 * it can be started.
 */
import { execFile } from "node:child_process";
import { accessSync, constants } from "node:fs";
import { lstat, mkdir, readdir, readFile, rename, stat, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import { isAbsolute, join, resolve, sep } from "node:path";
import { checkPlan, type ControlConfig, type PlanResult } from "@/lib/server/control";
import { byCodeUnit } from "@/lib/sort";

type Cfg = Extract<ControlConfig, { enabled: true }>;

export const GH_REPO = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})\/[A-Za-z0-9._-]{1,100}$/;
export const LABEL = /^[A-Za-z0-9 ._:/-]{1,50}$/;
const MAX_HARNESS = 64 * 1024;

export function parseRepo(input: string): string | null {
  const t = input.trim().replace(/\.git$/, "").replace(/\/+$/, "");
  const m = /^(?:(?:https?:\/\/)?(?:www\.)?github\.com\/)?([^/\s]+\/[^/\s]+)$/.exec(t);
  return m && GH_REPO.test(m[1]!) && !m[1]!.split("/")[1]!.startsWith(".") ? m[1]! : null;
}

const dirOf = (repo: string) => repo.replace("/", "__");
export function workspaceDir(): string {
  return process.env.NOXX_WORKSPACE_DIR ? resolve(process.env.NOXX_WORKSPACE_DIR.replace(/^~(?=\/)/, homedir())) : join(homedir(), ".noxx-dev", "workspace");
}
/** Where operator-supplied reproducer harnesses for a repository live: the workspace first, then the bundled examples. */
export function harnessDirs(cfg: Cfg, repo: string): string[] {
  const bundled = [join(cfg.home, "examples", "harness", dirOf(repo)), resolve(process.cwd(), "..", "examples", "harness", dirOf(repo))];
  return [join(workspaceDir(), "harness", dirOf(repo)), ...bundled.filter((d, i) => bundled.indexOf(d) === i)];
}

/** The GitHub CLI, by absolute path: NOXX_GH if set, else the usual install locations. Its PATH stays system-only. */
function ghBin(): string | null {
  const candidates = [process.env.NOXX_GH, "/opt/homebrew/bin/gh", "/usr/local/bin/gh", "/usr/bin/gh"].filter((c): c is string => !!c && isAbsolute(c));
  for (const c of candidates) {
    try {
      accessSync(c, constants.X_OK);
      return c;
    } catch {
      /* next */
    }
  }
  return null;
}

function gh(args: string[], timeoutMs = 30_000): Promise<{ code: number; out: string; err: string }> {
  const bin = ghBin();
  if (!bin) return Promise.resolve({ code: 127, out: "", err: "gh not found" });
  return new Promise((done) => {
    execFile(/*turbopackIgnore: true*/ bin, args, { env: { PATH: "/usr/bin:/bin", HOME: homedir(), GH_PROMPT_DISABLED: "1", NO_COLOR: "1" } as unknown as NodeJS.ProcessEnv, timeout: timeoutMs, maxBuffer: 8 * 1024 * 1024 }, (e, out, err) => {
      done({ code: e ? (typeof (e as { code?: unknown }).code === "number" ? (e as { code: number }).code : 1) : 0, out: String(out), err: String(err) });
    });
  });
}

export async function ghReady(): Promise<{ ok: boolean; detail: string }> {
  const r = await gh(["auth", "status"], 15_000);
  if (r.code === 127) return { ok: false, detail: "GitHub CLI not found. Install it (brew install gh) or set NOXX_GH to its absolute path, then run gh auth login." };
  return r.code === 0 ? { ok: true, detail: "Authenticated. Noxx reads GitHub with read-only gh api GETs." } : { ok: false, detail: "Run gh auth login. Noxx reads repositories and issues through the GitHub CLI." };
}

// ───────────────────────── connected repositories (persisted) ─────────────────────────

export type RepoMeta = { repo: string; description: string | null; defaultBranch: string; head: string; stars: number; openIssues: number; connectedAt: string; url: string };

async function readWorkspace(): Promise<{ repos: RepoMeta[] }> {
  try {
    const j = JSON.parse(await readFile(join(workspaceDir(), "workspace.json"), "utf8")) as { repos?: RepoMeta[] };
    return { repos: (j.repos ?? []).filter((r) => GH_REPO.test(r.repo) && /^[0-9a-f]{40}$/.test(r.head)) };
  } catch {
    return { repos: [] };
  }
}
async function writeWorkspace(w: { repos: RepoMeta[] }) {
  await mkdir(workspaceDir(), { recursive: true, mode: 0o700 });
  const p = join(workspaceDir(), "workspace.json");
  await writeFile(p + ".tmp", JSON.stringify(w, null, 2), { mode: 0o600 });
  await rename(p + ".tmp", p);
}
export const connectedRepos = async () => (await readWorkspace()).repos;

export async function connectRepo(input: string): Promise<{ ok: true; repo: RepoMeta } | { ok: false; error: string; status: number }> {
  const repo = parseRepo(input);
  if (!repo) return { ok: false, status: 400, error: "Enter a GitHub repository as owner/name or https://github.com/owner/name." };
  const m = await gh(["api", "-X", "GET", `repos/${repo}`]);
  if (m.code !== 0) return { ok: false, status: 404, error: /Not Found|404/.test(m.err) ? `GitHub has no public repository ${repo}.` : "GitHub could not be reached through gh. Check gh auth status." };
  let meta: { full_name?: string; private?: boolean; archived?: boolean; description?: string | null; default_branch?: string; stargazers_count?: number; open_issues_count?: number; has_issues?: boolean };
  try {
    meta = JSON.parse(m.out);
  } catch {
    return { ok: false, status: 502, error: "GitHub returned an unreadable answer." };
  }
  if (meta.private) return { ok: false, status: 422, error: "Only public repositories are supported for now." };
  if (meta.has_issues === false) return { ok: false, status: 422, error: "This repository has GitHub issues turned off." };
  const branch = meta.default_branch ?? "";
  if (!/^[A-Za-z0-9._/-]{1,100}$/.test(branch)) return { ok: false, status: 502, error: "Unexpected default branch name." };
  const c = await gh(["api", "-X", "GET", `repos/${repo}/commits/${encodeURIComponent(branch)}`, "--jq", ".sha"]);
  const head = c.out.trim();
  if (c.code !== 0 || !/^[0-9a-f]{40}$/.test(head)) return { ok: false, status: 502, error: "Could not read the default branch's head commit." };
  const full = meta.full_name && GH_REPO.test(meta.full_name) ? meta.full_name : repo;
  const rec: RepoMeta = { repo: full, description: meta.description?.slice(0, 300) ?? null, defaultBranch: branch, head, stars: meta.stargazers_count ?? 0, openIssues: meta.open_issues_count ?? 0, connectedAt: new Date().toISOString(), url: `https://github.com/${full}` };
  const w = await readWorkspace();
  await writeWorkspace({ repos: [rec, ...w.repos.filter((r) => r.repo.toLowerCase() !== full.toLowerCase())].slice(0, 20) });
  return { ok: true, repo: rec };
}

// ───────────────────────── issues and eligibility ─────────────────────────

export type IssueRow = { number: number; title: string; labels: string[]; url: string; updatedAt: string; eligible: boolean; reason: string; harness: string | null };

type HarnessEntry = { reproducer: string; tests: string[]; expected_failure?: string; protected?: string[]; harness_files: Record<string, string> };

async function findHarness(cfg: Cfg, repo: string, n: number): Promise<{ dir: string; entry: HarnessEntry } | null> {
  for (const dir of harnessDirs(cfg, repo)) {
    const f = join(dir, `${n}.json`);
    try {
      const st = await lstat(f);
      if (!st.isFile() || st.isSymbolicLink() || st.size > MAX_HARNESS) continue;
      const j = JSON.parse(await readFile(/*turbopackIgnore: true*/ f, "utf8")) as HarnessEntry;
      if (typeof j.reproducer === "string" && Array.isArray(j.tests) && j.harness_files && typeof j.harness_files === "object") return { dir, entry: j };
    } catch {
      /* not present */
    }
  }
  return null;
}

export async function listIssues(cfg: Cfg, repo: string): Promise<{ ok: true; issues: IssueRow[]; harnessDir: string } | { ok: false; error: string }> {
  if (!GH_REPO.test(repo)) return { ok: false, error: "invalid repository" };
  const r = await gh(["api", "-X", "GET", `repos/${repo}/issues`, "-f", "state=open", "-f", "per_page=50", "-f", "sort=updated"]);
  if (r.code !== 0) return { ok: false, error: "Could not read issues through gh. Check gh auth status and the repository name." };
  let items: { number?: number; title?: string; labels?: { name?: string }[]; html_url?: string; updated_at?: string; pull_request?: unknown; state?: string }[];
  try {
    items = JSON.parse(r.out);
  } catch {
    return { ok: false, error: "GitHub returned an unreadable issue list." };
  }
  const rows: IssueRow[] = [];
  for (const it of Array.isArray(items) ? items : []) {
    if (typeof it.number !== "number" || it.number <= 0 || "pull_request" in it) continue; // pull requests are not issues
    const h = await findHarness(cfg, repo, it.number);
    rows.push({
      number: it.number,
      title: (it.title ?? "").slice(0, 300),
      labels: (it.labels ?? []).map((l) => String(l.name ?? "")).filter(Boolean).slice(0, 10),
      url: `https://github.com/${repo}/issues/${it.number}`,
      updatedAt: it.updated_at ?? "",
      eligible: !!h,
      reason: h ? `Reproducer ${h.entry.reproducer} is pinned; it must fail on the current code before any repair.` : "Needs a reproducer harness: a failing test that demonstrates the bug. Noxx never writes its own.",
      harness: h ? h.entry.reproducer : null,
    });
  }
  return { ok: true, issues: rows, harnessDir: harnessDirs(cfg, repo)[0]! };
}

// ───────────────────────── composing a plan ─────────────────────────

export type ShiftRequest = {
  repo: string;
  mode: "issues" | "watch";
  issues: number[];
  label?: string;
  hours: number;
  provider: "disabled" | "openrouter" | "gemini";
  geminiNoBilling?: boolean;
  maxRequests: number;
  attempts: number;
  repairMinutes: number;
};

export const LIMITS = { hours: [1, 12], maxRequests: [1, 20], attempts: [1, 3], repairMinutes: [5, 60] } as const;
/** Provider settings come from the server's configuration, never from the browser. */
function providerBlock(p: ShiftRequest["provider"], geminiNoBilling: boolean): Record<string, unknown> {
  if (p === "openrouter")
    return { mode: "openrouter", model: process.env.NOXX_OPENROUTER_MODEL ?? "prime-intellect/intellect-4:free", key_file: process.env.NOXX_OPENROUTER_KEY_FILE ?? "~/.noxx-secrets/openrouter.key", quota_file: "~/.noxx-dev/provider-quota/openrouter.json", daily_limit: 45 };
  if (p === "gemini") return { mode: "gemini", model: process.env.NOXX_GEMINI_MODEL ?? "gemini-3.8-flash", key_file: process.env.NOXX_GEMINI_KEY_FILE ?? "~/.noxx-secrets/gemini.key", quota_file: "~/.noxx-dev/provider-quota/gemini.json", free_tier_no_billing_confirmed: geminiNoBilling === true };
  return { mode: "disabled" };
}

const stampShort = () => new Date().toISOString().slice(0, 16).replace(/[-:T]/g, "");

export async function composePlan(cfg: Cfg, req: ShiftRequest): Promise<{ ok: true; plan: PlanResult } | { ok: false; error: string; status: number }> {
  const repo = (await connectedRepos()).find((r) => r.repo === req.repo);
  if (!repo) return { ok: false, status: 404, error: "Connect the repository first." };
  const inRange = (v: number, [lo, hi]: readonly [number, number]) => Number.isInteger(v) && v >= lo && v <= hi;
  if (!inRange(req.hours, LIMITS.hours) || !inRange(req.maxRequests, LIMITS.maxRequests) || !inRange(req.attempts, LIMITS.attempts) || !inRange(req.repairMinutes, LIMITS.repairMinutes)) return { ok: false, status: 400, error: "A limit is outside the allowed range." };
  const name = repo.repo.split("/")[1]!.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 24) || "repo";
  const queueId = `shift-${name}-${stampShort()}`;
  const plan: Record<string, unknown> = {
    v: 1,
    queue_id: queueId,
    repo: { github: repo.repo, commit: repo.head },
    provider: providerBlock(req.provider, !!req.geminiNoBilling),
    budget: { max_requests: req.maxRequests, queue_max_requests: req.maxRequests * Math.max(1, req.issues.length || 1) },
    repair_seconds: req.repairMinutes * 60,
    max_repair_attempts: req.attempts,
    max_queue_seconds: req.hours * 3600,
    issues: [] as unknown[],
  };
  if (req.mode === "issues") {
    const nums = [...new Set(req.issues)];
    if (!nums.length || nums.length > 10 || !nums.every((n) => Number.isInteger(n) && n > 0)) return { ok: false, status: 400, error: "Select between 1 and 10 issues." };
    const entries = [];
    for (const n of nums) {
      const h = await findHarness(cfg, repo.repo, n);
      if (!h) return { ok: false, status: 422, error: `Issue #${n} has no reproducer harness, so it is not eligible.` };
      const files: Record<string, string> = {};
      for (const [rel, src] of Object.entries(h.entry.harness_files)) {
        const abs = resolve(h.dir, src);
        if (!abs.startsWith(h.dir + sep)) return { ok: false, status: 422, error: `Harness for #${n} points outside its directory.` };
        files[rel] = abs;
      }
      entries.push({ number: n, reproducer: h.entry.reproducer, expected_failure: h.entry.expected_failure, tests: h.entry.tests, protected: h.entry.protected ?? [], harness_files: files });
    }
    plan["issues"] = entries;
  } else {
    if (!req.label || !LABEL.test(req.label)) return { ok: false, status: 400, error: "Give the label to watch (letters, digits, space and . _ : / -)." };
    const hd = harnessDirs(cfg, repo.repo).find(() => true)!;
    await mkdir(hd, { recursive: true, mode: 0o700 });
    plan["watch"] = { label: req.label, duration_seconds: req.hours * 3600, poll_seconds: 300, max_issues: 5, rate_limit_reserve: 200, harness_dir: hd };
  }
  await mkdir(cfg.plansDir, { recursive: true, mode: 0o700 });
  const file = `${queueId}.json`;
  const path = join(cfg.plansDir, file);
  if (!path.startsWith(cfg.plansDir + sep) || !isAbsolute(path)) return { ok: false, status: 500, error: "bad plans directory" };
  try {
    await writeFile(path, JSON.stringify(plan, null, 2) + "\n", { mode: 0o600, flag: "wx" });
  } catch (e) {
    // Queue ids have minute resolution and a saved plan is never overwritten.
    if ((e as NodeJS.ErrnoException).code === "EEXIST")
      return { ok: false, status: 409, error: `A plan named ${queueId} was already composed this minute. Start or review that plan, or compose again in a minute.` };
    throw e;
  }
  return { ok: true, plan: await checkPlan(cfg, file) };
}

/** Plans composed in this workspace, newest first (for "Saved plans"). */
export async function plansDirExists(cfg: Cfg) {
  return stat(cfg.plansDir).then((s) => s.isDirectory()).catch(() => false);
}
export async function listPlanFiles(cfg: Cfg): Promise<string[]> {
  return (await readdir(cfg.plansDir).catch(() => [] as string[])).filter((f) => f.endsWith(".json")).sort(byCodeUnit).reverse();
}

/** Whether each provider's key file exists and is owner-only. The contents are never read here. */
export async function providerKeys(): Promise<Record<"openrouter" | "gemini", { present: boolean; ownerOnly: boolean; path: string }>> {
  const one = async (envName: string, dflt: string) => {
    const shown = process.env[envName] ?? dflt;
    const p = shown.replace(/^~(?=\/)/, homedir());
    try {
      const st = await stat(p);
      return { present: st.isFile(), ownerOnly: (st.mode & 0o077) === 0, path: shown };
    } catch {
      return { present: false, ownerOnly: false, path: shown };
    }
  };
  return { openrouter: await one("NOXX_OPENROUTER_KEY_FILE", "~/.noxx-secrets/openrouter.key"), gemini: await one("NOXX_GEMINI_KEY_FILE", "~/.noxx-secrets/gemini.key") };
}
