/**
 * Execution control actions, driven end to end through the module's public exports against temporary
 * runs/plans directories. The backend is never started: execFile (plan checks, cancel, authorize-replay,
 * report) and spawn (night-shift run) are replaced by recorders that answer like the backend would.
 */
import { EventEmitter } from "node:events";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync, writeSync } from "node:fs";
import { createHash } from "node:crypto";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterAll, beforeEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";

type Reply = { code: number; out?: string; err?: string };
const h = vi.hoisted(() => ({
  calls: [] as { file: string; args: string[]; opts: { env?: Record<string, string>; cwd?: string } }[],
  spawns: [] as { file: string; args: string[]; opts: { env?: Record<string, string>; detached?: boolean; stdio?: unknown[] } }[],
  /** Answers execFile calls made with the configured python. */
  python: (_args: string[]): Reply => ({ code: 0, out: "" }),
  /** What the spawned driver does: record driver_started, or refuse on its console and exit. */
  driver: { mode: "alive" as "alive" | "refuse", exit: 3, line: "" },
}));

vi.mock("node:child_process", async (orig) => {
  const actual = await orig<typeof import("node:child_process")>();
  return {
    ...actual,
    execFile: vi.fn((file: string, args: string[], opts: { env?: Record<string, string>; cwd?: string }, cb: (e: unknown, out: string, err: string) => void) => {
      h.calls.push({ file, args, opts });
      const r = h.python(args);
      setImmediate(() => cb(r.code === 0 ? null : Object.assign(new Error("exit"), { code: r.code }), r.out ?? "", r.err ?? ""));
      return new EventEmitter();
    }),
    spawn: vi.fn((file: string, args: string[], opts: { env?: Record<string, string>; detached?: boolean; stdio?: unknown[] }) => {
      h.spawns.push({ file, args, opts });
      const child = Object.assign(new EventEmitter(), { unref: () => undefined });
      const state = args[args.indexOf("--state-dir") + 1]!;
      if (h.driver.mode === "alive") {
        writeFileSync(join(state, "events.jsonl"), JSON.stringify({ t: 1, ts: "x", event: "driver_started", pid: process.pid }) + "\n");
      } else {
        writeSync(opts.stdio![1] as number, `starting\n${h.driver.line}\n`);
        setTimeout(() => child.emit("exit", h.driver.exit), 5);
      }
      return child;
    }),
  };
});

import { authorizeReplay, cancelRun, checkPlan, controlConfig, controlToken, driverAlive, listPlans, readiness, regenerateReport, resumeRun, runControls, startRun, type ControlConfig } from "@/lib/server/control";

type Cfg = Extract<ControlConfig, { enabled: true }>;
const base = mkdtempSync(join(tmpdir(), "noxx-control-test-"));
const home = join(base, "home");
const runsDir = join(base, "runs");
const plansDir = join(base, "plans");
const vmDir = join(base, "vm");
const keyFile = join(base, "provider.key");
const env = { NOXX_CONTROL: "1", NOXX_HOME: home, NOXX_RUNS_DIR: runsDir, NOXX_PLANS_DIR: plansDir, NOXX_OPERATOR: "alice" } as unknown as NodeJS.ProcessEnv;
const cfg = controlConfig(env) as Cfg;

/** A summary as the backend's load_plan check prints it. */
const summary = (over: Record<string, unknown> = {}) => ({
  ok: true, sha256: "0".repeat(64), queue_id: "q-demo", fixture: true, github: null, commit: "a".repeat(40),
  issues: [{ number: 7, reproducer: "t.py::x", tests: ["t.py"], harness_ok: true }], watch: null,
  provider: { mode: "disabled", model: null, key: null }, sonar: null, budget: { max_requests: 5 },
  max_repair_attempts: 1, repair_seconds: 600, max_queue_seconds: 3600, ...over,
});
let plans: Record<string, Reply> = {};
let cli: (args: string[]) => Reply = () => ({ code: 0 });
const isCheck = (args: string[]) => args[5] !== "night-shift";

