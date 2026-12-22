import { describe, expect, it } from "vitest";
import { listRuns, loadRun, loadCandidateFiles } from "@/lib/server/runs";

describe("recorded evidence → view model", () => {
  it("discovers the five recorded runs; only the six-hour run carries real model inference", async () => {
    const runs = await listRuns("demo");
    expect(runs.map((r) => r.id).sort()).toEqual(["inventory-crash-recovery", "inventory-fixed-gate-ok", "inventory-watch-mode", "semver-161-real-issue", "semver-real-repair"]);
    expect(runs.filter((r) => r.inference === "real").map((r) => r.id)).toEqual(["semver-real-repair"]);
  });

  it("real six-hour run: fixed and verified, and its one scrubbed record is redacted, not failed", async () => {
    const run = (await loadRun("demo", "semver-real-repair"))!;
    expect(run.status).toBe("completed");
    expect(run.repo.label).toBe("urooj-vX/python-semanticversion");
    expect(run.issues[0]!.productOutcome).toBe("reproduced and fixed");
    expect(run.issues[0]!.excludedRecords).toEqual([]);
    expect(run.integrity.problems).toEqual([]);
    expect(run.integrity.redacted).toEqual(["queue.d/1.json"]);
  });

  it("gate-ok run: every proof item verified, all seals verify", async () => {
    const run = (await loadRun("demo", "inventory-fixed-gate-ok"))!;
    expect(run.status).toBe("completed");
    expect(run.inference).toBe("fixture");
    const i = run.issues[0]!;
    expect(i.productOutcome).toBe("reproduced and fixed");
    expect(i.stages.map((s) => s.status)).toEqual(["completed", "completed", "completed", "completed"]);
    expect(i.stages.every((s) => s.checkpoint?.seal === "verified" && s.checkpoint.chainOk)).toBe(true);
    expect(i.proof.map((p) => p.state)).toEqual(Array(8).fill("verified"));
    expect(i.sonar?.status).toBe("OK");
    expect(run.integrity.problems).toEqual([]);
    expect(run.attention).toEqual([]);
  });

  it("crash-recovery run: restarts counted, checkpoints reused, gate incomplete is not success", async () => {
    const run = (await loadRun("demo", "inventory-crash-recovery"))!;
    expect(run.driver.starts).toBe(3);
    expect(run.driver.crashRecoveries).toBe(1);
    expect(run.driver.operatorRestarts).toBe(1);
    const i = run.issues[0]!;
    expect(i.productOutcome).toBe("reproduced only");
    expect(i.attempts.map((a) => a.status)).toEqual(["interrupted", "completed"]);
    expect(i.attempts[0]!.replayAuthorized?.by).toBeTruthy();
    expect(i.stages.find((s) => s.name === "reproduce")!.reusedAfterRestart).toBe(true);
    expect(i.proof.find((p) => p.key === "sonar")!.state).toBe("incomplete");
    expect(run.attention.some((a) => a.id === "sonar-7" && a.actionable)).toBe(true);
    expect(run.timeline.some((t) => t.kind === "omega_continue")).toBe(true);
  });

  it("watch run: repair interrupted and blocked, ineligible items listed, idle measured", async () => {
    const run = (await loadRun("demo", "inventory-watch-mode"))!;
    expect(run.mode).toBe("watch");
    expect(run.durations.idleS).toBeCloseTo(217.6, 1);
    const i = run.issues[0]!;
    expect(i.disposition).toBe("blocked");
    expect(i.stages.find((s) => s.name === "repair")!.status).toBe("interrupted");
    expect(i.stages.find((s) => s.name === "verify")!.status).toBe("skipped");
    expect(run.notEligible.map((n) => n.id).sort()).toEqual([90, 91]);
    expect(run.attention[0]!.id).toBe("replay-7");
    expect(run.attention.find((a) => a.id === "ne-91")!.actionable).toBe(true);
    expect(run.attention.find((a) => a.id === "ne-90")!.actionable).toBe(false);
    expect(run.integrity.redacted.sort()).toEqual(["queue.d/7.json", "watch.json"]);
  });

  it("real GitHub issue: reproduced only, repair blocked by missing provider, no inference", async () => {
    const run = (await loadRun("demo", "semver-161-real-issue"))!;
    expect(run.repo).toEqual({ label: "rbarrois/python-semanticversion", kind: "github", url: "https://github.com/rbarrois/python-semanticversion" });
    const i = run.issues[0]!;
    expect(i.isGithub).toBe(true);
    expect(i.inference).toBe("none");
    expect(i.stages.map((s) => s.status)).toEqual(["completed", "completed", "blocked", "skipped"]);
    expect(i.proof.filter((p) => p.state === "verified").map((p) => p.key)).toEqual(["reproduced", "locked"]);
    expect(run.attention.some((a) => a.id === "provider-161")).toBe(true);
  });

  it("candidate files are verified against the sealed repair record", async () => {
    const c = (await loadCandidateFiles("demo", "inventory-fixed-gate-ok", 7))!;
    expect(c.files).toHaveLength(1);
    expect(c.files[0]!.before.verified && c.files[0]!.after.verified).toBe(true);
    expect(c.files[0]!.after.text).toContain("<=");
  });

  it("nothing in any view model carries a local path", async () => {
    for (const r of await listRuns("demo")) {
      const text = JSON.stringify(await loadRun("demo", r.id));
      expect(text).not.toMatch(/\/(Users|private|var\/folders)\//);
    }
  });
});
