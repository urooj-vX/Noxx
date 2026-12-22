// @vitest-environment jsdom
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { MorningBrief, briefExplanation, briefHeadline } from "@/components/brief/brief";
import { BriefViewer } from "@/components/brief/actions";
import { demoRun } from "./setup";

const section = (title: string) => screen.getByText(title).closest("section")!;
const masthead = () => screen.getByRole("article", { name: "The Morning Brief" }).querySelector("header")!;
const metaValue = (label: string) => within(masthead()).getByText(label).nextElementSibling!.textContent;
const reliability = (label: string) => within(section("How execution behaved")).getByText(label).nextElementSibling!.textContent;

describe("MorningBrief from recorded runs", () => {
  it("gate-ok run: states the outcome and that the fix came from a fixture, never from a model", async () => {
    const run = await demoRun("inventory-fixed-gate-ok");
    render(<MorningBrief run={run} />);
    expect(screen.getByText("One defect reproduced. One verified fix.")).toBeTruthy();
    // The inference classification is printed in the masthead and the provenance footer.
    expect(screen.getAllByText("Fixture-driven · no model inference")).toHaveLength(2);
    expect(screen.queryByText("Real model inference")).toBeNull();
    expect(within(masthead()).getByText("Recorded run · exported evidence")).toBeTruthy();
    expect(metaValue("Run state")).toBe("Run finished");
    expect(metaValue("Idle")).toBe("n/a (queue)");
    const ledger = within(section("What was verified")).getByRole("table");
    const row = within(ledger).getByText("Items exactly at the restock threshold are not reported").closest("tr")!;
    expect(within(row).getByText("Reproduced")).toBeTruthy();
    expect(within(row).getByText(/^Candidate [0-9a-f]{7}$/)).toBeTruthy();
    expect(within(row).getByText("OK")).toBeTruthy();
    expect(within(row).getByText("Reproduced and fixed")).toBeTruthy();
    expect(within(section("What remains unresolved")).getByText("Nothing. Every admitted issue was reproduced and verified fixed.")).toBeTruthy();
    expect(within(section("What you need to do")).getByText("Nothing is waiting on you.")).toBeTruthy();
    // A fixture run's request count is labelled as simulated.
    expect(within(section("How execution behaved")).getByText("Provider requests (simulated)")).toBeTruthy();
    expect(reliability("Driver restarts")).toBe("0");
  });

  it("real GitHub issue with no provider: no inference performed, repair not attempted, provider action listed", async () => {
    const run = await demoRun("semver-161-real-issue");
    render(<MorningBrief run={run} />);
    expect(screen.getAllByText("No inference performed")).toHaveLength(2);
    expect(screen.getByText("One defect reproduced. No verified fix.")).toBeTruthy();
    expect(metaValue("Repository")).toBe("rbarrois/python-semanticversion");
    const row = within(section("What was verified")).getByRole("table").querySelector("tbody tr")!;
    expect(within(row as HTMLElement).getByText("Not attempted")).toBeTruthy();
    expect(within(row as HTMLElement).getByText("Reproduced only")).toBeTruthy();
    expect(within(section("What remains unresolved")).getByText("Defect reproduced. Repair not attempted.")).toBeTruthy();
    expect(within(section("What remains unresolved")).getByText(/No AI model is configured, so it did not attempt a repair/)).toBeTruthy();
    const todo = within(section("What you need to do"));
    expect(todo.getByText("Configure an AI provider for #161")).toBeTruthy();
    // No provider was configured, so no request was sent against the budget.
    expect(reliability("Provider requests")).toBe("0 of 20");
    expect(reliability("Inference cost (provider-reported)")).toBe("not reported");
    expect(within(section("How execution behaved")).queryByText("Provider requests (simulated)")).toBeNull();
  });

  it("crash-recovery run: counts the crash, the restarts and the incomplete gate, and claims no fix", async () => {
    const run = await demoRun("inventory-crash-recovery");
    render(<MorningBrief run={run} />);
    expect(screen.getByText("One defect reproduced. No verified fix.")).toBeTruthy();
    expect(reliability("Interruptions")).toBe("1");
    expect(reliability("Driver restarts")).toBe("2 (1 crash, 1 operator)");
    expect(Number(reliability("Recovery events"))).toBeGreaterThan(0);
    const row = within(section("What was verified")).getByRole("table").querySelector("tbody tr") as HTMLElement;
    expect(within(row).getByText("Incomplete")).toBeTruthy();
    expect(within(row).queryByText("Reproduced and fixed")).toBeNull();
    const strip = screen.getByRole("figure", { name: "Execution timeline" });
    expect(within(strip).getByText("interrupted")).toBeTruthy();
    expect(within(strip).getByText("restart")).toBeTruthy();
    expect(within(strip).getByText("retry approved")).toBeTruthy();
  });

  it("watch run: labels the session, lists not-admitted items as information and the replay approval as an action", async () => {
    const run = await demoRun("inventory-watch-mode");
    render(<MorningBrief run={run} />);
    expect(metaValue("Run state")).toBe("Watch session finished");
    expect(within(section("What was verified")).getByText("2 further items found but not admitted; see section 03.")).toBeTruthy();
    const row = within(section("What was verified")).getByRole("table").querySelector("tbody tr") as HTMLElement;
    expect(within(row).getByText("Attempt 1 interrupted")).toBeTruthy();
    expect(within(section("What remains unresolved")).getByText("(no action needed)")).toBeTruthy();
    expect(within(section("What you need to do")).getAllByRole("listitem")).toHaveLength(2);
  });

  it("headline and explanation for runs with no admitted issue", async () => {
    const watch = await demoRun("inventory-watch-mode");
    const empty = { ...watch, issues: [], attention: [] };
    expect(briefHeadline(empty)).toBe("No issue was admitted.");
    expect(briefHeadline({ ...empty, status: "running" })).toBe("Still running. No issue admitted yet.");
    expect(briefExplanation(empty)).toBe("Noxx found 2 items, none of which could be admitted.");
    expect(briefExplanation({ ...empty, notEligible: [] })).toBe("Nothing was recorded for this run.");
    render(<MorningBrief run={empty} />);
    expect(screen.getByText("No issue was admitted, so nothing was verified.")).toBeTruthy();
  });

  it("an issue whose sealed record failed verification is reported as excluded, with no outcome claimed", async () => {
    const run = await demoRun("inventory-fixed-gate-ok");
    const issue = { ...run.issues[0]!, excludedRecords: ["stages/verify.json"] };
    const tampered = { ...run, issues: [issue] };
    expect(briefHeadline(tampered)).toBe("Evidence failed integrity checks. No outcome claimed.");
    render(<MorningBrief run={tampered} />);
    const row = within(section("What was verified")).getByRole("table").querySelector("tbody tr") as HTMLElement;
    expect(within(row).getByText("No claim")).toBeTruthy();
    expect(within(section("What was verified")).getByText(/stages\/verify\.json failed integrity checks/)).toBeTruthy();
  });

  it("several issues: plural headline and a multi-issue explanation", async () => {
    const run = await demoRun("inventory-fixed-gate-ok");
    const i = run.issues[0]!;
    const two = { ...run, issues: [i, { ...i, id: 8 }] };
    expect(briefHeadline(two)).toBe("Two defects reproduced. Two verified fixes.");
    expect(briefExplanation(two)).toBe("2 of 2 issues reached an outcome. Nothing needs you.");
  });
});

