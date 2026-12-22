import { describe, expect, it } from "vitest";
import { briefExplanation, briefHeadline } from "@/components/brief/brief";
import { attentionPlain, eligibilityPlain, GLOSSARY, issuePlain, proofSummary, runLifecycle } from "@/lib/domain/plain";
import { activityAt } from "@/lib/domain/replay-state";
import { loadRun } from "@/lib/server/runs";

const run = async (id: string) => (await loadRun("demo", id))!;

describe("plain-language layer: never overclaims", () => {
  it("a verified fix is the only case that says 'Fix verified', and a fixture is never called AI", async () => {
    const ok = issuePlain((await run("inventory-fixed-gate-ok")).issues[0]!);
    expect(ok.kind).toBe("verified");
    expect(ok.headline).toBe("Defect reproduced. Fix verified.");
    expect(ok.explanation).toMatch(/test fixture, not an AI model/);

    for (const id of ["inventory-watch-mode", "semver-161-real-issue"]) {
      const p = issuePlain((await run(id)).issues[0]!);
      expect(p.headline).not.toMatch(/fix verified/i);
      expect(p.kind).not.toBe("verified");
    }
  });

  it("reproduced only is partial or interrupted, never verified", async () => {
    const watch = issuePlain((await run("inventory-watch-mode")).issues[0]!);
    expect(watch.headline).toBe("Defect reproduced. Repair interrupted.");
    expect(watch.kind).toBe("interrupted");
    const semver = issuePlain((await run("semver-161-real-issue")).issues[0]!);
    expect(semver.headline).toBe("Defect reproduced. Repair not attempted.");
    expect(semver.kind).toBe("partial");
  });

  it("a finished run is labelled as finished, not as fixed", async () => {
    const watch = await run("inventory-watch-mode");
    const l = runLifecycle(watch.status, watch.mode);
    expect(l.kind).toBe("finished");
    expect(l.text).toBe("Watch session finished");
    expect(l.text).not.toMatch(/fix|success|verified/i);
  });

  it("unevaluated proof steps are not described affirmatively", async () => {
    const i = (await run("semver-161-real-issue")).issues[0]!;
    for (const p of i.proof.filter((x) => x.state === "not_evaluated")) {
      expect(p.detail).toMatch(/^(Not run|Not checked yet|Not evaluated|Not established|No )/);
    }
    expect(proofSummary(i.proof)).toBe("2 of 8 steps verified, 6 not yet established.");
  });

  it("the hash glossary does not claim cryptographic proof of authorship", () => {
    expect(GLOSSARY.sealed).toMatch(/not a signature/);
    expect(GLOSSARY.sealed).not.toMatch(/proves? (that )?(the )?(author|authentic)/i);
  });

  it("attention items keep the exact backend reason available", async () => {
    const watch = await run("inventory-watch-mode");
    const replay = watch.attention.find((a) => a.id.startsWith("replay"))!;
    const p = attentionPlain(replay);
    expect(p.title).toBe("Approve a retry for #7");
    expect(p.informational).toBe(false);
    expect(p.technical).toBe(replay.detail);
  });
});

describe("admission reasons", () => {
  it("covers every reason the backend writes and keeps unknown text verbatim", () => {
    expect(eligibilityPlain("needs a reproducer harness (none supplied at harness_dir)").body).toBe("Noxx needs a test that reproduces this issue before it can attempt a repair.");
    expect(eligibilityPlain("pull request, not an issue").title).toBe("Pull request, not an issue");
    expect(eligibilityPlain("label 'noxx' missing").body).toMatch(/labelled "noxx"/);
    expect(eligibilityPlain("state 'closed'").title).toBe("Issue is not open");
    expect(eligibilityPlain("malformed listing entry").title).toBe("Unreadable feed entry");
    expect(eligibilityPlain("something new").body).toBe("Noxx recorded this reason: something new");
  });
});

describe("replay activity", () => {
  it("never shows a finished, stopped or down driver as working", () => {
    for (const d of ["finished", "interrupted", "down (no events)", "not started"] as const) {
      expect(activityAt(d, false, null).active).toBe(false);
      expect(activityAt(d, false, 7).active).toBe(false);
    }
    expect(activityAt("running", false, 7).label).toBe("Repairing #7");
    expect(activityAt("running", true, null)).toEqual({ label: "Waiting for an eligible issue", active: false });
  });
});

describe("Morning Brief headline", () => {
  it("is deterministic and distinguishes reproduced from fixed", async () => {
    expect(briefHeadline(await run("inventory-fixed-gate-ok"))).toBe("One defect reproduced. One verified fix.");
    expect(briefHeadline(await run("inventory-crash-recovery"))).toMatch(/^One defect reproduced\./);
    expect(briefHeadline(await run("inventory-watch-mode"))).toBe("One defect reproduced. No verified fix.");
    expect(briefHeadline(await run("semver-161-real-issue"))).toBe("One defect reproduced. No verified fix.");
    expect(briefExplanation(await run("semver-161-real-issue"))).toMatch(/No AI model is configured/);
  });
});
