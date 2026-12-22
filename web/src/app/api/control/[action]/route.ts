import { NextResponse, type NextRequest } from "next/server";
import { z } from "zod";
import { composePlan, connectRepo, GH_REPO, LABEL, LIMITS } from "@/lib/server/shift";
import { authorizeReplay, cancelRun, controlConfig, PLAN_FILE, REASON, refuse, regenerateReport, resumeRun, RUN_ID, startRun, type ActionResult } from "@/lib/server/control";

export const dynamic = "force-dynamic";

const runId = z.string().regex(RUN_ID);
const reason = z.string().regex(REASON);
const BODIES = {
  start: z.object({ plan: z.string().regex(PLAN_FILE), confirm: z.string().max(80) }).strict(),
  resume: z.object({ run: runId }).strict(),
  cancel: z.object({ run: runId, reason }).strict(),
  authorize: z.object({ run: runId, issue: z.number().int().positive(), attempt: z.number().int().positive().max(100), reason }).strict(),
  report: z.object({ run: runId }).strict(),
  connect: z.object({ repo: z.string().min(3).max(200) }).strict(),
  compose: z.object({
    repo: z.string().regex(GH_REPO),
    mode: z.enum(["issues", "watch"]),
    issues: z.array(z.number().int().positive()).max(10),
    label: z.string().regex(LABEL).optional(),
    hours: z.number().int().min(LIMITS.hours[0]).max(LIMITS.hours[1]),
    provider: z.enum(["disabled", "openrouter", "gemini"]),
    geminiNoBilling: z.boolean().optional(),
    maxRequests: z.number().int().min(LIMITS.maxRequests[0]).max(LIMITS.maxRequests[1]),
    attempts: z.number().int().min(LIMITS.attempts[0]).max(LIMITS.attempts[1]),
    repairMinutes: z.number().int().min(LIMITS.repairMinutes[0]).max(LIMITS.repairMinutes[1]),
  }).strict(),
} as const;

const json = (status: number, body: unknown) => NextResponse.json(body, { status, headers: { "cache-control": "no-store" } });

/** In-process guard against a double click sending the same action twice while the first is still running. */
const INFLIGHT = new Set<string>();

export async function POST(req: NextRequest, ctx: { params: Promise<{ action: string }> }) {
  const { action } = await ctx.params;
  const cfg = controlConfig();
  if (!cfg.enabled) return json(403, { ok: false, error: cfg.reason });
  const why = refuse({
    method: req.method,
    host: req.headers.get("host"),
    origin: req.headers.get("origin"),
    secFetchSite: req.headers.get("sec-fetch-site"),
    contentType: req.headers.get("content-type"),
    token: req.headers.get("x-noxx-control"),
  });
  if (why) return json(403, { ok: false, error: why });
  if (!(action in BODIES)) return json(404, { ok: false, error: "unknown action" });
  const text = await req.text();
  if (text.length > 4096) return json(413, { ok: false, error: "request too large" });
  let raw: unknown;
  try {
    raw = JSON.parse(text);
  } catch {
    return json(400, { ok: false, error: "invalid JSON" });
  }
  const parsed = BODIES[action as keyof typeof BODIES].safeParse(raw);
  if (!parsed.success) return json(400, { ok: false, error: "invalid request: " + parsed.error.issues.map((i) => i.path.join(".") || "body").join(", ") });
  const b = parsed.data as Record<string, unknown>;
  if (action === "connect" || action === "compose") {
    const k = `${action}:${String(b["repo"])}`;
    if (INFLIGHT.has(k)) return json(409, { ok: false, error: "The same request is already in progress." });
    INFLIGHT.add(k);
    try {
      const r = action === "connect" ? await connectRepo(b["repo"] as string) : await composePlan(cfg, b as Parameters<typeof composePlan>[1]);
      return r.ok ? json(200, r) : json(r.status, { ok: false, error: r.error });
    } catch {
      return json(500, { ok: false, error: "The request failed unexpectedly." });
    } finally {
      INFLIGHT.delete(k);
    }
  }
  const key = `${action}:${String(b["run"] ?? b["plan"])}`;
  if (INFLIGHT.has(key)) return json(409, { ok: false, error: "The same request is already in progress." });
  INFLIGHT.add(key);
  let r: ActionResult;
  try {
    switch (action) {
      case "start": r = await startRun(cfg, b["plan"] as string, b["confirm"] as string); break;
      case "resume": r = await resumeRun(cfg, b["run"] as string); break;
      case "cancel": r = await cancelRun(cfg, b["run"] as string, b["reason"] as string); break;
      case "authorize": r = await authorizeReplay(cfg, b["run"] as string, b["issue"] as number, b["attempt"] as number, b["reason"] as string); break;
      default: r = await regenerateReport(cfg, b["run"] as string);
    }
  } catch {
    r = { ok: false, status: 500, error: "The action failed unexpectedly; nothing was confirmed. Check the run's events before retrying." };
  } finally {
    INFLIGHT.delete(key);
  }
  return r.ok ? json(200, r) : json(r.status, { ok: false, error: r.error });
}

export function GET() {
  return json(405, { ok: false, error: "method not allowed" });
}