describe("BriefViewer toolbar", () => {
  const props = { summary: "One defect reproduced.", proofHref: "/demo/r/x/proof", mdHref: "/api/report.md", jsonHref: "/api/report.json", issueLinks: [{ id: 7, href: "/demo/r/x/issues/7" }] };

  it("offers the backend report downloads, evidence and issue links", () => {
    render(<BriefViewer {...props}><p>paper</p></BriefViewer>);
    expect(screen.getByText("paper")).toBeTruthy();
    expect(screen.getByRole("link", { name: /morning-report\.md/ }).getAttribute("href")).toBe("/api/report.md");
    expect(screen.getByRole("link", { name: /\.json/ }).getAttribute("href")).toBe("/api/report.json");
    expect(screen.getByRole("link", { name: /View complete evidence/ }).getAttribute("href")).toBe("/demo/r/x/proof");
    expect(screen.getByRole("link", { name: "Open issue 7" }).getAttribute("href")).toBe("/demo/r/x/issues/7");
  });

  it("says when the backend has written no report yet", () => {
    render(<BriefViewer {...props} mdHref={null} jsonHref={null} proofHref={null}><p>paper</p></BriefViewer>);
    expect(screen.getByText("No backend report yet")).toBeTruthy();
    expect(screen.queryByRole("link", { name: /\.json/ })).toBeNull();
    expect(screen.queryByRole("link", { name: /View complete evidence/ })).toBeNull();
  });

  it("zooms in steps, returns to 100% and back to fit, and disables zoom-in at the maximum", () => {
    render(<BriefViewer {...props}><p>paper</p></BriefViewer>);
    const zoom = within(screen.getByRole("group", { name: "Zoom" }));
    fireEvent.click(zoom.getByRole("button", { name: "100%" }));
    expect(zoom.getByText("100%", { selector: "span" })).toBeTruthy();
    fireEvent.click(zoom.getByRole("button", { name: "Zoom in" }));
    expect(zoom.getByText("115%")).toBeTruthy();
    fireEvent.click(zoom.getByRole("button", { name: "Zoom out" }));
    fireEvent.click(zoom.getByRole("button", { name: "Zoom out" }));
    expect(zoom.getByText("90%")).toBeTruthy();
    for (let k = 0; k < 6; k++) fireEvent.click(zoom.getByRole("button", { name: "Zoom in" }));
    expect(zoom.getByText("150%")).toBeTruthy();
    expect((zoom.getByRole("button", { name: "Zoom in" }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(zoom.getByRole("button", { name: /Fit/ }));
    expect(zoom.getByRole("button", { name: /Fit/ }).getAttribute("aria-pressed")).toBe("true");
  });

  it("copies the summary to the clipboard and prints on request", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    const print = vi.spyOn(window, "print").mockImplementation(() => {});
    render(<BriefViewer {...props}><p>paper</p></BriefViewer>);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Copy summary/ }));
    });
    expect(writeText).toHaveBeenCalledWith("One defect reproduced.");
    expect(screen.getByRole("button", { name: /Copied/ })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Print \/ Save as PDF/ }));
    expect(print).toHaveBeenCalledOnce();
    print.mockRestore();
  });
});