function writePlan(name: string, body = '{"v":1}') {
  writeFileSync(join(plansDir, name), body);
  return join(plansDir, name);
}
function runState(run: string, events: object[] = []) {
  const d = join(runsDir, run);
  mkdirSync(d, { recursive: true });
  if (events.length) writeFileSync(join(d, "events.jsonl"), events.map((e) => JSON.stringify(e)).join("\n") + "\n");
  return d;
}
function launchedHere(run: string, plan: string, sha: string) {
  mkdirSync(join(runsDir, ".noxx-ui"), { recursive: true });
  writeFileSync(join(runsDir, ".noxx-ui", `${run}.json`), JSON.stringify({ v: 1, plan, plan_sha256: sha, started_at: "x", by: "alice" }));
}
const sha = (s: string) => createHash("sha256").update(s).digest("hex");
const DEAD_PID = 999_999; // above macOS and Linux default pid_max

beforeEach(() => {
  rmSync(base, { recursive: true, force: true });
  for (const d of [home, runsDir, plansDir]) mkdirSync(d, { recursive: true, mode: 0o700 });
  chmodSync(runsDir, 0o700);
  h.calls.length = 0;
  h.spawns.length = 0;
  h.driver = { mode: "alive", exit: 3, line: "" };
  plans = {};
  cli = () => ({ code: 0 });
  h.python = (args) => {
    if (!isCheck(args)) return cli(args);
    const file = args[5]!.split("/").pop()!;
    return plans[file] ?? { code: 0, out: JSON.stringify(summary()) };
  };
});
afterAll(() => rmSync(base, { recursive: true, force: true }));

describe("controlConfig refusals and defaults", () => {
  it("explains each refusal so the operator can fix it", () => {
    expect(controlConfig({ NOXX_PUBLIC: "1", NOXX_CONTROL: "1" } as unknown as NodeJS.ProcessEnv)).toEqual({ enabled: false, reason: expect.stringMatching(/public, read-only deployment/) });
    expect(controlConfig({} as NodeJS.ProcessEnv)).toEqual({ enabled: false, reason: expect.stringMatching(/NOXX_CONTROL=1/) });
    expect(controlConfig({ NOXX_CONTROL: "0", NOXX_RUNS_DIR: "/r", NOXX_PLANS_DIR: "/p" } as unknown as NodeJS.ProcessEnv).enabled).toBe(false);
    expect(controlConfig({ NOXX_CONTROL: "1", NOXX_RUNS_DIR: "/r" } as unknown as NodeJS.ProcessEnv)).toEqual({ enabled: false, reason: expect.stringMatching(/NOXX_PLANS_DIR/) });
    expect(controlConfig({ NOXX_CONTROL: "1", NOXX_PLANS_DIR: "/p" } as unknown as NodeJS.ProcessEnv)).toEqual({ enabled: false, reason: expect.stringMatching(/NOXX_RUNS_DIR/) });
    expect(controlConfig({ NOXX_CONTROL: "1", NOXX_RUNS_DIR: "/r", NOXX_PLANS_DIR: "/p", NOXX_OPERATOR: "x".repeat(41) } as unknown as NodeJS.ProcessEnv)).toEqual({ enabled: false, reason: expect.stringMatching(/NOXX_OPERATOR/) });
  });
  it("defaults the operator and the Noxx home, and resolves relative directories", () => {
    const c = controlConfig({ NOXX_CONTROL: "1", NOXX_RUNS_DIR: "/r/../runs", NOXX_PLANS_DIR: "/p/" } as unknown as NodeJS.ProcessEnv) as Cfg;
    expect(c).toMatchObject({ enabled: true, runsDir: "/runs", plansDir: "/p", operator: "local-operator", home: join(process.cwd(), "..") });
    expect(c.python).toBe(join(process.cwd(), "..", ".venv", "bin", "python"));
  });
});

