/**
 * Local execution control: the only code in the frontend that can change runtime state.
 *
 * It never implements orchestration. Every action is one of the backend's own operator commands
 * (`noxx night-shift run | cancel | authorize-replay | report`), started with a fixed argument vector,
 * the repository's own virtualenv Python in isolated mode, no shell and a minimal environment. The
 * browser supplies only identifiers (a plan file name from a fixed directory, a run id, an issue and
 * attempt number, a short reason); it never supplies a command, a path or a plan body.
 *
 * Disabled unless NOXX_CONTROL=1. See docs/CONTROL.md for the threat model.
 */
import { execFile, spawn } from "node:child_process";
import { createHash, createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { closeSync, constants as FS, openSync } from "node:fs";
import { lstat, mkdir, readdir, readFile, stat, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import { isAbsolute, join, resolve, sep } from "node:path";
import { byCodeUnit } from "@/lib/sort";

export const PLAN_FILE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,80}\.json$/;
export const RUN_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
export const OPERATOR = /^[A-Za-z0-9][A-Za-z0-9._@-]{0,39}$/;
/** Free text that ends up in a sealed record: printable, single line, bounded. */
export const REASON = /^[^\u0000-\u001f\u007f]{3,200}$/;
const MAX_PLAN_BYTES = 256 * 1024;
const UI_DIR = ".noxx-ui"; // launcher notes: which plan file started which run (never read by the backend)

export type ControlConfig =
  | { enabled: false; reason: string }
  | { enabled: true; home: string; runsDir: string; plansDir: string; operator: string; python: string };

function expand(p: string): string {
  return p.startsWith("~/") ? join(homedir(), p.slice(2)) : p;
}

export function controlConfig(env: NodeJS.ProcessEnv = process.env): ControlConfig {
  if (env.NOXX_PUBLIC === "1") return { enabled: false, reason: "This is a public, read-only deployment. Execution control exists only in the local workspace." };
  if (env.NOXX_CONTROL !== "1") return { enabled: false, reason: "Execution control is off. Start the workspace with NOXX_CONTROL=1 to run, cancel or authorize from the browser." };
  const home = env.NOXX_HOME ? resolve(expand(env.NOXX_HOME)) : resolve(process.cwd(), "..");
  const runsDir = env.NOXX_RUNS_DIR ? resolve(expand(env.NOXX_RUNS_DIR)) : "";
  const plansDir = env.NOXX_PLANS_DIR ? resolve(expand(env.NOXX_PLANS_DIR)) : "";
  const operator = env.NOXX_OPERATOR ?? "local-operator";
  if (!runsDir || !isAbsolute(runsDir)) return { enabled: false, reason: "NOXX_RUNS_DIR is not set. Execution control needs a runs directory." };
  if (!plansDir || !isAbsolute(plansDir)) return { enabled: false, reason: "NOXX_PLANS_DIR is not set. Execution control needs a directory of reviewed plan files." };
  if (!OPERATOR.test(operator)) return { enabled: false, reason: "NOXX_OPERATOR must be 1-40 characters of letters, digits and . _ @ -" };
  return { enabled: true, home, runsDir, plansDir, operator, python: join(home, ".venv", "bin", "python") };
}

// ───────────────────────── request authenticity ─────────────────────────

const LOOPBACK = new Set(["127.0.0.1", "localhost", "[::1]"]);

/** Host header → hostname, or null when malformed. */
export function hostName(host: string | null): string | null {
  if (!host || host.length > 300) return null;
  const m = /^(\[[0-9a-fA-F:]+\]|[A-Za-z0-9.-]+)(?::(\d{1,5}))?$/.exec(host);
  return m ? m[1]!.toLowerCase() : null;
}
export const isLoopbackHost = (host: string | null) => {
  const h = hostName(host);
  return h != null && LOOPBACK.has(h);
};

const SECRET_KEY = Symbol.for("noxx.control.secret");
function secret(): Buffer {
  const g = globalThis as unknown as Record<symbol, Buffer | undefined>;
  return (g[SECRET_KEY] ??= randomBytes(32));
}
/** A per-process token rendered into pages served to loopback hosts. A cross-origin page cannot read it. */
export function controlToken(): string {
  return createHmac("sha256", secret()).update("noxx-control-v1").digest("base64url");
}

export type GuardInput = { method: string; host: string | null; origin: string | null; secFetchSite: string | null; contentType: string | null; token: string | null };

/** Checks every property of a mutation request. Returns a reason when refused. */
export function refuse(req: GuardInput): string | null {
  if (req.method !== "POST") return "method not allowed";
  if (!isLoopbackHost(req.host)) return "execution control answers only on a loopback host";
  if (!req.origin || req.origin !== `http://${req.host}`) return "cross-origin request refused";
  if (req.secFetchSite && req.secFetchSite !== "same-origin") return "cross-site request refused";
  if (!req.contentType?.toLowerCase().startsWith("application/json")) return "expected application/json";
  const want = Buffer.from(controlToken());
  const got = Buffer.from(req.token ?? "");
  if (got.length !== want.length || !timingSafeEqual(got, want)) return "missing or invalid control token";
  return null;
}

// ───────────────────────── running the backend ─────────────────────────

const ENV = (): Record<string, string> => ({ PATH: "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", HOME: homedir(), LANG: "C.UTF-8" });
const CLI_BOOT = "import sys; sys.path.insert(0, sys.argv[1]); from noxx.cli import main; raise SystemExit(main(sys.argv[2:]))";

/** Reads a plan through the backend's own `load_plan` (no network, no VM) and summarises it without paths or secrets. */
const CHECK_BOOT = String.raw`
import sys, json, os, hashlib
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from noxx.vm.night_shift import load_plan, PlanError
p = Path(sys.argv[2])
try:
    raw = p.read_bytes()
    plan = load_plan(p)
except (PlanError, ValueError, KeyError, TypeError) as e:
    print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"})); raise SystemExit(0)
def secret_file(v):
    if not v: return None
    f = Path(os.path.expanduser(str(v)))
    try:
        st = f.stat()
    except OSError:
        return {"present": False, "owner_only": False}
    return {"present": f.is_file(), "owner_only": (st.st_mode & 0o077) == 0}
prov = plan.get("provider") or {}
w = plan.get("watch")
print(json.dumps({"ok": True, "sha256": hashlib.sha256(raw).hexdigest(), "queue_id": plan["queue_id"],
  "fixture": plan.get("fixture") is True, "github": (plan.get("repo") or {}).get("github"),
  "commit": plan["repo"]["commit"],
  "issues": [{"number": int(i["number"]), "reproducer": i["reproducer"], "tests": i["tests"],
              "harness_ok": all(Path(s).is_file() for s in (i.get("harness_files") or {}).values())} for i in plan["issues"]],
  "watch": None if w is None else {k: w.get(k) for k in ("label", "duration_seconds", "poll_seconds", "max_issues")},
  "provider": {"mode": prov.get("mode"), "model": prov.get("model"), "key": secret_file(prov.get("key_file"))},
  "sonar": None if not plan.get("sonar") else {"token": secret_file(plan["sonar"].get("token_file"))},
  "budget": plan.get("budget") or {"max_requests": 20},
  "max_repair_attempts": int(plan.get("max_repair_attempts", 1)), "repair_seconds": int(plan.get("repair_seconds", 1200)),
  "max_queue_seconds": int(plan.get("max_queue_seconds", 6 * 3600 + 1800))}))
`;

function run(cfg: Extract<ControlConfig, { enabled: true }>, args: string[], timeoutMs = 20_000): Promise<{ code: number; out: string; err: string }> {
  return new Promise((done) => {
    execFile(cfg.python, ["-I", "-B", ...args], { cwd: cfg.home, env: ENV() as unknown as NodeJS.ProcessEnv, timeout: timeoutMs, maxBuffer: 512 * 1024, windowsHide: true }, (e, out, err) => {
      const code = e ? (typeof (e as { code?: unknown }).code === "number" ? ((e as { code: number }).code) : 1) : 0;
      done({ code, out: String(out), err: String(err) });
    });
  });
}

const nightShift = (cfg: Extract<ControlConfig, { enabled: true }>, args: string[]) => run(cfg, ["-c", CLI_BOOT, join(cfg.home, "src"), "night-shift", ...args]);

/** Removes machine-specific prefixes from text that is shown in the browser. */
export function scrubText(s: string, cfg?: { home: string; runsDir: string; plansDir: string }): string {
  const pairs: [string, string][] = cfg ? [[cfg.runsDir, "$RUNS"], [cfg.plansDir, "$PLANS"], [cfg.home, "$NOXX_HOME"]] : [];
  pairs.push([homedir(), "~"]);
  let t = s;
  // Longest first, and only at a path boundary, so "/r" never rewrites the inside of "/run-1".
  for (const [p, label] of pairs.filter(([p]) => p.length > 1).sort((a, b) => b[0].length - a[0].length)) {
    const esc = p.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    t = t.replace(new RegExp(`(?<![\\w./-])${esc}(?=$|[/\\s"'),:;])`, "g"), label);
  }
  return t.slice(0, 2000);
}

// ───────────────────────── plans ─────────────────────────

export type PlanSummary = {
  ok: true; file: string; sha256: string; queue_id: string; fixture: boolean; github: string | null; commit: string;
  issues: { number: number; reproducer: string; tests: string[]; harness_ok: boolean }[];
  watch: { label: string; duration_seconds?: number; poll_seconds?: number; max_issues?: number } | null;
  provider: { mode: "disabled" | "fixture" | "openrouter" | "gemini"; model: string | null; key: { present: boolean; owner_only: boolean } | null };
  sonar: { token: { present: boolean; owner_only: boolean } | null } | null;
  budget: { max_requests?: number; queue_max_requests?: number };
  max_repair_attempts: number; repair_seconds: number; max_queue_seconds: number;
};
export type PlanResult = PlanSummary | { ok: false; file: string; error: string };

/** Resolves a plan file name to a regular, non-symlinked file directly inside the plans directory. */
async function planPath(cfg: Extract<ControlConfig, { enabled: true }>, file: string): Promise<string | null> {
  if (!PLAN_FILE.test(file)) return null;
  const p = join(cfg.plansDir, file);
  if (!p.startsWith(cfg.plansDir + sep)) return null;
  try {
    const st = await lstat(p);
    return st.isFile() && !st.isSymbolicLink() && st.size <= MAX_PLAN_BYTES ? p : null;
  } catch {
    return null;
  }
}

export async function checkPlan(cfg: Extract<ControlConfig, { enabled: true }>, file: string): Promise<PlanResult> {
  const p = await planPath(cfg, file);
  if (!p) return { ok: false, file, error: "not a plan file in the plans directory" };
  const r = await run(cfg, ["-c", CHECK_BOOT, join(cfg.home, "src"), p]);
  try {
    const j = JSON.parse(r.out.trim().split("\n").pop() ?? "") as PlanSummary | { ok: false; error: string };
    return j.ok ? { ...j, file } : { ok: false, file, error: scrubText(j.error, cfg) };
  } catch {
    return { ok: false, file, error: scrubText(r.err.trim().split("\n").slice(-2).join(" ") || "the plan could not be checked", cfg) };
  }
}

export async function listPlans(cfg: Extract<ControlConfig, { enabled: true }>): Promise<PlanResult[]> {
  let names: string[];
  try {
    names = (await readdir(cfg.plansDir)).filter((n) => PLAN_FILE.test(n)).sort(byCodeUnit).slice(0, 50);
  } catch {
    return [];
  }
  return Promise.all(names.map((n) => checkPlan(cfg, n)));
}

// ───────────────────────── readiness ─────────────────────────

export type Check = { id: string; label: string; ok: boolean; detail: string; requiredFor: "all" | "real" | "vm" };

async function exists(p: string, kind: "file" | "dir" = "file"): Promise<boolean> {
  try {
    const st = await stat(p);
    return kind === "file" ? st.isFile() : st.isDirectory();
  } catch {
    return false;
  }
}
async function which(bin: string): Promise<boolean> {
  for (const d of ENV().PATH!.split(":")) if (await exists(join(d, bin))) return true;
  return false;
}

/** The disposable-VM backend: the launcher and the pinned guest images. Local file checks only. */
export async function vmStatus(home: string): Promise<{ vmctl: boolean; images: boolean; pins: string[]; present: string[] }> {
  const vm = process.env.NOXX_VM_DIR ? resolve(expand(process.env.NOXX_VM_DIR)) : join(homedir(), ".noxx-dev", "vm");
  let images: string[] = [];
  try {
    images = await readdir(join(vm, "images"));
  } catch {
    /* none */
  }
  const pins: string[] = [];
  for (const f of ["pins.json", "pins-tirion.json"]) {
    try {
      const j = JSON.parse(await readFile(join(home, "src", "noxx", "vm", f), "utf8")) as Record<string, unknown>;
      if (typeof j["image"] === "string" && /^guest-v\d+$/.test(j["image"])) pins.push(j["image"]);
    } catch {
      /* reported by the caller */
    }
  }
  const present = images.filter((i) => i.startsWith("guest-"));
  return { vmctl: await exists(join(vm, "bin", "noxx-vmctl")), images: pins.length > 0 ? pins.every((p) => images.includes(p)) : present.length > 0, pins, present };
}

/** Local, read-only checks. Nothing here contacts the network, reads a secret or starts a VM. */
export async function readiness(cfg: Extract<ControlConfig, { enabled: true }>): Promise<Check[]> {
  const vms = await vmStatus(cfg.home);
  const pins = vms.pins;
  const runsMode = await stat(cfg.runsDir).then((s) => (s.isDirectory() ? s.mode & 0o777 : -1)).catch(() => -1);
  const plansOk = await exists(cfg.plansDir, "dir");
  const [vmctlOk, nodeOk, gitOk] = [vms.vmctl, await which("node"), await which("git")];
  const checks: Check[] = [
    { id: "platform", label: "Apple silicon Mac", ok: process.platform === "darwin" && process.arch === "arm64", detail: `${process.platform}/${process.arch}. Disposable VMs need macOS Virtualization.framework on Apple silicon.`, requiredFor: "vm" },
    { id: "python", label: "Noxx runtime installed", ok: await exists(cfg.python), detail: (await exists(cfg.python)) ? "Virtualenv Python found in the Noxx checkout." : "No .venv in the Noxx checkout. Run scripts/noxx-setup.", requiredFor: "all" },
    { id: "omega", label: "Omega workflow built", ok: (await exists(join(cfg.home, "omega", "dist", "workflow.js"))) && (await exists(join(cfg.home, "omega", "node_modules", ".bin", "omega"))), detail: "omega/dist/workflow.js and the omega CLI (npm ci --ignore-scripts && npm run build in omega/).", requiredFor: "all" },
    { id: "node", label: "Node.js on PATH", ok: nodeOk, detail: nodeOk ? "Omega's local server runs on Node.js." : "Not found. Install Node.js 22.18 or later.", requiredFor: "all" },
    { id: "git", label: "git on PATH", ok: gitOk, detail: gitOk ? "Used to pin the baseline and reconstruct candidate diffs." : "Not found. Run xcode-select --install.", requiredFor: "all" },
    { id: "vmctl", label: "VM launcher", ok: vmctlOk, detail: vmctlOk ? "noxx-vmctl is in the VM directory." : "Missing. Run scripts/noxx-setup --vm to build and verify it.", requiredFor: "vm" },
    { id: "images", label: "Guest images", ok: vms.images, detail: pins.length ? `Pinned: ${pins.join(", ")}. Present: ${vms.present.join(", ") || "none"}.${vms.images ? "" : " Run scripts/noxx-setup --vm."}` : "No image pins found in the Noxx checkout.", requiredFor: "vm" },
    { id: "runs", label: "Runs directory is owner-only", ok: runsMode < 0 || runsMode === 0o700, detail: runsMode < 0 ? "Missing; it is created on first launch." : `mode ${runsMode.toString(8)}; the backend requires 700.`, requiredFor: "all" },
    { id: "plans", label: "Plans directory", ok: plansOk, detail: plansOk ? "Reviewed plan files are read from here." : "NOXX_PLANS_DIR does not exist.", requiredFor: "all" },
    { id: "gh", label: "GitHub CLI", ok: await which("gh"), detail: "Real GitHub issues are fetched with an authenticated gh (gh auth login). Fixture plans do not need it.", requiredFor: "real" },
  ];
  return checks;
}

// ───────────────────────── actions ─────────────────────────

export type ActionResult = { ok: true; run: string; message: string } | { ok: false; error: string; status: number };

async function runDir(cfg: Extract<ControlConfig, { enabled: true }>, run: string): Promise<string | null> {
  if (!RUN_ID.test(run)) return null;
  const d = join(cfg.runsDir, run);
  try {
    const st = await lstat(d);
    return st.isDirectory() && !st.isSymbolicLink() ? d : null;
  } catch {
    return null;
  }
}

type Launch = { v: 1; plan: string; plan_sha256: string; started_at: string; by: string };
async function readLaunch(cfg: Extract<ControlConfig, { enabled: true }>, run: string): Promise<Launch | null> {
  try {
    const j = JSON.parse(await readFile(join(cfg.runsDir, UI_DIR, `${run}.json`), "utf8")) as Launch;
    return j.v === 1 && PLAN_FILE.test(j.plan) ? j : null;
  } catch {
    return null;
  }
}

const stamp = () => new Date().toISOString().replace(/[-:]/g, "").replace(/\.\d+Z$/, "Z").replace("T", "-").toLowerCase();

/** Is a driver process alive for this state dir? From its own last driver_started event and the process table. */
export async function driverAlive(state: string): Promise<boolean> {
  try {
    const lines = (await readFile(join(state, "events.jsonl"), "utf8")).trimEnd().split("\n");
    for (let i = lines.length - 1; i >= 0; i--) {
      const e = JSON.parse(lines[i]!) as { event?: string; pid?: number };
      if (e.event === "driver_finished") return false;
      if (e.event === "driver_started" && typeof e.pid === "number") {
        try {
          process.kill(e.pid, 0);
          return true;
        } catch {
          return false;
        }
      }
    }
  } catch {
    /* no events yet */
  }
  return false;
}

async function launch(cfg: Extract<ControlConfig, { enabled: true }>, run: string, plan: string): Promise<ActionResult> {
  const state = join(cfg.runsDir, run);
  await mkdir(cfg.runsDir, { recursive: true, mode: 0o700 });
  await mkdir(join(cfg.runsDir, UI_DIR), { recursive: true, mode: 0o700 });
  await mkdir(state, { recursive: true, mode: 0o700 });
  const logPath = join(cfg.runsDir, UI_DIR, `${run}.console.log`);
  const fd = openSync(logPath, FS.O_WRONLY | FS.O_CREAT | FS.O_APPEND | FS.O_NOFOLLOW, 0o600);
  let exited: number | null = null;
  try {
    const child = spawn(cfg.python, ["-I", "-B", "-c", CLI_BOOT, join(cfg.home, "src"), "night-shift", "run", "--plan", plan, "--state-dir", state], {
      cwd: cfg.home, env: ENV() as unknown as NodeJS.ProcessEnv, detached: true, stdio: ["ignore", fd, fd], windowsHide: true,
    });
    child.on("exit", (c) => (exited = c ?? 1));
    child.unref();
  } finally {
    closeSync(fd);
  }
  // Report success only once the backend itself has recorded the start; report its own refusal otherwise.
  for (let i = 0; i < 40; i++) {
    await new Promise((r) => setTimeout(r, 250));
    if (exited != null) {
      const log = await readFile(logPath, "utf8").catch(() => "");
      const why = log.trim().split("\n").filter((l) => l.startsWith("night-shift:")).pop() ?? `the driver exited with status ${exited}`;
      return { ok: false, status: exited === 3 ? 409 : 422, error: scrubText(why.replace(/^night-shift:\s*/, ""), cfg) };
    }
    if (await driverAlive(state)) return { ok: true, run, message: "Started. The driver recorded driver_started." };
  }
  return { ok: true, run, message: "The driver is starting; events will appear shortly." };
}

export async function startRun(cfg: Extract<ControlConfig, { enabled: true }>, file: string, confirm: string): Promise<ActionResult> {
  const p = await planPath(cfg, file);
  if (!p) return { ok: false, status: 404, error: "Unknown plan." };
  const summary = await checkPlan(cfg, file);
  if (!summary.ok) return { ok: false, status: 422, error: `The plan does not validate: ${summary.error}` };
  if (confirm !== summary.queue_id) return { ok: false, status: 400, error: "Confirmation does not match the plan's queue id." };
  if (summary.provider.mode === "openrouter" || summary.provider.mode === "gemini") {
    if (!summary.provider.key?.present) return { ok: false, status: 422, error: "The plan's provider key file is missing." };
    if (!summary.provider.key.owner_only) return { ok: false, status: 422, error: "The plan's provider key file must be owner-only (chmod 600)." };
  }
  // One driver per plan at a time from this workspace (the backend's driver.lock still guards each state dir).
  for (const r of await readdir(join(cfg.runsDir, UI_DIR)).catch(() => [] as string[])) {
    if (!r.endsWith(".json")) continue;
    const l = await readLaunch(cfg, r.slice(0, -5));
    if (l?.plan === file && (await driverAlive(join(cfg.runsDir, r.slice(0, -5))))) return { ok: false, status: 409, error: `A run of this plan is already executing (${r.slice(0, -5)}).` };
  }
  const run = `${summary.queue_id}-${stamp()}`;
  if (await runDir(cfg, run)) return { ok: false, status: 409, error: "A run with this id already exists; try again in a second." };
  const raw = await readFile(/*turbopackIgnore: true*/ p);
  await mkdir(join(cfg.runsDir, UI_DIR), { recursive: true, mode: 0o700 });
  const rec: Launch = { v: 1, plan: file, plan_sha256: createHash("sha256").update(raw).digest("hex"), started_at: new Date().toISOString(), by: cfg.operator };
  await writeFile(join(cfg.runsDir, UI_DIR, `${run}.json`), JSON.stringify(rec, null, 2), { mode: 0o600, flag: "wx" });
  return launch(cfg, run, p);
}

export async function resumeRun(cfg: Extract<ControlConfig, { enabled: true }>, run: string): Promise<ActionResult> {
  const d = await runDir(cfg, run);
  if (!d) return { ok: false, status: 404, error: "Unknown run." };
  const l = await readLaunch(cfg, run);
  if (!l) return { ok: false, status: 409, error: "This run was not started from this workspace, so its plan is unknown here. Resume it with the CLI." };
  const p = await planPath(cfg, l.plan);
  if (!p) return { ok: false, status: 409, error: `The plan file ${l.plan} is no longer in the plans directory.` };
  if (createHash("sha256").update(await readFile(/*turbopackIgnore: true*/ p)).digest("hex") !== l.plan_sha256) return { ok: false, status: 409, error: `The plan file ${l.plan} changed since this run started. A resumed run must use the same plan.` };
  if (await driverAlive(d)) return { ok: false, status: 409, error: "The driver is already running." };
  return launch(cfg, run, p);
}

export async function cancelRun(cfg: Extract<ControlConfig, { enabled: true }>, run: string, reason: string): Promise<ActionResult> {
  const d = await runDir(cfg, run);
  if (!d) return { ok: false, status: 404, error: "Unknown run." };
  if (!REASON.test(reason)) return { ok: false, status: 400, error: "Give a reason of 3 to 200 printable characters." };
  const r = await nightShift(cfg, ["cancel", "--state-dir", d, "--by", cfg.operator, "--reason", reason]);
  return r.code === 0 ? { ok: true, run, message: "Cancel requested. The driver stops at its next safe point and records it." } : { ok: false, status: 500, error: scrubText(r.err.trim() || "cancel failed", cfg) };
}

export async function authorizeReplay(cfg: Extract<ControlConfig, { enabled: true }>, run: string, issue: number, attempt: number, reason: string): Promise<ActionResult> {
  const d = await runDir(cfg, run);
  if (!d) return { ok: false, status: 404, error: "Unknown run." };
  if (!Number.isInteger(issue) || issue <= 0 || !Number.isInteger(attempt) || attempt <= 0 || attempt > 100) return { ok: false, status: 400, error: "Invalid issue or attempt." };
  if (!REASON.test(reason)) return { ok: false, status: 400, error: "Give a reason of 3 to 200 printable characters." };
  if (!(await exists(join(d, "issues", String(issue)), "dir"))) return { ok: false, status: 404, error: "Unknown issue for this run." };
  const r = await nightShift(cfg, ["authorize-replay", "--state-dir", d, "--issue", String(issue), "--attempt", String(attempt), "--by", cfg.operator, "--reason", reason]);
  return r.code === 0 ? { ok: true, run, message: `Replay of attempt ${attempt} authorized and recorded. Resume the run to retry it.` } : { ok: false, status: 409, error: scrubText(r.err.trim().split("\n").pop() || "authorization refused", cfg) };
}

export async function regenerateReport(cfg: Extract<ControlConfig, { enabled: true }>, run: string): Promise<ActionResult> {
  const d = await runDir(cfg, run);
  if (!d) return { ok: false, status: 404, error: "Unknown run." };
  if (await driverAlive(d)) return { ok: false, status: 409, error: "The run is still executing; the driver writes the report when it finishes." };
  const r = await nightShift(cfg, ["report", "--state-dir", d]);
  return r.code === 0 ? { ok: true, run, message: "Morning report regenerated from the run's records." } : { ok: false, status: 500, error: scrubText(r.err.trim().split("\n").pop() || "report failed", cfg) };
}

/** What this workspace may do for a given run, for rendering only (the server re-checks on every action). */
export async function runControls(cfg: ControlConfig, run: string): Promise<{ enabled: boolean; running: boolean; launchedHere: boolean } > {
  if (!cfg.enabled) return { enabled: false, running: false, launchedHere: false };
  const d = await runDir(cfg, run);
  if (!d) return { enabled: false, running: false, launchedHere: false };
  return { enabled: true, running: await driverAlive(d), launchedHere: !!(await readLaunch(cfg, run)) };
}
