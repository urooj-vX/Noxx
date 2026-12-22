// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { queueRows, type QueueRow } from "@/lib/domain/queue";
import { listRuns } from "@/lib/server/runs";
import { demoRun } from "./setup";

const push = vi.fn();
let params = new URLSearchParams();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }), useSearchParams: () => params }));

const { IssueQueue } = await import("@/components/queue/queue");

beforeEach(() => {
  push.mockReset();
  params = new URLSearchParams();
  window.history.replaceState(null, "", "/demo/r/x/queue");
});

async function allRows(): Promise<QueueRow[]> {
  const out: QueueRow[] = [];
  for (const r of await listRuns("demo")) out.push(...queueRows(await demoRun(r.id)));
  return out;
}

const table = () => screen.getByRole("table");
const bodyRows = () => within(table()).getAllByRole("row").slice(1);
const rowOf = (id: number) => bodyRows().find((r) => within(r).queryByText(`#${id}`))!;

describe("IssueQueue on the recorded watch run", () => {
  it("lists the admitted issue and the items that were not admitted, with their eligibility reasons", async () => {
    const run = await demoRun("inventory-watch-mode");
    const rows = queueRows(run);
    render(<IssueQueue source="demo" run={run.id} rows={rows} allRows={rows} />);
    expect(bodyRows()).toHaveLength(3);
    const seven = rowOf(7);
    expect(within(seven).getByText("Items exactly at the restock threshold are not reported")).toBeTruthy();
    expect(within(seven).getByText("Admitted")).toBeTruthy();
    expect(within(seven).getByText("Reproduced only")).toBeTruthy();
    expect(within(seven).getByLabelText("Triage Completed, Reproduce Completed, Repair Interrupted, Verify Skipped")).toBeTruthy();
    const ninety = rowOf(90);
    expect(within(ninety).getByText("Pull request, not an issue")).toBeTruthy();
    expect(within(ninety).getByText("Not admitted")).toBeTruthy();
    expect(within(ninety).getByText("Not run")).toBeTruthy();
    expect(within(rowOf(91)).getByText("Needs a reproducing test")).toBeTruthy();
  });

  it("filters by outcome and admission and searches by text", async () => {
    const run = await demoRun("inventory-watch-mode");
    const rows = queueRows(run);
    render(<IssueQueue source="demo" run={run.id} rows={rows} allRows={rows} />);
    fireEvent.click(screen.getByRole("radio", { name: /^Not admitted/ }));
    expect(bodyRows().map((r) => within(r).getByText(/^#\d+$/).textContent).sort()).toEqual(["#90", "#91"]);
    fireEvent.click(screen.getByRole("radio", { name: /^Reproduced only/ }));
    expect(bodyRows()).toHaveLength(1);
    expect((screen.getByRole("radio", { name: /^Reproduced and fixed/ }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole("radio", { name: /^All \d/ }));
    fireEvent.change(screen.getByRole("textbox", { name: "Search issues" }), { target: { value: "restock" } });
    expect(bodyRows()).toHaveLength(1);
    fireEvent.change(screen.getByRole("textbox", { name: "Search issues" }), { target: { value: "no such issue" } });
    expect(screen.getByText("No issue matches.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Clear search and filter" }));
    expect(bodyRows()).toHaveLength(3);
  });

  it("inspecting a not-admitted item explains why, and offers no Investigate link", async () => {
    const run = await demoRun("inventory-watch-mode");
    const rows = queueRows(run);
    render(<IssueQueue source="demo" run={run.id} rows={rows} allRows={rows} />);
    fireEvent.click(rowOf(91));
    const insp = within(await screen.findByRole("complementary", { name: "Issue #91" }));
    // Explained once as the admission reason and once as the item that needs you.
    expect(insp.getAllByText("Noxx needs a test that reproduces this issue before it can attempt a repair.").length).toBeGreaterThanOrEqual(1);
    expect(insp.getAllByText("Needs a reproducing test").length).toBeGreaterThanOrEqual(1);
    expect(insp.getByText("needs a reproducer harness (none supplied at harness_dir)")).toBeTruthy();
    expect(insp.queryByRole("link", { name: "Investigate" })).toBeNull();
    expect(new URL(window.location.href).searchParams.get("issue")).toBe("91");
    fireEvent.click(insp.getByRole("button", { name: "Close inspector" }));
    await waitFor(() => expect(screen.queryByRole("complementary")).toBeNull());
    expect(new URL(window.location.href).searchParams.get("issue")).toBeNull();
  });

  it("inspecting the admitted issue shows outcome, fixture inference, stages and what needs you", async () => {
    const run = await demoRun("inventory-watch-mode");
    const rows = queueRows(run);
    params = new URLSearchParams("issue=7");
    render(<IssueQueue source="demo" run={run.id} rows={rows} allRows={rows} />);
    const insp = within(screen.getByRole("complementary", { name: "Issue #7" }));
    expect(insp.getByText("Reproduced only")).toBeTruthy();
    expect(insp.getByText("Fixture repair · not AI-generated")).toBeTruthy();
    expect(insp.getByText("Interrupted")).toBeTruthy();
    expect(insp.getByText("Needs you")).toBeTruthy();
    expect(insp.getByRole("link", { name: "Investigate" }).getAttribute("href")).toBe("/demo/r/inventory-watch-mode/issues/7");
    expect(insp.getByRole("link", { name: /Proof/ }).getAttribute("href")).toBe("/demo/r/inventory-watch-mode/proof/7");
  });

  it("keyboard: J moves down, Enter inspects, o opens an admitted issue, Escape closes", async () => {
    const run = await demoRun("inventory-watch-mode");
    const rows = queueRows(run);
    render(<IssueQueue source="demo" run={run.id} rows={rows} allRows={rows} />);
    fireEvent.click(screen.getByRole("button", { name: "Issue" })); // sort by issue number, descending
    const grid = screen.getByLabelText(/^Issue queue\./);
    const order = bodyRows().map((r) => within(r).getByText(/^#\d+$/).textContent);
    expect(order).toEqual(["#91", "#90", "#7"]);
    fireEvent.keyDown(grid, { key: "j" });
    fireEvent.keyDown(grid, { key: "j" });
    fireEvent.keyDown(grid, { key: "Enter" });
    expect(await screen.findByRole("complementary", { name: "Issue #7" })).toBeTruthy();
    fireEvent.keyDown(grid, { key: "o" });
    expect(push).toHaveBeenCalledWith("/demo/r/inventory-watch-mode/issues/7");
    fireEvent.keyDown(grid, { key: "k" });
    fireEvent.keyDown(grid, { key: "o" });
    expect(push).toHaveBeenCalledTimes(1); // #90 was not admitted, so there is nothing to open
    fireEvent.keyDown(grid, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("complementary")).toBeNull());
  });
});

describe("IssueQueue across all recorded runs", () => {
  it("All runs scope adds a Run column and every recorded issue", async () => {
    const run = await demoRun("semver-161-real-issue");
    const all = await allRows();
    render(<IssueQueue source="demo" run={run.id} rows={queueRows(run)} allRows={all} />);
    expect(bodyRows()).toHaveLength(1);
    expect(within(rowOf(161)).getByText("Reproduced only")).toBeTruthy();
    fireEvent.click(screen.getByRole("radio", { name: "All runs" }));
    expect(within(table()).getByRole("columnheader", { name: "Run" })).toBeTruthy();
    expect(bodyRows()).toHaveLength(all.length);
    fireEvent.click(screen.getByRole("radio", { name: /^Reproduced and fixed/ }));
    expect(bodyRows()).toHaveLength(2);
    expect(bodyRows().map((r) => within(r).getByText(/^(inventory-fixed-gate-ok|semver-real-repair)$/).textContent).sort()).toEqual(["inventory-fixed-gate-ok", "semver-real-repair"]);
  });

  it("says so when there are no issues at all", () => {
    render(<IssueQueue source="demo" run="r" rows={[]} allRows={[]} />);
    expect(screen.getByText("No issues yet.")).toBeTruthy();
  });

  it("the real GitHub issue links to the original issue", async () => {
    const run = await demoRun("semver-161-real-issue");
    params = new URLSearchParams("issue=161");
    render(<IssueQueue source="demo" run={run.id} rows={queueRows(run)} allRows={[]} />);
    const insp = within(screen.getByRole("complementary", { name: "Issue #161" }));
    expect(insp.getByText("No inference performed")).toBeTruthy();
    expect(insp.getByText("Original description · untrusted")).toBeTruthy();
    expect(insp.getByRole("link", { name: "Open the original GitHub issue" }).getAttribute("href")).toMatch(/^https:\/\/github\.com\/rbarrois\/python-semanticversion\/issues\/161$/);
  });
});