describe("checkPlan / listPlans", () => {
  it("never hands a non-plan name, a symlink or an oversized file to the backend", async () => {
    writeFileSync(join(base, "outside.json"), "{}");
    symlinkSync(join(base, "outside.json"), join(plansDir, "link.json"));
    writePlan("huge.json", "x".repeat(256 * 1024 + 1));
    mkdirSync(join(plansDir, "dir.json"));
    for (const f of ["../outside.json", "link.json", "huge.json", "dir.json", "missing.json", "plan.yaml"]) {
      expect(await checkPlan(cfg, f)).toEqual({ ok: false, file: f, error: "not a plan file in the plans directory" });
    }
    expect(h.calls).toHaveLength(0);
  });
  it("runs the backend's load_plan with isolated python, a minimal environment and the plan's absolute path", async () => {
    const p = writePlan("good.json");
    expect(await checkPlan(cfg, "good.json")).toEqual({ ...summary(), file: "good.json" });
    const c = h.calls[0]!;
    expect(c.file).toBe(join(home, ".venv", "bin", "python"));
    expect(c.args.slice(0, 3)).toEqual(["-I", "-B", "-c"]);
    expect(c.args.slice(4)).toEqual([join(home, "src"), p]);
    expect(c.opts.cwd).toBe(home);
    expect(Object.keys(c.opts.env!).sort()).toEqual(["HOME", "LANG", "PATH"]);
  });
  it("reports the backend's own validation error with machine paths removed", async () => {
    writePlan("bad.json");
    plans["bad.json"] = { code: 0, out: "noise\n" + JSON.stringify({ ok: false, error: `PlanError: harness ${plansDir}/h.py missing under ${home}/src` }) };
    expect(await checkPlan(cfg, "bad.json")).toEqual({ ok: false, file: "bad.json", error: "PlanError: harness $PLANS/h.py missing under $NOXX_HOME/src" });
  });
  it("falls back to the last stderr lines, or a generic message, when the check prints no verdict", async () => {
    writePlan("crash.json");
    writePlan("silent.json");
    plans["crash.json"] = { code: 1, out: "", err: `Traceback\n  File "${home}/src/noxx/x.py"\nImportError: no module` };
    plans["silent.json"] = { code: 1, out: "", err: "" };
    expect(await checkPlan(cfg, "crash.json")).toEqual({ ok: false, file: "crash.json", error: '  File "$NOXX_HOME/src/noxx/x.py" ImportError: no module' });
    expect(await checkPlan(cfg, "silent.json")).toEqual({ ok: false, file: "silent.json", error: "the plan could not be checked" });
  });
  it("lists only plan-shaped names, sorted, and is empty when the directory is missing", async () => {
    writePlan("b.json");
    writePlan("a.json");
    writePlan(".hidden.json");
    writePlan("notes.txt");
    expect((await listPlans(cfg)).map((p) => p.file)).toEqual(["a.json", "b.json"]);
    expect(await listPlans({ ...cfg, plansDir: join(base, "nope") })).toEqual([]);
  });
});

