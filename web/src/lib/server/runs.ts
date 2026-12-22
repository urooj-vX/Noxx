/**
 * Read-only adapter over Noxx state directories.
 *
 * Security properties (tested in tests/adapter.test.ts):
 * - Only two roots are ever read: NOXX_RUNS_DIR (live) and ./evidence (demo, recorded runs).
 * - A run id is never joined into a path. It is looked up in a directory listing of the root.
 * - Only the artifact names in docs/FRONTEND_HANDOFF.md are read, from fixed path segments and validated
 *   integers. Symbolic links, non-regular files and oversized files are refused.
 * - Omega's private directory, tokens, logs and locks are never opened. spec.json is read only on the
 *   server; its repository path is used for the git read of candidate files and never sent to a page.
 * - Every string that leaves this module is scrubbed of absolute paths.
 */
import { cache } from "react";
import { lstat, readdir, readFile, realpath } from "node:fs/promises";
import { join, resolve, sep } from "node:path";
import { checkSeal } from "@/lib/evidence/canonical";
import { byCodeUnit } from "@/lib/sort";
import { readCandidateFiles, type CandidateFiles } from "@/lib/evidence/git-blobs";
import { scrubDeep, scrubString } from "@/lib/evidence/scrub";
import { deriveRun, listItem } from "@/lib/domain/derive";
import type { RunListItem, RunView, SealState, SourceId } from "@/lib/domain/model";
import {
  AttemptFinishedSchema,
  AttemptStartedSchema,
  BudgetSchema,
  DispatchSchema,
  EventSchema,
  ReplaySchema,
  ReportSchema,
  SpecSchema,
  StageRecordSchema,
  type RawAttempt,
  type RawEvent,
  type RawIssue,
  type RawRun,
} from "@/lib/domain/raw";

const RUN_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const MAX_FILE = 4 * 1024 * 1024;
const MAX_EVENTS_FILE = 32 * 1024 * 1024;
const MAX_ISSUES = 500;

export type SourceState =
  | { id: SourceId; configured: false }
  | { id: SourceId; configured: true; available: false; error: string; rootLabel: string }
  | { id: SourceId; configured: true; available: true; rootLabel: string; root: string };

function homeLabel(p: string): string {
  const home = process.env.HOME;
  return home && p.startsWith(home + sep) ? "~" + p.slice(home.length) : scrubString(p);
}

export const sourceState = cache(async (id: SourceId): Promise<SourceState> => {
  const configured = id === "demo" ? join(process.cwd(), "evidence") : process.env.NOXX_RUNS_DIR?.trim();
  if (!configured) return { id, configured: false };
  const abs = resolve(configured);
  try {
    const root = await realpath(abs);
    const st = await lstat(root);
    if (!st.isDirectory()) return { id, configured: true, available: false, error: "not a directory", rootLabel: homeLabel(abs) };
    return { id, configured: true, available: true, rootLabel: id === "demo" ? "web/evidence (recorded runs)" : homeLabel(root), root };
  } catch (e) {
    return { id, configured: true, available: false, error: (e as NodeJS.ErrnoException).code ?? "unreadable", rootLabel: homeLabel(abs) };
  }
});

async function isRegular(p: string, max: number): Promise<boolean> {
  try {
    const st = await lstat(p);
    return st.isFile() && !st.isSymbolicLink() && st.size <= max;
  } catch {
    return false;
  }
}

async function isDir(p: string): Promise<boolean> {
  try {
    const st = await lstat(p);
    return st.isDirectory() && !st.isSymbolicLink();
  } catch {
    return false;
  }
}

/** Run id → state directory, from a listing of the root only. */
const discover = cache(async (id: SourceId): Promise<Map<string, string>> => {
  const src = await sourceState(id);
  const out = new Map<string, string>();
  if (!src.configured || !src.available) return out;
  if (await isRegular(join(src.root, "events.jsonl"), MAX_EVENTS_FILE)) {
    const name = src.root.split(sep).pop() ?? "run";
    if (RUN_ID.test(name)) out.set(name, src.root);
    return out;
  }
  let names: string[] = [];
  try {
    names = (await readdir(src.root)).sort(byCodeUnit);
  } catch {
    return out;
  }
  for (const name of names.slice(0, 2000)) {
    if (!RUN_ID.test(name)) continue;
    const dir = join(src.root, name);
    if (!(await isDir(dir))) continue;
    if (await isRegular(join(dir, "events.jsonl"), MAX_EVENTS_FILE)) out.set(name, dir);
    else if ((await isDir(join(dir, "state"))) && (await isRegular(join(dir, "state", "events.jsonl"), MAX_EVENTS_FILE))) out.set(name, join(dir, "state"));
  }
  return out;
});

type Problems = { path: string; problem: string }[];

