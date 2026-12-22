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

  it("Morning Brief page: the handover report, its fixture classification and the runtime's own report", async () => {
    const { default: Page } = await import("@/app/[source]/r/[run]/brief/page");
    const sp = { searchParams: Promise.resolve({}) };
    render(await Page({ ...params({ source: "demo", run: "inventory-fixed-gate-ok" }), ...sp }));
    expect(screen.getAllByText("Test fixture (no AI model)").length).toBeGreaterThan(0);
    for (const h of ["Executive summary", "Issue-by-issue analysis", "Verification and quality assurance", "Operational summary", "Human handover"]) expect(screen.getByRole("heading", { name: new RegExp(h) })).toBeTruthy();
    expect(screen.getByRole("button", { name: /Copy as Markdown/ })).toBeTruthy();
    expect(screen.getByRole("link", { name: /Runtime's own report/ }).getAttribute("href")).toBe("/api/demo/runs/inventory-fixed-gate-ok/artifact/morning-report.md");
  });

  it("Morning Brief page: the one-page A4 brief is still available", async () => {
    const { default: Page } = await import("@/app/[source]/r/[run]/brief/page");
    render(await Page({ ...params({ source: "demo", run: "inventory-fixed-gate-ok" }), searchParams: Promise.resolve({ view: "paper" }) }));
    expect(screen.getAllByText("Fixture-driven · no model inference").length).toBeGreaterThan(0);
    expect(screen.getByRole("tab", { name: "One-page brief" }).getAttribute("aria-selected")).toBe("true");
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

  it("Settings: no live source is configured and the five recorded runs are counted", async () => {
    const { default: Page } = await import("@/app/[source]/settings/page");
    render(await Page(params({ source: "demo" })));
    expect(screen.getByText("Not configured. Start the server with NOXX_RUNS_DIR pointing at a night-shift state directory.")).toBeTruthy();
    expect(screen.getByText("web/evidence (recorded runs): 5 runs")).toBeTruthy();
    expect(screen.getByText("None. If live runs are unavailable, this interface says so; it never substitutes recorded runs.")).toBeTruthy();
  });

  it("Repositories: lists the repositories the recorded runs worked on", async () => {
    const { default: Page } = await import("@/app/[source]/repositories/page");
    render(await Page(params({ source: "demo" })));
    expect(screen.getAllByText("rbarrois/python-semanticversion").length).toBeGreaterThan(0);
  });
});

describe("home page", () => {
  it("says what Noxx does, then offers two paths: the tour of a real repair, and guided setup", async () => {
    const { default: Home } = await import("@/app/page");
    render(await Home());
    expect(screen.getByText(/Noxx works through your GitHub issues overnight/)).toBeTruthy();
    expect(screen.getAllByRole("link", { name: /Start the tour/ })[0]!.getAttribute("href")).toBe("/tour");
    expect(screen.getAllByRole("link", { name: /Set up Noxx on this Mac/ })[0]!.getAttribute("href")).toBe("/live/setup");
    expect(screen.queryByRole("link", { name: /Open your workspace/ })).toBeNull();
    for (const t of ["You choose", "Reproduce", "Repair, isolated", "Verify, independently", "You publish"]) expect(screen.getByRole("heading", { name: t })).toBeTruthy();
    // The product preview replays the real recorded repair, labelled as a recording.
    expect(screen.getByText("Recorded run · replay")).toBeTruthy();
    expect(screen.getByText("Runs on your Mac. Never pushes to GitHub.")).toBeTruthy();
  });

  it("on the public deployment, the paths are the tour and the setup guide, never the workspace", async () => {
    vi.stubEnv("NOXX_PUBLIC", "1");
    const { default: Home } = await import("@/app/page");
    const { GETTING_STARTED_URL } = await import("@/lib/public");
    const { container } = render(await Home());
    const guide = screen.getAllByRole("link", { name: /Read the setup guide/ })[0]!;
    expect(guide.getAttribute("href")).toBe(GETTING_STARTED_URL);
    expect(guide.getAttribute("target")).toBe("_blank");
    expect(screen.getAllByRole("link", { name: /Start the tour/ }).length).toBeGreaterThan(0);
    expect([...container.querySelectorAll("a")].some((l) => l.getAttribute("href")?.startsWith("/live"))).toBe(false);
    expect(screen.getByText(/Public, read-only site/)).toBeTruthy();
  });
});

describe("guided tour", () => {
  it("walks the real recorded repair chapter by chapter, from the first chapter", async () => {
    const { default: Page } = await import("@/app/tour/page");
    render(await Page({ searchParams: Promise.resolve({}) }));
    expect(screen.getByRole("heading", { name: "Noxx watched a real repository for 6 hours." })).toBeTruthy();
    expect(screen.getByText("Nothing")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Next: The issue/ })).toBeTruthy();
  });

  it("opens a deep-linked chapter, and ends on the report", async () => {
    const { default: Page } = await import("@/app/tour/page");
    render(await Page({ searchParams: Promise.resolve({ c: "5" }) }));
    expect(screen.getByRole("heading", { name: "In the morning, you decide." })).toBeTruthy();
    expect(screen.getAllByRole("link", { name: /Read (this run's full|the) report/ })[0]!.getAttribute("href")).toBe("/demo/r/semver-real-repair/brief");
  });
});

describe("local workspace without a runtime", () => {
  it("/live is an overview that says setup is unfinished and leads to it", async () => {
    const { default: Page } = await import("@/app/[source]/page");
    render(await Page(params({ source: "live" })));
    expect(screen.getByRole("heading", { name: "Finish setting up Noxx on this Mac" })).toBeTruthy();
    expect(screen.getByRole("link", { name: /Continue setup/ }).getAttribute("href")).toBe("/live/setup");
    expect(screen.getByText("Workspace · not connected")).toBeTruthy();
  });

  it("/live/launch with execution control off sends you to setup, which says why", async () => {
    const { default: Page } = await import("@/app/[source]/launch/page");
    await expect(Page({ params: Promise.resolve({ source: "live" }), searchParams: Promise.resolve({}) })).rejects.toThrow("NEXT_REDIRECT /live/setup?from=launch");
  });

  it("/live/setup shows the steps, the next one in focus", async () => {
    const { default: Page } = await import("@/app/[source]/setup/page");
    render(await Page({ params: Promise.resolve({ source: "live" }), searchParams: Promise.resolve({ from: "launch" }) }));
    expect(screen.getByRole("heading", { name: "Set up Noxx" })).toBeTruthy();
    expect(screen.getByRole("list", { name: "Setup steps" })).toBeTruthy();
    expect(screen.getByRole("status").textContent).toMatch(/only be started from the connected workspace/);
    expect(screen.queryByRole("button", { name: /Start run/ })).toBeNull();
  });
});
describe("screen guide", () => {
  it("each run screen says what it is, why it matters, and links the next step", async () => {
    const { default: Page } = await import("@/app/[source]/r/[run]/queue/page");
    render(await Page(params({ source: "demo", run: "inventory-watch-mode" })));
    const guide = screen.getByRole("complementary", { name: "About this screen" });
    expect(within(guide).getByText(/Every issue Noxx considered/)).toBeTruthy();
    expect(within(guide).getByRole("link", { name: /See the proof for a repair/ }).getAttribute("href")).toBe("/demo/r/inventory-watch-mode/proof");
  });
});