describe("startRun", () => {
  it("refuses an unknown plan, a plan that does not validate, and a wrong typed confirmation", async () => {
    expect(await startRun(cfg, "nope.json", "q-demo")).toEqual({ ok: false, status: 404, error: "Unknown plan." });
    writePlan("bad.json");
    plans["bad.json"] = { code: 0, out: JSON.stringify({ ok: false, error: "PlanError: no issues" }) };
    expect(await startRun(cfg, "bad.json", "q-demo")).toEqual({ ok: false, status: 422, error: "The plan does not validate: PlanError: no issues" });
    writePlan("good.json");
    for (const wrong of ["", "q-dem", "Q-DEMO", "q-demo "]) expect(await startRun(cfg, "good.json", wrong)).toEqual({ ok: false, status: 400, error: "Confirmation does not match the plan's queue id." });
    expect(h.spawns).toHaveLength(0);
  });
  it("refuses a real-provider plan whose key file is missing or readable by others", async () => {
    writePlan("g.json");
    plans["g.json"] = { code: 0, out: JSON.stringify(summary({ provider: { mode: "gemini", model: "m", key: { present: false, owner_only: false } } })) };
    expect(await startRun(cfg, "g.json", "q-demo")).toMatchObject({ ok: false, status: 422, error: expect.stringMatching(/key file is missing/) });
    plans["g.json"] = { code: 0, out: JSON.stringify(summary({ provider: { mode: "openrouter", model: "m", key: { present: true, owner_only: false } } })) };
    expect(await startRun(cfg, "g.json", "q-demo")).toMatchObject({ ok: false, status: 422, error: expect.stringMatching(/owner-only \(chmod 600\)/) });
    plans["g.json"] = { code: 0, out: JSON.stringify(summary({ provider: { mode: "gemini", model: "m", key: null } })) };
    expect(await startRun(cfg, "g.json", "q-demo")).toMatchObject({ ok: false, status: 422 });
    expect(h.spawns).toHaveLength(0);
  });
  it("records the launch, starts the backend's own night-shift run with a fixed argv, and reports driver_started", async () => {
    const body = '{"v":1,"queue_id":"q-demo"}';
    const p = writePlan("good.json", body);
    process.env.NOXX_TEST_SECRET = "must-not-leak";
    try {
      const r = await startRun(cfg, "good.json", "q-demo");
      expect(r).toMatchObject({ ok: true, message: expect.stringMatching(/driver_started/) });
      const run = (r as { run: string }).run;
      expect(run).toMatch(/^q-demo-\d{8}-\d{6}z$/);
      const rec = JSON.parse(readFileSync(join(runsDir, ".noxx-ui", `${run}.json`), "utf8"));
      expect(rec).toMatchObject({ v: 1, plan: "good.json", plan_sha256: sha(body), by: "alice" });
      const s = h.spawns[0]!;
      expect(s.file).toBe(cfg.python);
      expect(s.args).toEqual(["-I", "-B", "-c", expect.any(String), join(home, "src"), "night-shift", "run", "--plan", p, "--state-dir", join(runsDir, run)]);
      expect(s.opts.detached).toBe(true);
      expect(Object.values(s.opts.env!)).not.toContain("must-not-leak");
      expect(existsSync(join(runsDir, ".noxx-ui", `${run}.console.log`))).toBe(true);
    } finally {
      delete process.env.NOXX_TEST_SECRET;
    }
  });
  it("refuses a second concurrent run of the same plan", async () => {
    writePlan("good.json");
    runState("q-demo-earlier", [{ t: 1, ts: "x", event: "driver_started", pid: process.pid }]);
    launchedHere("q-demo-earlier", "good.json", "x");
    expect(await startRun(cfg, "good.json", "q-demo")).toEqual({ ok: false, status: 409, error: "A run of this plan is already executing (q-demo-earlier)." });
    // once that driver has finished, a new run is allowed
    runState("q-demo-earlier", [{ t: 1, ts: "x", event: "driver_started", pid: process.pid }, { t: 2, ts: "x", event: "driver_finished" }]);
    expect((await startRun(cfg, "good.json", "q-demo")).ok).toBe(true);
  });
  it("relays the backend's own refusal: exit 3 is a conflict, anything else unprocessable, paths scrubbed", async () => {
    writePlan("good.json");
    h.driver = { mode: "refuse", exit: 3, line: `night-shift: ${runsDir}/x is locked by another driver` };
    expect(await startRun(cfg, "good.json", "q-demo")).toEqual({ ok: false, status: 409, error: "$RUNS/x is locked by another driver" });
    await new Promise((r) => setTimeout(r, 1100)); // run ids are per second
    h.driver = { mode: "refuse", exit: 2, line: "" };
    expect(await startRun(cfg, "good.json", "q-demo")).toEqual({ ok: false, status: 422, error: "the driver exited with status 2" });
  });
});