async function readText(state: string, rel: string, problems: Problems, max = MAX_FILE): Promise<string | null> {
  const p = join(state, ...rel.split("/"));
  if (!p.startsWith(state + sep)) return null;
  try {
    const st = await lstat(p);
    if (st.isSymbolicLink() || !st.isFile()) {
      problems.push({ path: rel, problem: "not a regular file; refused" });
      return null;
    }
    if (st.size > max) {
      problems.push({ path: rel, problem: `larger than ${max} bytes; refused` });
      return null;
    }
    return await readFile(p, "utf8");
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code !== "ENOENT") problems.push({ path: rel, problem: "unreadable" });
    return null;
  }
}

async function listNames(state: string, rel: string, pattern: RegExp): Promise<string[]> {
  const p = join(state, ...rel.split("/"));
  if (!(await isDir(p))) return [];
  try {
    return (await readdir(p)).filter((n) => pattern.test(n)).sort((a, b) => a.localeCompare(b, "en", { numeric: true }));
  } catch {
    return [];
  }
}

interface Ctx {
  state: string;
  problems: Problems;
  seals: Record<string, SealState>;
  scrubbedInExport: Set<string>;
}

async function readJson<T>(ctx: Ctx, rel: string, schema: { safeParse: (v: unknown) => { success: true; data: T } | { success: false; error: { issues: { path: PropertyKey[]; message: string }[] } } }): Promise<T | null> {
  const text = await readText(ctx.state, rel, ctx.problems);
  if (text == null) return null;
  let data: unknown;
  try {
    data = JSON.parse(text);
  } catch {
    ctx.problems.push({ path: rel, problem: "invalid JSON" });
    return null;
  }
  if (data && typeof data === "object" && "record_sha256" in data) {
    const seal = checkSeal(text);
    ctx.seals[rel] = seal.state === "mismatch" && ctx.scrubbedInExport.has(rel) ? "redacted" : seal.state;
  }
  const parsed = schema.safeParse(data);
  if (!parsed.success) {
    const first = parsed.error.issues[0];
    ctx.problems.push({ path: rel, problem: `does not match the expected schema (${first ? `${first.path.join(".")}: ${first.message}` : "invalid"})` });
    return null;
  }
  return parsed.data;
}

const anyObject = { safeParse: (v: unknown) => (v && typeof v === "object" && !Array.isArray(v) ? { success: true as const, data: v as Record<string, unknown> } : { success: false as const, error: { issues: [{ path: [], message: "expected an object" }] } }) };

async function loadRaw(source: SourceId, id: string, state: string): Promise<{ raw: RawRun; repos: Map<number, string> }> {
  const ctx: Ctx = { state, problems: [], seals: {}, scrubbedInExport: new Set() };
  let label: string | null = null;
  if (source === "demo") {
    const manifest = await readJson(ctx, "EVIDENCE.json", anyObject);
    label = typeof manifest?.["label"] === "string" ? manifest["label"] : null;
    for (const f of Array.isArray(manifest?.["files"]) ? manifest["files"] : []) {
      if (f && typeof f === "object" && (f as Record<string, unknown>)["scrubbed"] === true) ctx.scrubbedInExport.add(String((f as Record<string, unknown>)["path"]));
    }
  }
  const events: RawEvent[] = [];
  const evText = await readText(state, "events.jsonl", ctx.problems, MAX_EVENTS_FILE);
  let bad = 0;
  for (const line of (evText ?? "").split("\n")) {
    if (!line.trim()) continue;
    try {
      const p = EventSchema.safeParse(JSON.parse(line));
      if (p.success) events.push(p.data as RawEvent);
      else bad++;
    } catch {
      bad++;
    }
  }
  if (bad) ctx.problems.push({ path: "events.jsonl", problem: `${bad} line(s) are not valid events and were skipped` });
  events.sort((a, b) => a.t - b.t);

  const morningReport = await readJson(ctx, "morning-report.json", anyObject);
  const morningReportMd = await isRegular(join(state, "morning-report.md"), MAX_FILE);
  const queue = await readJson(ctx, "queue.json", anyObject);
  const watch = await readJson(ctx, "watch.json", anyObject);
  for (const f of await listNames(state, "queue.d", /^\d+\.json$/)) await readJson(ctx, `queue.d/${f}`, anyObject);

  const dispatchByIssue = new Map<number, RawIssue["dispatch"]>();
  for (const f of await listNames(state, "dispatch", /^\d+\.\d+\.json$/)) {
    const d = await readJson(ctx, `dispatch/${f}`, DispatchSchema);
    const issue = Number(f.split(".")[0]);
    if (d) dispatchByIssue.set(issue, [...(dispatchByIssue.get(issue) ?? []), d]);
  }

  const issues: RawIssue[] = [];
  const repos = new Map<number, string>();
  for (const dir of (await listNames(state, "issues", /^\d{1,9}$/)).slice(0, MAX_ISSUES)) {
    const n = Number(dir);
    const base = `issues/${dir}`;
    const specName = source === "demo" ? "spec.public.json" : "spec.json";
    const spec = await readJson(ctx, `${base}/${specName}`, SpecSchema);
    if (source === "live") {
      const rawSpec = await readText(state, `${base}/spec.json`, []);
      try {
        const repo = rawSpec ? (JSON.parse(rawSpec) as Record<string, unknown>)["repo"] : null;
        if (typeof repo === "string" && repo.startsWith("/")) repos.set(n, repo);
      } catch {
        /* reported above */
      }
    }
    const stages: RawIssue["stages"] = {};
    for (const st of ["triage", "reproduce", "repair", "verify"] as const) {
      const rec = await readJson(ctx, `${base}/stages/${st}.json`, StageRecordSchema);
      if (rec) stages[st] = rec;
    }
    const attemptsMap = new Map<number, RawAttempt>();
    for (const f of await listNames(state, `${base}/attempts`, /^\d{1,4}\.(started|finished|replay-authorized)\.json$/)) {
      const [k, kind] = f.split(".") as [string, string];
      const a = attemptsMap.get(Number(k)) ?? { attempt: Number(k), started: null, finished: null, replay: null };
      if (kind === "started") a.started = await readJson(ctx, `${base}/attempts/${f}`, AttemptStartedSchema);
      if (kind === "finished") a.finished = await readJson(ctx, `${base}/attempts/${f}`, AttemptFinishedSchema);
      if (kind === "replay-authorized") a.replay = await readJson(ctx, `${base}/attempts/${f}`, ReplaySchema);
      attemptsMap.set(Number(k), a);
    }
    issues.push({
      n,
      spec,
      report: await readJson(ctx, `${base}/report.json`, ReportSchema),
      budget: await readJson(ctx, `${base}/budget.json`, BudgetSchema),
      stages,
      attempts: [...attemptsMap.values()].sort((a, b) => a.attempt - b.attempt),
      dispatch: dispatchByIssue.get(n) ?? [],
    });
  }
  return {
    raw: { source, id, label, events, morningReport, morningReportMd, queue, watch, issues, seals: ctx.seals, problems: ctx.problems, now: Date.now() / 1000 },
    repos,
  };
}

