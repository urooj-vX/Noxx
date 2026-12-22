// @vitest-environment jsdom
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { paletteIndex } from "@/lib/server/palette";
import "./setup";

const router = { push: vi.fn() };
let pathname = "/demo/r/inventory-watch-mode/queue";
vi.mock("next/navigation", () => ({ useRouter: () => router, usePathname: () => pathname }));

const { Workspace } = await import("@/components/shell/workspace");

beforeEach(() => {
  router.push.mockReset();
  pathname = "/demo/r/inventory-watch-mode/queue";
  delete document.documentElement.dataset.sidebar;
});

const nav = () => within(screen.getByRole("navigation", { name: "Workspace" }));
const openPalette = () => act(() => void fireEvent.keyDown(window, { key: "k", metaKey: true }));

describe("Workspace shell over the recorded runs", () => {
  it("links every destination for the current run and marks the current page", async () => {
    render(<Workspace source="demo" runs={await paletteIndex("demo")}><main>page body</main></Workspace>);
    expect(screen.getByText("page body")).toBeTruthy();
    expect(nav().getByRole("link", { name: "Issue Queue" }).getAttribute("aria-current")).toBe("page");
    expect(nav().getByRole("link", { name: "Mission Control" }).getAttribute("href")).toBe("/demo/r/inventory-watch-mode");
    expect(nav().getByRole("link", { name: "Morning Brief" }).getAttribute("href")).toBe("/demo/r/inventory-watch-mode/brief");
    expect(nav().getByRole("link", { name: "Settings" }).getAttribute("href")).toBe("/demo/settings");
    expect(nav().queryByRole("link", { name: "New shift" })).toBeNull();
    expect(nav().getByText("Recorded evidence")).toBeTruthy();
    expect(nav().getByText("This run")).toBeTruthy();
  });

  it("live source: offers a new shift and labels the runtime as live", () => {
    pathname = "/live";
    render(<Workspace source="live" runs={[]}><main /></Workspace>);
    expect(nav().getByRole("link", { name: "New shift" }).getAttribute("href")).toBe("/live/launch");
    expect(nav().getByText("Live runtime")).toBeTruthy();
    // With no run, run-scoped destinations are disabled.
    expect(nav().getByRole("link", { name: "Proof Engine" }).getAttribute("aria-disabled")).toBe("true");
    expect(nav().getByText("Runs")).toBeTruthy();
  });

  it("live source with no runtime connected never claims to be live", () => {
    pathname = "/live";
    render(<Workspace source="live" runs={[]} connected={false}><main /></Workspace>);
    expect(nav().queryByText("Live runtime")).toBeNull();
    expect(nav().getByText("Not connected")).toBeTruthy();
  });

  it("G then a destination key navigates; typing in a field does not", async () => {
    render(<Workspace source="demo" runs={await paletteIndex("demo")}><input aria-label="field" /></Workspace>);
    fireEvent.keyDown(window, { key: "g" });
    fireEvent.keyDown(window, { key: "e" });
    expect(router.push).toHaveBeenLastCalledWith("/demo/r/inventory-watch-mode/replay");
    fireEvent.keyDown(window, { key: "g" });
    fireEvent.keyDown(window, { key: "h" });
    expect(router.push).toHaveBeenLastCalledWith("/");
    router.push.mockReset();
    const field = screen.getByLabelText("field");
    fireEvent.keyDown(field, { key: "g" });
    fireEvent.keyDown(field, { key: "q" });
    expect(router.push).not.toHaveBeenCalled();
  });

  it("[ and the toggle button collapse and expand the sidebar", async () => {
    render(<Workspace source="demo" runs={[]}><main /></Workspace>);
    act(() => void fireEvent.keyDown(window, { key: "[" }));
    expect(document.documentElement.dataset.sidebar).toBe("collapsed");
    // The toggle follows the document attribute (observed asynchronously) and then offers the opposite action.
    fireEvent.click(await screen.findByRole("button", { name: "Expand sidebar" }));
    expect(document.documentElement.dataset.sidebar).toBe("expanded");
  });

  it("the command palette lists the current run's issues and navigates to the one chosen", async () => {
    render(<Workspace source="demo" runs={await paletteIndex("demo")}><main /></Workspace>);
    openPalette();
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByText("Issues in inventory-watch-mode")).toBeTruthy();
    expect(dialog.getByText("Open live runtime")).toBeTruthy();
    expect(dialog.getByText("Read-only. Nothing here changes a run.")).toBeTruthy();
    const item = dialog.getAllByRole("option").find((o) => o.textContent!.includes("#7") && o.textContent!.includes("Investigate"))!;
    fireEvent.click(item);
    expect(router.push).toHaveBeenCalledWith("/demo/r/inventory-watch-mode/issues/7");
  });

  it("the public site hides the switch to the live runtime", async () => {
    render(<Workspace source="demo" runs={await paletteIndex("demo")} publicSite><main /></Workspace>);
    fireEvent.click(screen.getByRole("button", { name: "Search and commands" }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.queryByText("Open live runtime")).toBeNull();
    // Execution controls are only copied as CLI text, never run from the page.
    expect(dialog.getAllByText("Copy CLI · not run from here")).toHaveLength(3);
  });

  it("copies a CLI command from the palette instead of running it", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    render(<Workspace source="demo" runs={await paletteIndex("demo")}><main /></Workspace>);
    openPalette();
    const dialog = within(await screen.findByRole("dialog"));
    await act(async () => {
      fireEvent.click(dialog.getAllByRole("option").find((o) => o.textContent!.includes("Cancel the running night shift"))!);
    });
    expect(writeText).toHaveBeenCalledWith(expect.stringMatching(/^noxx night-shift cancel /));
    expect(router.push).not.toHaveBeenCalled();
  });
});