describe("resumeRun", () => {
  it("only resumes a run launched here, with the identical plan, whose driver is not running", async () => {
    expect(await resumeRun(cfg, "../runs")).toEqual({ ok: false, status: 404, error: "Unknown run." });
    expect(await resumeRun(cfg, "missing")).toEqual({ ok: false, status: 404, error: "Unknown run." });
    runState("r1", [{ t: 1, ts: "x", event: "driver_started", pid: DEAD_PID }]);
    expect(await resumeRun(cfg, "r1")).toMatchObject({ ok: false, status: 409, error: expect.stringMatching(/not started from this workspace/) });
    launchedHere("r1", "gone.json", "x");
    expect(await resumeRun(cfg, "r1")).toEqual({ ok: false, status: 409, error: "The plan file gone.json is no longer in the plans directory." });
    writePlan("p.json", "edited");
    launchedHere("r1", "p.json", sha("original"));
    expect(await resumeRun(cfg, "r1")).toMatchObject({ ok: false, status: 409, error: expect.stringMatching(/changed since this run started/) });
    writePlan("p.json", "original");
    runState("r1", [{ t: 1, ts: "x", event: "driver_started", pid: process.pid }]);
    expect(await resumeRun(cfg, "r1")).toEqual({ ok: false, status: 409, error: "The driver is already running." });
    expect(h.spawns).toHaveLength(0);
    runState("r1", [{ t: 1, ts: "x", event: "driver_started", pid: DEAD_PID }]);
    expect(await resumeRun(cfg, "r1")).toMatchObject({ ok: true, run: "r1" });
    expect(h.spawns[0]!.args.slice(-4)).toEqual(["--plan", join(plansDir, "p.json"), "--state-dir", join(runsDir, "r1")]);
  });
  it("refuses a launch note that names a non-plan file", async () => {
    runState("r2");
    launchedHere("r2", "../../etc/passwd", "x");
    expect(await resumeRun(cfg, "r2")).toMatchObject({ ok: false, status: 409, error: expect.stringMatching(/not started from this workspace/) });
  });
  it("refuses a run directory that is a symlink", async () => {
    mkdirSync(join(base, "elsewhere"));
    symlinkSync(join(base, "elsewhere"), join(runsDir, "linked"));
    expect(await resumeRun(cfg, "linked")).toEqual({ ok: false, status: 404, error: "Unknown run." });
  });
});

