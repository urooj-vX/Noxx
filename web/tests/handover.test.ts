import { describe, expect, it } from "vitest";
import { buildHandover, handoverMarkdown } from "@/lib/domain/handover";
import { loadRun } from "@/lib/server/runs";

const run = async (id: string) => (await loadRun("demo", id))!;

describe("engineering handover: every claim from the evidence", () => {
  it("the real six-hour run reads as one verified, real-model repair with its exact candidate", async () => {
    const h = buildHandover(await run("semver-real-repair"));
    expect(h.repo).toBe("urooj-vX/python-semanticversion");
    expect(h.inference).toBe("Real model inference");
    expect(h.recorded).toBe(true);
    expect(h.summary.headline).toBe("1 issue investigated. 1 verified repair.");
    expect(h.summary.next.title).toBe("Review candidate 4542d0b for #1");
    const fact = (l: string) => h.summary.facts.find((f) => f.label === l)?.value;
    expect(fact("Started")).toBe("2026-12-22 04:06:35 UTC");
    expect(fact("Verified repairs")).toBe("1");
    expect(fact("Model requests")).toBe("12 of 18");
    expect(fact("Inference cost")).toBe("$0.00 (reported by the provider)");
    const i = h.issues[0]!;
    expect(i.outcome).toEqual({ text: "Reproduced and fixed", tone: "ok" });
    expect(i.repair?.candidate).toBe("4542d0b2b5b92522170ce35df95b2885a7585a8f");
    expect(i.repair?.files).toEqual(["semantic_version/base.py"]);
    expect(i.repair?.model).toBe("gemini-helium");
    expect(i.reproduction.reproducer).toBe("tests/test_noxx_issue_161.py");
    expect(i.reproduction.result).toMatch(/^Failed on the original code as expected/);
    expect(i.checks.every((c) => c.result === "Passed")).toBe(true);
    expect(i.gate?.status).toBe("Passed, bound to this candidate");
    // Root cause is never presented as established by Noxx; the model's account is labelled as its own.
    expect(i.rootCause.established).toBe(false);
    expect(i.rootCause.note).toMatch(/not verified/);
    expect(i.rootCause.modelAccount).toMatch(/\[0-9\]/);
    expect(i.risks.join(" ")).toMatch(/0\.0% coverage on new code/);
  });

  it("separates active work from idle monitoring, and names what Noxx does not measure", async () => {
    const h = buildHandover(await run("semver-real-repair"));
    const op = (l: string) => h.operations.facts.find((f) => f.label === l)?.value;
    expect(op("Model requests")).toBe("12 of 18 budgeted");
    expect(op("Monitoring and idle")).toMatch(/^5 h 53 min/);
    expect(op("GitHub polls")).toBe("72 (0 failed, 0 rate-limited)");
    expect(op("Provider responses")).toBe("9 × HTTP 200, 2 × HTTP 503 (11 recorded)");
    expect(op("Resource usage")).toBe("Not measured by Noxx");
    expect(op("Provider quota")).toBe("Not recorded in the run's evidence");
    expect(op("Shutdown")).toMatch(/^Clean finish/);
  });

  it("a fixture repair is never described as an AI change", async () => {
    const h = buildHandover(await run("inventory-fixed-gate-ok"));
    expect(h.inference).toBe("Test fixture (no AI model)");
    expect(h.issues[0]!.risks.join(" ")).toMatch(/test fixture, not an AI model/);
    expect(handoverMarkdown(h)).toMatch(/a test fixture \(no AI model\)/);
  });

  it("an unfixed issue has no candidate and says why", async () => {
    const h = buildHandover(await run("semver-161-real-issue"));
    expect(h.summary.headline).toBe("1 issue investigated. No verified repair. 1 unresolved.");
    expect(h.issues[0]!.repair).toBeNull();
    expect(h.issues[0]!.repairNote).toMatch(/No model was configured/);
    expect(h.handover.ready).toEqual([]);
  });

  it("the Markdown export carries the same sections and figures", async () => {
    const md = handoverMarkdown(buildHandover(await run("semver-real-repair")));
    for (const s of ["## 1. Executive summary", "## 2. Issue-by-issue analysis", "## 3. Operational summary", "## 4. Human handover", "Candidate commit: `4542d0b2b5b92522170ce35df95b2885a7585a8f`", "(unverified)"]) expect(md).toContain(s);
    expect(md).not.toMatch(/\/Users\/|\/home\//);
  });
});
