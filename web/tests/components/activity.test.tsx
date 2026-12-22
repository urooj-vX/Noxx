// @vitest-environment jsdom
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { AttentionQueue, EventStream } from "@/components/mission/activity";
import { demoRun } from "./setup";

const stream = () => within(screen.getByRole("region", { name: "Operational activity" }));
const tab = (name: RegExp) => stream().getByRole("tab", { name });

describe("EventStream", () => {
  it("hides routine bookkeeping by default, and the full log shows it", async () => {
    const run = await demoRun("inventory-fixed-gate-ok");
    render(<EventStream run={run} />);
    const routine = run.timeline.filter((t) => ["watch_poll", "omega_started", "omega_stopped", "queue_sealed", "acquire_repo"].includes(t.kind)).length;
    expect(routine).toBeGreaterThan(0);
    expect(stream().getByText(`${routine} routine event${routine === 1 ? "" : "s"} hidden ·`, { exact: false })).toBeTruthy();
    expect(stream().queryByText("Repository acquired")).toBeNull();
    expect(stream().getByText("Night shift started")).toBeTruthy();
    fireEvent.click(stream().getByRole("button", { name: "show full log" }));
    expect(stream().getByText("Repository acquired")).toBeTruthy();
    expect(stream().getByRole("radio", { name: "Full log" }).getAttribute("aria-checked")).toBe("true");
    fireEvent.click(stream().getByRole("radio", { name: "Key events" }));
    expect(stream().queryByText("Repository acquired")).toBeNull();
  });

  it("filters by category with recorded counts, and expands an event to its source", async () => {
    const run = await demoRun("inventory-crash-recovery");
    render(<EventStream run={run} />);
    const recovery = run.timeline.filter((t) => t.category === "recovery");
    expect(tab(/^Recovery/).textContent).toBe(`Recovery ${recovery.length}`);
    expect(tab(/^All/).textContent).toBe(`All ${run.timeline.length}`);
    fireEvent.click(tab(/^Recovery/));
    expect(tab(/^Recovery/).getAttribute("aria-selected")).toBe("true");
    const shown = stream().getAllByRole("button", { expanded: false });
    expect(shown.length).toBeGreaterThan(0);
    for (const b of shown) expect(recovery.some((t) => b.textContent!.includes(t.title))).toBe(true);
    fireEvent.click(shown[0]!);
    const first = recovery.find((t) => shown[0]!.textContent!.includes(t.title))!;
    expect(stream().getByRole("button", { expanded: true }).textContent).toContain(`${first.ts} · ${first.source}`);
  });

  it("collapses consecutive watch polls into one counted row", async () => {
    const run = await demoRun("inventory-watch-mode");
    render(<EventStream run={run} />);
    fireEvent.click(stream().getByRole("radio", { name: "Full log" }));
    expect(stream().getAllByText(/^Polled issues \d+× until /).length).toBeGreaterThan(0);
  });
});

describe("AttentionQueue", () => {
  it("says nothing is waiting when the run recorded no blocker", async () => {
    render(<AttentionQueue run={await demoRun("inventory-fixed-gate-ok")} />);
    expect(screen.getByText("Nothing is waiting on you")).toBeTruthy();
  });

  it("watch run: actionable items first, information after, each with its exact reason", async () => {
    const run = await demoRun("inventory-watch-mode");
    render(<AttentionQueue run={run} />);
    const q = within(screen.getByRole("region", { name: "Needs you" }));
    expect(q.getByText("2")).toBeTruthy();
    expect(q.getAllByText("Action needed:", { exact: false })).toHaveLength(2);
    expect(q.getAllByText("Information:", { exact: false })).toHaveLength(1);
    expect(q.getByText("For your information")).toBeTruthy();
    // Only issues admitted to the run get an Open link.
    expect(q.getByRole("link", { name: "Open #7 →" }).getAttribute("href")).toBe("/demo/r/inventory-watch-mode/issues/7");
    expect(q.queryByRole("link", { name: "Open #91 →" })).toBeNull();
    expect(q.getAllByText(/^Source: /).length).toBe(3);
  });

  it("no-provider run: tells the operator to configure a provider", async () => {
    render(<AttentionQueue run={await demoRun("semver-161-real-issue")} />);
    expect(screen.getByText("Configure an AI provider for #161")).toBeTruthy();
    expect(screen.getByText("No AI model is configured, so Noxx confirmed the bug but could not attempt a repair.")).toBeTruthy();
  });
});