describe("cancel, authorize-replay and report", () => {
  it("cancel validates the reason and passes operator and reason as separate arguments", async () => {
    expect(await cancelRun(cfg, "missing", "valid reason")).toEqual({ ok: false, status: 404, error: "Unknown run." });
    const d = runState("r1");
    for (const bad of ["ab", "two\nlines", "x".repeat(201)]) expect(await cancelRun(cfg, "r1", bad)).toEqual({ ok: false, status: 400, error: "Give a reason of 3 to 200 printable characters." });
    expect(h.calls).toHaveLength(0);
    expect(await cancelRun(cfg, "r1", "wrong plan; stop")).toMatchObject({ ok: true, run: "r1", message: expect.stringMatching(/Cancel requested/) });
    expect(h.calls[0]!.args.slice(5)).toEqual(["night-shift", "cancel", "--state-dir", d, "--by", "alice", "--reason", "wrong plan; stop"]);
    cli = () => ({ code: 2, err: `cannot write ${d}/cancel.json` });
    expect(await cancelRun(cfg, "r1", "again please")).toEqual({ ok: false, status: 500, error: "cannot write $RUNS/r1/cancel.json" });
    cli = () => ({ code: 2, err: "" });
    expect(await cancelRun(cfg, "r1", "again please")).toEqual({ ok: false, status: 500, error: "cancel failed" });
  });
  it("authorize-replay checks issue, attempt, reason and that the issue belongs to the run", async () => {
    expect(await authorizeReplay(cfg, "missing", 7, 1, "retry it")).toMatchObject({ status: 404, error: "Unknown run." });
    const d = runState("r1");
    for (const [i, a] of [[0, 1], [7, 0], [7, 101], [1.5, 1], [7, -1]]) expect(await authorizeReplay(cfg, "r1", i!, a!, "retry it")).toEqual({ ok: false, status: 400, error: "Invalid issue or attempt." });
    expect(await authorizeReplay(cfg, "r1", 7, 1, "no")).toMatchObject({ status: 400 });
    expect(await authorizeReplay(cfg, "r1", 7, 1, "retry it")).toEqual({ ok: false, status: 404, error: "Unknown issue for this run." });
    mkdirSync(join(d, "issues", "7"), { recursive: true });
    expect(await authorizeReplay(cfg, "r1", 7, 2, "retry it")).toEqual({ ok: true, run: "r1", message: "Replay of attempt 2 authorized and recorded. Resume the run to retry it." });
    expect(h.calls[0]!.args.slice(5)).toEqual(["night-shift", "authorize-replay", "--state-dir", d, "--issue", "7", "--attempt", "2", "--by", "alice", "--reason", "retry it"]);
    cli = () => ({ code: 3, err: "Traceback\nnight-shift: attempt 2 finished; nothing to replay" });
    expect(await authorizeReplay(cfg, "r1", 7, 2, "retry it")).toEqual({ ok: false, status: 409, error: "night-shift: attempt 2 finished; nothing to replay" });
  });
  it("report regeneration waits for the driver and relays failures", async () => {
    expect(await regenerateReport(cfg, "missing")).toMatchObject({ status: 404 });
    runState("r1", [{ t: 1, ts: "x", event: "driver_started", pid: process.pid }]);
    expect(await regenerateReport(cfg, "r1")).toMatchObject({ ok: false, status: 409, error: expect.stringMatching(/still executing/) });
    const d = runState("r1", [{ t: 1, ts: "x", event: "driver_started", pid: process.pid }, { t: 2, ts: "x", event: "driver_finished" }]);
    expect(await regenerateReport(cfg, "r1")).toMatchObject({ ok: true, message: expect.stringMatching(/regenerated/) });
    expect(h.calls.at(-1)!.args.slice(5)).toEqual(["night-shift", "report", "--state-dir", d]);
    cli = () => ({ code: 1, err: "" });
    expect(await regenerateReport(cfg, "r1")).toEqual({ ok: false, status: 500, error: "report failed" });
  });
});

describe("driverAlive and runControls", () => {
  it("reads the driver's last lifecycle event and checks the recorded pid", async () => {
    expect(await driverAlive(runState("none"))).toBe(false);
    expect(await driverAlive(runState("live", [{ event: "driver_started", pid: process.pid }]))).toBe(true);
    expect(await driverAlive(runState("dead", [{ event: "driver_started", pid: DEAD_PID }]))).toBe(false);
    expect(await driverAlive(runState("done", [{ event: "driver_started", pid: process.pid }, { event: "driver_finished" }]))).toBe(false);
    expect(await driverAlive(runState("nopid", [{ event: "driver_started" }]))).toBe(false);
    expect(await driverAlive(runState("restarted", [{ event: "driver_finished" }, { event: "driver_started", pid: process.pid }, { event: "omega_started" }]))).toBe(true);
  });
  it("renders controls only for known runs of an enabled workspace", async () => {
    expect(await runControls({ enabled: false, reason: "off" }, "r1")).toEqual({ enabled: false, running: false, launchedHere: false });
    expect(await runControls(cfg, "missing")).toEqual({ enabled: false, running: false, launchedHere: false });
    runState("r1", [{ event: "driver_started", pid: process.pid }]);
    expect(await runControls(cfg, "r1")).toEqual({ enabled: true, running: true, launchedHere: false });
    launchedHere("r1", "p.json", "x");
    expect(await runControls(cfg, "r1")).toEqual({ enabled: true, running: true, launchedHere: true });
  });
});

