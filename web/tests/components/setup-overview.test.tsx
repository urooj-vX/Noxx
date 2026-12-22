// @vitest-environment jsdom
import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { demoRun } from "./setup";
import { setupSteps, modeNote, type SetupFacts } from "@/lib/server/setup";

const router = { push: vi.fn(), refresh: vi.fn() };
vi.mock("next/navigation", () => ({ useRouter: () => router }));
const { SetupFlow, currentStep } = await import("@/components/setup/setup-flow");
const { heroFor, Overview } = await import("@/components/overview/overview");

const fresh: SetupFacts = { platform: "darwin", arch: "arm64", installed: false, vm: { vmctl: false, images: false }, control: false, loopback: true, gh: { ok: false, detail: "Run gh auth login." }, key: { gemini: false, openrouter: false, loose: false } };
const ready: SetupFacts = { ...fresh, installed: true, vm: { vmctl: true, images: true }, control: true, gh: { ok: true, detail: "ok" }, key: { gemini: true, openrouter: false, loose: false } };

beforeEach(() => {
  router.refresh.mockReset();
  localStorage.clear();
});

describe("setup steps, from what this Mac reports", () => {
  it("a fresh Apple silicon Mac has only the first step done, and the next step is installing", () => {
    const s = setupSteps(fresh);
    expect(s.map((x) => x.id)).toEqual(["mac", "install", "vm", "start", "github", "model"]);
    expect(s.filter((x) => x.done).map((x) => x.id)).toEqual(["mac"]);
    expect(currentStep(s, [])).toBe(1);
    expect(s.find((x) => x.id === "model")!.optional).toBe(true);
  });
  it("an Intel Mac or another OS is told why it cannot run the virtual machines", () => {
    expect(setupSteps({ ...fresh, arch: "x64" })[0]!.found).toMatch(/need macOS on Apple silicon/);
  });
  it("execution control reached from a non-loopback address is not counted as connected", () => {
    const start = setupSteps({ ...ready, loopback: false }).find((x) => x.id === "start")!;
    expect(start.done).toBe(false);
    expect(start.found).toMatch(/not opened at 127\.0\.0\.1/);
  });
  it("a key readable by others is reported, and its contents are never claimed to be read", () => {
    expect(setupSteps({ ...fresh, key: { gemini: false, openrouter: false, loose: true } })[5]!.found).toMatch(/chmod 600/);
    expect(setupSteps(ready)[5]!.found).toMatch(/never read by this page/);
  });
  it("explains a watch-only or unreadable workspace in plain words", () => {
    expect(modeNote({ kind: "viewer", rootLabel: "~/runs" }, undefined)).toMatch(/cannot start them/);
    expect(modeNote({ kind: "unavailable", rootLabel: "~/runs", error: "permission denied" }, undefined)).toMatch(/cannot open it: permission denied/);
    expect(modeNote({ kind: "disconnected", installed: false }, "launch")).toMatch(/only be started from the connected workspace/);
    expect(modeNote({ kind: "disconnected", installed: false }, undefined)).toBeNull();
  });
});

describe("SetupFlow", () => {
  it("focuses the next step, with its command and how to tell it worked", () => {
    render(<SetupFlow steps={setupSteps(fresh)} workspaceUrl="http://127.0.0.1:4400/live" connected={false} note={null} />);
    expect(screen.getByRole("heading", { name: "Install Noxx" })).toBeTruthy();
    expect(screen.getByText("scripts/noxx-setup")).toBeTruthy();
    expect(screen.getByText(/It worked when:/)).toBeTruthy();
    expect(screen.getByText("1 of 6 done. Checked live on this Mac.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Check again/ }));
    expect(router.refresh).toHaveBeenCalled();
  });
  it("any step can be revisited, and the start step links to the connected workspace", () => {
    render(<SetupFlow steps={setupSteps(fresh)} workspaceUrl="http://127.0.0.1:4400/live" connected={false} note={null} />);
    fireEvent.click(screen.getByRole("button", { name: /Open the connected workspace/ }));
    expect(screen.getByRole("link", { name: "http://127.0.0.1:4400/live/setup" })).toBeTruthy();
  });
  it("the optional model key can be skipped, and the skip is remembered", () => {
    const steps = setupSteps({ ...ready, key: { gemini: false, openrouter: false, loose: false } });
    const { unmount } = render(<SetupFlow steps={steps} workspaceUrl="x" connected note={null} />);
    expect(screen.getByRole("heading", { name: /Add a free model key/ })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Skip for now/ }));
    expect(screen.getByText("You're ready for your first night shift.")).toBeTruthy();
    unmount();
    render(<SetupFlow steps={steps} workspaceUrl="x" connected note={null} />);
    expect(screen.getByText("You're ready for your first night shift.")).toBeTruthy();
  });
});

describe("workspace overview: one sentence and one action, from the real state", () => {
  it("an unconfigured workspace is sent to setup, with progress", () => {
    const h = heroFor({ kind: "setup", steps: setupSteps(fresh), note: null });
    expect(h.title).toBe("Finish setting up Noxx on this Mac");
    expect(h.body).toMatch(/^Next step: Install Noxx\./);
    expect(h.kicker).toBe("Setup · 1 of 6 done");
    expect(h.primary).toEqual({ label: "Continue setup", href: "/live/setup" });
  });
  it("a connected workspace with no runs offers the first shift", () => {
    expect(heroFor({ kind: "ready" }).primary).toEqual({ label: "Start a night shift", href: "/live/launch" });
  });
  it("a finished run leads to its report, and says what is waiting for review", async () => {
    const run = { ...(await demoRun("semver-real-repair")), source: "live" as const };
    const h = heroFor({ kind: "runs", runs: [run], canStart: true });
    expect(h.title).toBe("Defect reproduced. Fix verified.");
    expect(h.body).toBe("1 verified repair is waiting for your review. Nothing was pushed.");
    expect(h.primary).toEqual({ label: "Read the report", href: "/live/r/semver-real-repair/brief" });
  });
  it("a run that stopped early leads to what happened", async () => {
    const run = { ...(await demoRun("inventory-crash-recovery")), source: "live" as const, status: "interrupted" as const };
    const h = heroFor({ kind: "runs", runs: [run], canStart: true });
    expect(h.title).toBe("Your last shift stopped before finishing");
    expect(h.primary.label).toBe("See what happened");
  });
  it("lists recent shifts, labels fixture runs, and says when nothing needs you", async () => {
    const runs = [await demoRun("semver-real-repair"), await demoRun("inventory-fixed-gate-ok")].map((r) => ({ ...r, source: "live" as const }));
    render(<Overview state={{ kind: "runs", runs, canStart: true }} />);
    expect(screen.getByRole("heading", { name: "Recent shifts" })).toBeTruthy();
    expect(screen.getByText(/fixture, no AI model/)).toBeTruthy();
    const review = screen.getByRole("link", { name: /Review the verified fix for #1/ });
    expect(review.getAttribute("href")).toBe("/live/r/semver-real-repair/proof/1");
    expect(screen.getAllByRole("link", { name: /Review the verified fix/ })).toHaveLength(2);
    expect(screen.getByText(/Fixture run: the fix was not written by an AI model/)).toBeTruthy();
    expect(screen.queryByText("Nothing is waiting on you.")).toBeNull();
    expect(screen.getByRole("link", { name: /New night shift/ }).getAttribute("href")).toBe("/live/launch");
  });
});
