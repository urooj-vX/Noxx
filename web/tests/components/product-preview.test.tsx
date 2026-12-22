// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { DiffBlock, ProductPreview, Term } from "@/components/home/product-preview";
import { previewFrom } from "@/lib/domain/preview";
import { demoFiles, demoRun, installBrowserShims } from "./setup";

async function preview(id = "inventory-fixed-gate-ok") {
  const run = await demoRun(id);
  const data = previewFrom(run, await demoFiles(id, run.issues[0]!.id));
  if (!data) throw new Error("no preview");
  return data;
}

const stages = () => within(screen.getByRole("list", { name: "Recorded stages" }));
const evidence = () => screen.getByText((_, el) => el?.getAttribute("aria-live") === "polite");

afterEach(() => installBrowserShims({ reducedMotion: true }));

describe("ProductPreview of the recorded gate-ok run", () => {
  it("is labelled as a recording and as a fixture repair, never as live or AI-generated", async () => {
    render(<ProductPreview data={await preview()} />);
    expect(screen.getByText("Recorded run · replay")).toBeTruthy();
    expect(screen.getByText("fixture repair · not AI-generated")).toBeTruthy();
    expect(screen.queryByText("real model inference")).toBeNull();
    expect(screen.getByText("Items exactly at the restock threshold are not reported")).toBeTruthy();
  });

  it("with reduced motion shows the final recorded state: verification evidence and every checkpoint", async () => {
    const data = await preview();
    render(<ProductPreview data={data} />);
    expect(stages().getByRole("button", { current: "step" }).textContent).toContain("Verify");
    const ev = within(evidence());
    expect(ev.getByText("The same test, re-run on the change in a fresh machine.")).toBeTruthy();
    // Original test on the candidate and the existing tests both exit 0.
    expect(ev.getAllByText("exit 0")).toHaveLength(2);
    expect(ev.getByText(`OK`)).toBeTruthy();
    for (const s of data.stages) expect(stages().getByText(new RegExp(`checkpoint ${s.hash}`))).toBeTruthy();
    expect(screen.queryByRole("button", { name: /the replay$/ })).toBeNull();
  });

  it("selecting a stage shows that stage's recorded evidence", async () => {
    installBrowserShims({ reducedMotion: false });
    const data = await preview();
    render(<ProductPreview data={data} />);
    fireEvent.click(stages().getByText("Reproduce"));
    await waitFor(() => expect(within(evidence()).getByText("The test fails on the original code, so the bug is real.")).toBeTruthy());
    expect(within(evidence()).getByText(`exit ${data.before.rc} · failed as expected`)).toBeTruthy();
    fireEvent.click(stages().getByText("Repair"));
    await waitFor(() => expect(within(evidence()).getByText("inventory/stock.py")).toBeTruthy());
    expect(within(evidence()).getByText(`+${data.diff!.added}`)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Play the replay" })).toBeTruthy(); // choosing a stage pauses autoplay
    fireEvent.click(stages().getByText("Triage"));
    await waitFor(() => expect(within(evidence()).getByText(data.reproducer!)).toBeTruthy());
  });

  // Regression: with prefers-reduced-motion the stage buttons once did nothing (only Verify could be seen).
  it("with reduced motion, selecting a stage still shows that stage's evidence", async () => {
    render(<ProductPreview data={await preview()} />);
    fireEvent.click(stages().getByText("Reproduce"));
    await waitFor(() => expect(within(evidence()).getByText("The test fails on the original code, so the bug is real.")).toBeTruthy());
  });

  it("with motion allowed, the replay control pauses and resumes", async () => {
    installBrowserShims({ reducedMotion: false });
    render(<ProductPreview data={await preview()} />);
    const pause = screen.getByRole("button", { name: "Pause the replay" });
    fireEvent.click(pause);
    expect(screen.getByRole("button", { name: "Play the replay" })).toBeTruthy();
    // Starts at the first stage; later stages are not yet reached and show no checkpoint time.
    expect(stages().getByRole("button", { current: "step" }).textContent).toContain("Triage");
  });

  it("the no-provider run's preview says no inference and that no diff was recorded", async () => {
    installBrowserShims({ reducedMotion: false });
    render(<ProductPreview data={await preview("semver-161-real-issue")} />);
    expect(screen.getByText("no inference")).toBeTruthy();
    fireEvent.click(stages().getByText("Repair"));
    expect(await screen.findByText("No candidate diff was recorded for this run.")).toBeTruthy();
  });
});

describe("Term and DiffBlock", () => {
  it("Term reports missing output and unexpected exits plainly", () => {
    render(<Term label="baseline" rc={null} text={null} good={false} />);
    expect(screen.getByText("not recorded")).toBeTruthy();
    expect(screen.getByText("No output recorded.")).toBeTruthy();
  });
  it("DiffBlock marks added and removed lines", () => {
    render(<DiffBlock diff={{ path: "a.py", verified: true, added: 1, removed: 1, lines: [{ kind: "del", text: "x < y", a: 1, b: null }, { kind: "add", text: "x <= y", a: null, b: 1 }] }} />);
    expect(screen.getByText("x < y").parentElement === screen.getByText("x <= y").parentElement).toBe(true);
    expect(screen.getByText("+1")).toBeTruthy();
    expect(screen.getByText("−1")).toBeTruthy();
  });
});
