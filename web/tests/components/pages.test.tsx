// @vitest-environment jsdom
/**
 * App Router pages are async server components. Each is awaited with the recorded demo source and its result rendered,
 * so these tests read the same bundled evidence a visitor sees.
 */
import { render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import "./setup";

vi.mock("next/navigation", () => ({
  notFound: () => {
    throw new Error("NEXT_NOT_FOUND");
  },
  redirect: (to: string) => {
    throw new Error(`NEXT_REDIRECT ${to}`);
  },
  useRouter: () => ({ push: vi.fn(), refresh: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/demo",
}));
vi.mock("next/headers", () => ({ headers: async () => new Headers({ host: "localhost:4400" }) }));

const params = <T extends object>(p: T) => ({ params: Promise.resolve(p) });

beforeEach(() => {
  vi.stubEnv("NOXX_CONTROL", "");
  vi.stubEnv("NOXX_PUBLIC", "");
  vi.stubEnv("NOXX_RUNS_DIR", "");
});
afterEach(() => vi.unstubAllEnvs());

describe("recorded-run pages", () => {
  it("Mission Control: the crash-recovery run reads as a recording, with its interruption and no claimed fix", async () => {
    const { default: Page } = await import("@/app/[source]/r/[run]/page");
    render(await Page(params({ source: "demo", run: "inventory-crash-recovery" })));
    expect(screen.getByText("Recorded run · nothing is executing")).toBeTruthy();
    expect(screen.getByRole("region", { name: "Execution" })).toBeTruthy();
    expect(within(screen.getByRole("region", { name: "Execution" })).getByText("Reproduced only")).toBeTruthy();
    expect(screen.getAllByText(/Noxx restarted 2 times/).length).toBeGreaterThan(0);
    expect(screen.queryByText("Reproduced and fixed")).toBeNull();
    // Execution controls are never offered for recorded evidence.
    expect(screen.queryByRole("button", { name: /Cancel run|Resume run|Authorize replay/ })).toBeNull();
  });

  it("Morning Brief page: fixture classification and the backend report download", async () => {
    const { default: Page } = await import("@/app/[source]/r/[run]/brief/page");
    render(await Page(params({ source: "demo", run: "inventory-fixed-gate-ok" })));
    expect(screen.getAllByText("Fixture-driven · no model inference").length).toBeGreaterThan(0);
    expect(screen.getByRole("link", { name: /morning-report\.md/ }).getAttribute("href")).toBe("/api/demo/runs/inventory-fixed-gate-ok/artifact/morning-report.md");
  });

  it("Issue Queue page: lists the watch run's admitted and not-admitted items", async () => {
    const { default: Page } = await import("@/app/[source]/r/[run]/queue/page");
    render(await Page(params({ source: "demo", run: "inventory-watch-mode" })));
    const table = screen.getByRole("table");
    expect(within(table).getByText("Pull request, not an issue")).toBeTruthy();
    expect(within(table).getByText("Needs a reproducing test")).toBeTruthy();
  });

  it("Replay page: starts at the end of the recording", async () => {
    const { default: Page } = await import("@/app/[source]/r/[run]/replay/page");
    render(await Page(params({ source: "demo", run: "inventory-fixed-gate-ok" })));
    expect(screen.getByText("END OF RECORDING")).toBeTruthy();
  });

  it("Proof Engine page: the recorded diff and the fixture classification", async () => {
    const { default: Page } = await import("@/app/[source]/r/[run]/proof/[issue]/page");
    render(await Page(params({ source: "demo", run: "inventory-fixed-gate-ok", issue: "7" })));
    expect(screen.getByRole("tab", { name: /inventory\/stock\.py/ })).toBeTruthy();
    expect(screen.getAllByText("Fixture repair · not AI-generated").length).toBeGreaterThan(0);
  });

  it("Issue page: the real GitHub issue says no inference was performed", async () => {
    const { default: Page } = await import("@/app/[source]/r/[run]/issues/[issue]/page");
    render(await Page(params({ source: "demo", run: "semver-161-real-issue", issue: "161" })));
    expect(screen.getAllByText("No inference performed").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Reproduced only").length).toBeGreaterThan(0);
  });

  it("the proof index redirects to the first issue with evidence", async () => {
    const { default: Page } = await import("@/app/[source]/r/[run]/proof/page");
    await expect(Page(params({ source: "demo", run: "inventory-fixed-gate-ok" }))).rejects.toThrow("NEXT_REDIRECT /demo/r/inventory-fixed-gate-ok/proof/7");
  });

  it("unknown runs, sources and issues are not found", async () => {
    const { default: Mission } = await import("@/app/[source]/r/[run]/page");
    const { default: Issue } = await import("@/app/[source]/r/[run]/issues/[issue]/page");
    await expect(Mission(params({ source: "demo", run: "no-such-run" }))).rejects.toThrow("NEXT_NOT_FOUND");
    await expect(Mission(params({ source: "elsewhere", run: "inventory-fixed-gate-ok" }))).rejects.toThrow("NEXT_NOT_FOUND");
    await expect(Mission(params({ source: "demo", run: "../../etc" }))).rejects.toThrow("NEXT_NOT_FOUND");
    await expect(Issue(params({ source: "demo", run: "inventory-fixed-gate-ok", issue: "999" }))).rejects.toThrow("NEXT_NOT_FOUND");
  });

  it("the demo source page lists every recorded run", async () => {
    const { default: Page } = await import("@/app/[source]/page");
    render(await Page(params({ source: "demo" })));
    for (const id of ["inventory-crash-recovery", "inventory-fixed-gate-ok", "inventory-watch-mode", "semver-161-real-issue"]) expect(screen.getAllByText(id, { exact: false }).length).toBeGreaterThan(0);
  });

  it("Settings: no live source is configured and the four recorded runs are counted", async () => {
    const { default: Page } = await import("@/app/[source]/settings/page");
    render(await Page(params({ source: "demo" })));
    expect(screen.getByText("Not configured. Start the server with NOXX_RUNS_DIR pointing at a night-shift state directory.")).toBeTruthy();
    expect(screen.getByText("web/evidence (recorded runs): 4 runs")).toBeTruthy();
    expect(screen.getByText("None. If live runs are unavailable, this interface says so; it never substitutes recorded runs.")).toBeTruthy();
  });

  it("Repositories: lists the repositories the recorded runs worked on", async () => {
    const { default: Page } = await import("@/app/[source]/repositories/page");
    render(await Page(params({ source: "demo" })));
    expect(screen.getAllByText("rbarrois/python-semanticversion").length).toBeGreaterThan(0);
  });
});

describe("home page", () => {
  it("replays the recorded gate-ok run, labelled as a recording and as a fixture repair", async () => {
    const { default: Home } = await import("@/app/page");
    render(await Home());
    expect(screen.getByText("Recorded run · replay")).toBeTruthy();
    expect(screen.getByText("fixture repair · not AI-generated")).toBeTruthy();
    expect(screen.getAllByRole("link", { name: "Explore a run" })[0]!.getAttribute("href")).toBe("/demo/r/inventory-fixed-gate-ok");
    // Locally, with no live runs, the workspace link leads to the live source rather than to a run.
    expect(screen.getAllByRole("link", { name: "Open workspace" })[0]!.getAttribute("href")).toBe("/live");
  });

  it("on the public deployment, the call to action leads to the local setup guide", async () => {
    vi.stubEnv("NOXX_PUBLIC", "1");
    const { default: Home } = await import("@/app/page");
    const { GETTING_STARTED_URL } = await import("@/lib/public");
    render(await Home());
    expect(screen.getAllByRole("link", { name: "Run it locally" })[0]!.getAttribute("href")).toBe(GETTING_STARTED_URL);
    expect(screen.queryByRole("link", { name: "Open workspace" })).toBeNull();
  });
});
