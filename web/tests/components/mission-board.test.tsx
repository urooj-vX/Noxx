// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { demoRun } from "./setup";

const search = { value: new URLSearchParams() };
vi.mock("next/navigation", () => ({ useSearchParams: () => search.value }));

const { MissionBoard, RunContext, focusStage } = await import("@/components/mission/board");

beforeEach(() => {
  search.value = new URLSearchParams();
  window.history.replaceState(null, "", "/demo/r/x");
});

const lane = () => screen.getByRole("region", { name: "Execution" });
const stageButton = (name: RegExp) => within(lane()).getByRole("button", { name });

describe("MissionBoard on recorded runs", () => {
  it("gate-ok run: every stage completed, outcome 'Reproduced and fixed', fixture repair labelled not AI-generated", async () => {
    const run = await demoRun("inventory-fixed-gate-ok");
    render(<MissionBoard run={run} />);
    expect(within(lane()).getByText("Items exactly at the restock threshold are not reported")).toBeTruthy();
    for (const st of ["Triage", "Reproduce", "Repair", "Verify"]) expect(stageButton(new RegExp(`^${st}: Completed\\.`))).toBeTruthy();
    expect(within(lane()).getByText("Reproduced and fixed")).toBeTruthy();
    expect(within(lane()).getByText("Fixture repair · not AI-generated")).toBeTruthy();
    expect(within(lane()).queryByText("Model-driven repair")).toBeNull();
    expect(within(lane()).getByText("8/8")).toBeTruthy();
    expect(within(lane()).getAllByLabelText("Seal verified")).toHaveLength(4);
  });

  it("selecting a stage opens its sealed evidence and records it in the URL; selecting again closes it", async () => {
    const run = await demoRun("inventory-fixed-gate-ok");
    render(<MissionBoard run={run} />);
    // With nothing running or stopped, the last stage with a checkpoint is focused first.
    expect(screen.getByRole("region", { name: "Verify evidence for issue 7" })).toBeTruthy();
    fireEvent.click(stageButton(/^Repair:/));
    const insp = await screen.findByRole("region", { name: "Repair evidence for issue 7" });
    expect(within(insp).getByText("inventory/stock.py")).toBeTruthy();
    expect(within(insp).getByText("Recomputed and verified")).toBeTruthy();
    expect(within(insp).getByText("Intact")).toBeTruthy();
    expect(within(insp).getByText("Fixture repair · not AI-generated")).toBeTruthy();
    expect(within(insp).getByText("Source: issues/7/stages/repair.json")).toBeTruthy();
    const u = new URL(window.location.href);
    expect(u.searchParams.get("issue")).toBe("7");
    expect(u.searchParams.get("stage")).toBe("repair");
    expect(stageButton(/^Repair:/).getAttribute("aria-pressed")).toBe("true");

    fireEvent.click(stageButton(/^Repair:/));
    await waitFor(() => expect(screen.queryByRole("region", { name: /evidence for issue 7/ })).toBeNull());
    expect(new URL(window.location.href).searchParams.get("stage")).toBeNull();
  });

  it("opens the stage named in the URL and closes it with the close button", async () => {
    search.value = new URLSearchParams("issue=7&stage=reproduce");
    const run = await demoRun("inventory-fixed-gate-ok");
    render(<MissionBoard run={run} />);
    const insp = screen.getByRole("region", { name: "Reproduce evidence for issue 7" });
    expect(within(insp).getByText("assertion_failure")).toBeTruthy();
    expect(within(insp).getByText("Yes")).toBeTruthy();
    expect(within(insp).getByText("Baseline reproducer output")).toBeTruthy();
    fireEvent.click(within(insp).getByRole("button", { name: "Hide step evidence" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: /evidence for issue 7/ })).toBeNull());
  });

  it("crash-recovery run: interrupted attempt, operator-approved retry and restarts are shown honestly", async () => {
    const run = await demoRun("inventory-crash-recovery");
    render(<MissionBoard run={run} />);
    const l = lane();
    expect(within(l).getByText("Reproduced only")).toBeTruthy();
    expect(within(l).getByText("Repair attempt 1")).toBeTruthy();
    expect(within(l).getByText("interrupted")).toBeTruthy();
    expect(within(l).getByText(/retry approved by phase8-demo-operator/)).toBeTruthy();
    expect(within(l).getByText("Repair attempt 2")).toBeTruthy();
    expect(within(l).getByText(/Noxx restarted 2 times \(1 after a crash, 1 by an operator\)/)).toBeTruthy();
    expect(within(l).getByText(/resumed from saved checkpoints, not repeated/)).toBeTruthy();
    expect(within(l).getAllByText("Reused after restart").length).toBeGreaterThan(0);
  });

  it("watch run: interrupted repair is focused first and verify is skipped", async () => {
    const run = await demoRun("inventory-watch-mode");
    expect(focusStage(run)).toEqual({ issue: 7, stage: "repair" });
    render(<MissionBoard run={run} />);
    expect(stageButton(/^Repair: Interrupted\./)).toBeTruthy();
    expect(stageButton(/^Verify: Skipped\./)).toBeTruthy();
    const insp = screen.getByRole("region", { name: "Repair evidence for issue 7" });
    expect(within(insp).getByText("Attempt 1 ended 'interrupted'; replay needs operator authorization")).toBeTruthy();
    fireEvent.click(stageButton(/^Verify:/));
    expect(within(await screen.findByRole("region", { name: "Verify evidence for issue 7" })).getByText("No sealed record exists for this stage, so nothing is claimed about it.")).toBeTruthy();
  });

  it("real GitHub issue with no provider: repair blocked, no inference performed", async () => {
    const run = await demoRun("semver-161-real-issue");
    render(<MissionBoard run={run} />);
    expect(stageButton(/^Repair: Blocked\..*no inference provider is configured/)).toBeTruthy();
    expect(within(lane()).getByText("No inference performed")).toBeTruthy();
    expect(within(lane()).getByText("Reproduced only")).toBeTruthy();
  });

  it("says plainly when no issue was admitted", async () => {
    const run = { ...(await demoRun("inventory-watch-mode")), issues: [] };
    expect(focusStage(run)).toBeNull();
    render(<MissionBoard run={run} />);
    expect(screen.getByText("No issue has been admitted to this run; 2 item(s) were found but not admitted.")).toBeTruthy();
  });
});

describe("RunContext", () => {
  const field = (label: string) => screen.getByText(label).closest("div")!;

  it("lists provider, model, inference class and integrity for a fixture run", async () => {
    const run = await demoRun("inventory-fixed-gate-ok");
    render(<RunContext run={run} />);
    expect(within(field("Provider")).getByText("fixture")).toBeTruthy();
    expect(within(field("Provider")).getByText("z-ai/glm-5.3:free")).toBeTruthy();
    expect(within(field("Inference")).getByText("Fixture repair · not AI-generated")).toBeTruthy();
    expect(within(field("Mode")).getByText("Queue")).toBeTruthy();
    expect(within(field("Idle")).getByText("n/a (queue mode)")).toBeTruthy();
    expect(within(field("Integrity")).getByText("No problems found")).toBeTruthy();
    expect(within(field("Outcome")).getByText("Reproduced and fixed")).toBeTruthy();
  });

  it("names the watched label and the redacted records of the watch run", async () => {
    const run = await demoRun("inventory-watch-mode");
    render(<RunContext run={run} />);
    expect(within(field("Mode")).getByText(/^Watch/)).toBeTruthy();
    expect(within(field("Integrity")).getByText(/2 redacted in export/)).toBeTruthy();
  });
});