export const loadRun = cache(async (source: SourceId, id: string): Promise<RunView | null> => {
  if (!RUN_ID.test(id)) return null;
  const state = (await discover(source)).get(id);
  if (!state) return null;
  const { raw } = await loadRaw(source, id, state);
  return scrubDeep(deriveRun(raw));
});

export const listRuns = cache(async (source: SourceId): Promise<RunListItem[]> => {
  const ids = [...(await discover(source)).keys()];
  const runs = await Promise.all(ids.map((id) => loadRun(source, id)));
  return runs
    .filter((r): r is RunView => r != null)
    .map(listItem)
    .sort((a, b) => (b.last ?? 0) - (a.last ?? 0));
});

/** Candidate file contents, verified against the sealed repair record. */
export const loadCandidateFiles = cache(async (source: SourceId, id: string, issue: number): Promise<CandidateFiles | null> => {
  if (!RUN_ID.test(id) || !Number.isInteger(issue) || issue < 0) return null;
  const state = (await discover(source)).get(id);
  if (!state) return null;
  const problems: Problems = [];
  if (source === "demo") {
    const text = await readText(state, `issues/${issue}/candidate-files.json`, problems);
    if (!text) return null;
    try {
      return scrubDeep(JSON.parse(text) as CandidateFiles);
    } catch {
      return null;
    }
  }
  const { raw, repos } = await loadRaw(source, id, state);
  const rec = raw.issues.find((i) => i.n === issue)?.stages.repair;
  const repo = repos.get(issue);
  const cand = rec?.outputs["candidate"];
  if (!rec || typeof cand !== "string" || !rec.baseline) return null;
  if (!repo) return { method: "", baseline: rec.baseline, candidate: cand, files: [], error: "repository path not recorded" };
  const files = (rec.outputs["files"] ?? {}) as Record<string, { before_sha256?: string; after_sha256?: string }>;
  return scrubDeep(await readCandidateFiles(repo, rec.baseline, cand, files));
});

/** The backend's own morning report artifact, scrubbed of local paths, for download. */
export async function readReportArtifact(source: SourceId, id: string, kind: "md" | "json"): Promise<string | null> {
  if (!RUN_ID.test(id)) return null;
  const state = (await discover(source)).get(id);
  if (!state) return null;
  const text = await readText(state, kind === "md" ? "morning-report.md" : "morning-report.json", []);
  return text == null ? null : scrubString(text);
}

/** Cheap change detector for bounded live polling: size and mtime of events.jsonl. */
export async function runHead(source: SourceId, id: string): Promise<{ size: number; mtime: number } | null> {
  if (!RUN_ID.test(id)) return null;
  const state = (await discover(source)).get(id);
  if (!state) return null;
  try {
    const st = await lstat(join(state, "events.jsonl"));
    return { size: st.size, mtime: Math.round(st.mtimeMs) };
  } catch {
    return null;
  }
}

export function parseSource(v: string): SourceId | null {
  return v === "live" || v === "demo" ? v : null;
}
