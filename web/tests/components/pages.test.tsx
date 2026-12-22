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
  it("replays the gate-ok run as a recording, and gives a first-time visitor the no-setup path first", async () => {
    const { default: Home } = await import("@/app/page");
    render(await Home());
    expect(screen.getByText("Recorded run · replay")).toBeTruthy();
    expect(screen.getByText("fixture repair · not AI-generated")).toBeTruthy();
    // What Noxx does, and the four promises, before any product detail.
    expect(screen.getByText(/Noxx works through your GitHub issues while you're away/)).toBeTruthy();
    for (const t of ["Works while you're away", "Isolated", "Independently verified", "You publish"]) expect(screen.getByRole("heading", { name: t })).toBeTruthy();
    // Two clearly different paths: watch a recording (no setup), or set up your own workspace.
    expect(screen.getAllByRole("link", { name: /Watch a recorded run/ })[0]!.getAttribute("href")).toBe("/demo/r/inventory-fixed-gate-ok");
    expect(screen.getAllByRole("link", { name: /Set up on your Mac/ })[0]!.getAttribute("href")).toBe("/live");
    expect(screen.queryByRole("link", { name: /Open workspace/ })).toBeNull();
    expect(screen.getByText("Runs on your Mac. Never pushes to GitHub.")).toBeTruthy();
  });

  it("on the public deployment, the paths are the recording and the setup guide, never the workspace", async () => {
    vi.stubEnv("NOXX_PUBLIC", "1");
    const { default: Home } = await import("@/app/page");
    const { GETTING_STARTED_URL } = await import("@/lib/public");
    const { container } = render(await Home());
    const guide = screen.getAllByRole("link", { name: /Run it on your Mac/ })[0]!;
    expect(guide.getAttribute("href")).toBe(GETTING_STARTED_URL);
    expect(guide.getAttribute("target")).toBe("_blank");
    expect(screen.getAllByRole("link", { name: /Watch a recorded run/ }).length).toBeGreaterThan(0);
    expect([...container.querySelectorAll("a")].some((l) => l.getAttribute("href")?.startsWith("/live"))).toBe(false);
    expect(screen.getByText(/Public, read-only site/)).toBeTruthy();
  });
});

describe("local workspace without a runtime", () => {
  it("/live explains, in plain words, why there is nothing to show, and what to do next", async () => {
    const { default: Page } = await import("@/app/[source]/page");
    const { container } = render(await Page(params({ source: "live" })));
    expect(screen.getByRole("heading", { name: "Set up Noxx on your Mac" })).toBeTruthy();
    expect(screen.getByRole("status").textContent).toMatch(/isn't installed in this folder yet|isn't connected to it/);
    expect(screen.getByText("Workspace · not connected")).toBeTruthy();
    expect(screen.getByRole("link", { name: /Watch a recorded run/ }).getAttribute("href")).toBe("/demo/r/inventory-fixed-gate-ok");
    // The supported commands, not a placeholder path, and no stale claim that the workspace can't start runs.
    expect(container.textContent).toContain("scripts/noxx-start");
    expect(container.textContent).not.toContain("/path/to");
    expect(container.textContent).not.toMatch(/cannot start, cancel or authorize/);
  });

  it("/live/launch with execution control off shows the same setup, not a bare environment variable", async () => {
    const { default: Page } = await import("@/app/[source]/launch/page");
    render(await Page({ params: Promise.resolve({ source: "live" }), searchParams: Promise.resolve({}) }));
    expect(screen.getByRole("heading", { name: "Set up Noxx on your Mac" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Start|Approve/ })).toBeNull();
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