describe("readiness", () => {
  it("reports each local prerequisite from the filesystem only", async () => {
    process.env.NOXX_VM_DIR = vmDir;
    try {
      let checks = Object.fromEntries((await readiness(cfg)).map((c) => [c.id, c]));
      expect(Object.keys(checks)).toEqual(["platform", "python", "omega", "node", "git", "vmctl", "images", "runs", "plans", "gh"]);
      expect(checks["python"]).toMatchObject({ ok: false, detail: expect.stringMatching(/noxx-setup/), requiredFor: "all" });
      expect(checks["omega"]!.ok).toBe(false);
      expect(checks["vmctl"]).toMatchObject({ ok: false, requiredFor: "vm" });
      expect(checks["images"]).toMatchObject({ ok: false, detail: "No image pins found in the Noxx checkout." });
      expect(checks["runs"]).toMatchObject({ ok: true, detail: expect.stringMatching(/mode 700/) });
      expect(checks["plans"]!.ok).toBe(true);

      mkdirSync(join(home, ".venv", "bin"), { recursive: true });
      writeFileSync(cfg.python, "");
      for (const f of ["dist/workflow.js", "node_modules/.bin/omega"]) {
        mkdirSync(join(home, "omega", f, ".."), { recursive: true });
        writeFileSync(join(home, "omega", f), "");
      }
      mkdirSync(join(vmDir, "bin"), { recursive: true });
      writeFileSync(join(vmDir, "bin", "noxx-vmctl"), "");
      mkdirSync(join(home, "src", "noxx", "vm"), { recursive: true });
      writeFileSync(join(home, "src", "noxx", "vm", "pins.json"), JSON.stringify({ image: "guest-v3" }));
      writeFileSync(join(home, "src", "noxx", "vm", "pins-tirion.json"), JSON.stringify({ image: "../../etc" }));
      mkdirSync(join(vmDir, "images", "guest-v2"), { recursive: true });
      chmodSync(runsDir, 0o755);
      rmSync(plansDir, { recursive: true });
      checks = Object.fromEntries((await readiness(cfg)).map((c) => [c.id, c]));
      expect(checks["python"]).toMatchObject({ ok: true, detail: expect.stringMatching(/Virtualenv Python found/) });
      expect(checks["omega"]!.ok).toBe(true);
      expect(checks["vmctl"]!.ok).toBe(true);
      expect(checks["images"]).toMatchObject({ ok: false, detail: "Pinned: guest-v3. Present: guest-v2. Run scripts/noxx-setup --vm." });
      expect(checks["runs"]).toMatchObject({ ok: false, detail: "mode 755; the backend requires 700." });
      expect(checks["plans"]).toMatchObject({ ok: false, detail: "NOXX_PLANS_DIR does not exist." });

      mkdirSync(join(vmDir, "images", "guest-v3"));
      rmSync(runsDir, { recursive: true });
      checks = Object.fromEntries((await readiness(cfg)).map((c) => [c.id, c]));
      expect(checks["images"]).toMatchObject({ ok: true, detail: "Pinned: guest-v3. Present: guest-v2, guest-v3." });
      expect(checks["runs"]).toMatchObject({ ok: true, detail: expect.stringMatching(/created on first launch/) });
    } finally {
      delete process.env.NOXX_VM_DIR;
    }
  });
});

