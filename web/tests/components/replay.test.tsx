// @vitest-environment jsdom
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Replay } from "@/components/replay/replay";
import { demoRun } from "./setup";

const event = () => within(screen.getByRole("region", { name: "Selected event" }));
const state = () => within(screen.getByRole("region", { name: "State at this moment" }));
const scrub = () => screen.getByRole("slider") as HTMLInputElement;
const position = () => screen.getByText(/^\d+ \/ \d+$/).textContent;
const stageCell = (stage: string) => state().getByText(stage).parentElement!.textContent;

afterEach(() => vi.useRealTimers());

describe("Execution Replay of recorded runs", () => {
  it("opens at the end of the recording and steps back through events in recorded order", async () => {
    const run = await demoRun("inventory-fixed-gate-ok");
    const n = run.timeline.length;
    render(<Replay run={run} />);
    expect(screen.getByText("END OF RECORDING")).toBeTruthy();
    expect(position()).toBe(`${n} / ${n}`);
    expect(event().getByText(run.timeline[n - 1]!.title)).toBeTruthy();
    expect(state().getByText("Final recorded state")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Go to first event" }));
    expect(position()).toBe(`1 / ${n}`);
    expect(screen.getByText("HISTORICAL")).toBeTruthy();
    const seen: string[] = [];
    for (let k = 0; k < n; k++) {
      seen.push(event().getByText(run.timeline[k]!.title, { selector: "p" }).textContent!);
      expect(event().getByText(`backend event: ${run.timeline[k]!.kind}`)).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "Next event" }));
    }
    expect(seen).toEqual(run.timeline.map((t) => t.title));
    expect(seen[0]).toBe("Night shift started");
    expect(position()).toBe(`${n} / ${n}`);
  });

  it("reconstructs state at the first event: driver running, nothing sealed yet", async () => {
    const run = await demoRun("inventory-fixed-gate-ok");
    render(<Replay run={run} />);
    fireEvent.keyDown(scrub(), { key: "Home" });
    expect(state().getByText("Running")).toBeTruthy();
    expect(state().getByText("Historical reconstruction")).toBeTruthy();
    for (const st of ["triage", "reproduce", "repair", "verify"]) expect(stageCell(st)).toBe(`${st}pending`);
    fireEvent.keyDown(scrub(), { key: "End" });
    for (const st of ["triage", "reproduce", "repair", "verify"]) expect(stageCell(st)).toBe(`${st}sealed`);
    expect(state().getByText("Finished")).toBeTruthy();
  });

  it("keyboard and scrubber move through events", async () => {
    const run = await demoRun("inventory-fixed-gate-ok");
    const n = run.timeline.length;
    render(<Replay run={run} />);
    fireEvent.keyDown(scrub(), { key: "ArrowLeft" });
    expect(position()).toBe(`${n - 1} / ${n}`);
    fireEvent.keyDown(scrub(), { key: "ArrowRight" });
    expect(position()).toBe(`${n} / ${n}`);
    fireEvent.change(scrub(), { target: { value: "2" } });
    expect(position()).toBe(`3 / ${n}`);
    expect(event().getByText(run.timeline[2]!.title, { selector: "p" })).toBeTruthy();
    // Clicking an event marker jumps to it.
    const t = run.timeline[5]!;
    fireEvent.click(screen.getAllByRole("button", { name: new RegExp(`${t.title}$`) })[0]!);
    expect(event().getByText(`backend event: ${run.timeline.find((x) => x.title === t.title)!.kind}`)).toBeTruthy();
  });

  it("playback advances event by event and pauses", async () => {
    vi.useFakeTimers();
    const run = await demoRun("inventory-fixed-gate-ok");
    render(<Replay run={run} />);
    fireEvent.click(screen.getByRole("radio", { name: "60×" }));
    expect(screen.getByRole("radio", { name: "60×" }).getAttribute("aria-checked")).toBe("true");
    // At the end, Play restarts from the first event.
    fireEvent.click(screen.getByRole("button", { name: "Play recorded events" }));
    expect(position()).toMatch(/^1 \//);
    await act(async () => {
      vi.advanceTimersByTime(1700);
    });
    expect(position()).toMatch(/^2 \//);
    fireEvent.click(screen.getByRole("button", { name: "Pause playback" }));
    await act(async () => {
      vi.advanceTimersByTime(5000);
    });
    expect(position()).toMatch(/^2 \//);
    expect(screen.getByRole("button", { name: "Play recorded events" })).toBeTruthy();
  });

  it("crash-recovery run: the resumed driver start is a recovery event and restarts are counted from it", async () => {
    const run = await demoRun("inventory-crash-recovery");
    render(<Replay run={run} />);
    const items = run.timeline;
    const resumed = items.findIndex((t, i) => i > 0 && t.kind === "driver_started" && t.category === "recovery");
    expect(resumed).toBeGreaterThan(0);
    const restarts = () => state().getByText("Restarts so far").nextElementSibling!.textContent;
    // The last event recorded before the crash: no restart has happened yet.
    fireEvent.change(scrub(), { target: { value: String(resumed - 1) } });
    expect(restarts()).toBe("0");
    // The resumed driver start is a recovery event and is counted as the first restart.
    fireEvent.change(scrub(), { target: { value: String(resumed) } });
    expect(event().getByText(items[resumed]!.title, { selector: "p" })).toBeTruthy();
    expect(event().getByText("backend event: driver_started")).toBeTruthy();
    expect(event().getByText("recovery")).toBeTruthy();
    expect(state().getByText("Running")).toBeTruthy();
    expect(restarts()).toBe("1");
    fireEvent.keyDown(scrub(), { key: "End" });
    expect(state().getByText("Restarts so far").nextElementSibling!.textContent).toBe(String(items.filter((t) => t.kind === "driver_started" && t.category === "recovery").length));
    expect(screen.getAllByTitle(/before the driver resumed$/).length).toBeGreaterThan(0);
    expect(screen.getByTitle("Attempt 1: interrupted")).toBeTruthy();
    expect(screen.getByTitle("Attempt 2: completed")).toBeTruthy();
  });

  it("watch run: has a watch lane, compresses long idle periods by default and can show them to scale", async () => {
    const run = await demoRun("inventory-watch-mode");
    render(<Replay run={run} />);
    expect(screen.getByText("Watch")).toBeTruthy();
    const box = screen.getByRole("checkbox", { name: "Compress long idle periods" }) as HTMLInputElement;
    expect(box.checked).toBe(true);
    expect(screen.getAllByTitle(/^Idle .*\(compressed\)$/).length).toBeGreaterThan(0);
    fireEvent.click(box);
    expect(box.checked).toBe(false);
    expect(screen.queryAllByTitle(/\(compressed\)$/)).toHaveLength(0);
    // The interrupted repair attempt is drawn as interrupted at the end of the recording.
    expect(stageCell("repair")).toBe("repairinterrupted");
  });

  it("says so when nothing was recorded", async () => {
    const run = { ...(await demoRun("inventory-fixed-gate-ok")), timeline: [] };
    render(<Replay run={run} />);
    expect(screen.getByText("No events were recorded for this run, so there is nothing to replay.")).toBeTruthy();
  });
});