describe("control API route", () => {
  const saved = { ...process.env };
  const post = async (action: string, body: unknown, headers: Record<string, string> = {}) => {
    const { POST } = await import("@/app/api/control/[action]/route");
    const req = new NextRequest(`http://127.0.0.1:4400/api/control/${action}`, {
      method: "POST",
      body: typeof body === "string" ? body : JSON.stringify(body),
      headers: { host: "127.0.0.1:4400", origin: "http://127.0.0.1:4400", "content-type": "application/json", "x-noxx-control": controlToken(), ...headers },
    });
    const res = await POST(req, { params: Promise.resolve({ action }) });
    return { status: res.status, body: (await res.json()) as { ok: boolean; error?: string } };
  };
  const enable = () => Object.assign(process.env, env, { NOXX_WORKSPACE_DIR: join(base, "ws") });
  const restore = () => {
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  };

  it("is refused entirely while execution control is off or on a public deployment", async () => {
    restore();
    expect(await post("start", { plan: "p.json", confirm: "q" })).toEqual({ status: 403, body: { ok: false, error: expect.stringMatching(/NOXX_CONTROL=1/) } });
    enable();
    process.env.NOXX_PUBLIC = "1";
    try {
      expect(await post("start", { plan: "p.json", confirm: "q" })).toEqual({ status: 403, body: { ok: false, error: expect.stringMatching(/public, read-only/) } });
    } finally {
      restore();
    }
  });
  it("refuses bad requests before any action runs", async () => {
    enable();
    try {
      expect(await post("start", {}, { "x-noxx-control": "forged" })).toEqual({ status: 403, body: { ok: false, error: "missing or invalid control token" } });
      expect(await post("start", {}, { host: "evil.example:4400", origin: "http://evil.example:4400" })).toMatchObject({ status: 403 });
      expect(await post("shell", { cmd: "id" })).toEqual({ status: 404, body: { ok: false, error: "unknown action" } });
      expect(await post("cancel", JSON.stringify({ run: "r1", reason: "x".repeat(5000) }))).toEqual({ status: 413, body: { ok: false, error: "request too large" } });
      expect(await post("cancel", "{not json")).toEqual({ status: 400, body: { ok: false, error: "invalid JSON" } });
      expect(await post("cancel", { run: "../x", reason: "ok reason" })).toEqual({ status: 400, body: { ok: false, error: "invalid request: run" } });
      expect(await post("start", { plan: "p.json", confirm: "q", path: "/etc" })).toMatchObject({ status: 400, body: { error: expect.stringMatching(/^invalid request/) } });
      expect(await post("authorize", { run: "r1", issue: 7, attempt: 101, reason: "ok reason" })).toEqual({ status: 400, body: { ok: false, error: "invalid request: attempt" } });
      expect(h.calls).toHaveLength(0);
      expect(h.spawns).toHaveLength(0);
    } finally {
      restore();
    }
  });
  it("dispatches valid actions and returns their status", async () => {
    enable();
    try {
      expect(await post("start", { plan: "nope.json", confirm: "q" })).toEqual({ status: 404, body: { ok: false, error: "Unknown plan." } });
      expect(await post("resume", { run: "missing" })).toEqual({ status: 404, body: { ok: false, error: "Unknown run." } });
      runState("r1");
      expect(await post("cancel", { run: "r1", reason: "stop please" })).toMatchObject({ status: 200, body: { ok: true, run: "r1" } });
      expect(await post("authorize", { run: "r1", issue: 7, attempt: 1, reason: "retry it" })).toEqual({ status: 404, body: { ok: false, error: "Unknown issue for this run." } });
      expect(await post("report", { run: "r1" })).toMatchObject({ status: 200, body: { ok: true } });
      expect(await post("compose", { repo: "acme/widgets", mode: "watch", issues: [], label: "noxx", hours: 6, provider: "disabled", maxRequests: 5, attempts: 1, repairMinutes: 20 })).toEqual({ status: 404, body: { ok: false, error: "Connect the repository first." } });
      expect(await post("compose", { repo: "acme/widgets", mode: "watch", issues: [], hours: 13, provider: "disabled", maxRequests: 5, attempts: 1, repairMinutes: 20 })).toEqual({ status: 400, body: { ok: false, error: "invalid request: hours" } });
    } finally {
      restore();
    }
  });
  it("answers GET with 405", async () => {
    const { GET } = await import("@/app/api/control/[action]/route");
    expect(GET().status).toBe(405);
  });
});
