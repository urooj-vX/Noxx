import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { homePaths } from "@/lib/home";
import { isConnected, modeFrom, runtimeInstalled } from "@/lib/server/mode";

const state = {
  none: { id: "live" as const, configured: false as const },
  broken: { id: "live" as const, configured: true as const, available: false as const, error: "ENOENT", rootLabel: "~/runs" },
  ok: { id: "live" as const, configured: true as const, available: true as const, rootLabel: "~/runs", root: "/x/runs" },
};

describe("workspace mode", () => {
  it("names each of the five situations, with the public site taking precedence", () => {
    expect(modeFrom({ publicSite: true, controlEnabled: true, state: state.ok, installed: true })).toEqual({ kind: "public" });
    expect(modeFrom({ publicSite: false, controlEnabled: false, state: state.none, installed: false })).toEqual({ kind: "disconnected", installed: false });
    expect(modeFrom({ publicSite: false, controlEnabled: false, state: state.none, installed: true })).toEqual({ kind: "disconnected", installed: true });
    expect(modeFrom({ publicSite: false, controlEnabled: false, state: state.broken, installed: true })).toEqual({ kind: "unavailable", rootLabel: "~/runs", error: "ENOENT" });
    expect(modeFrom({ publicSite: false, controlEnabled: false, state: state.ok, installed: true })).toEqual({ kind: "viewer", rootLabel: "~/runs" });
    expect(modeFrom({ publicSite: false, controlEnabled: true, state: state.ok, installed: true })).toEqual({ kind: "control", rootLabel: "~/runs" });
  });

  it("is 'connected' only when a runs directory is really being read", () => {
    expect(isConnected({ kind: "control", rootLabel: "" })).toBe(true);
    expect(isConnected({ kind: "viewer", rootLabel: "" })).toBe(true);
    expect(isConnected({ kind: "disconnected", installed: true })).toBe(false);
    expect(isConnected({ kind: "unavailable", rootLabel: "", error: "x" })).toBe(false);
    expect(isConnected({ kind: "public" })).toBe(false);
  });

  it("detects an installed runtime from the checkout's own .venv and Omega build only", () => {
    const root = mkdtempSync(join(tmpdir(), "noxx-mode-"));
    try {
      const web = join(root, "web");
      mkdirSync(web);
      return (async () => {
        expect(await runtimeInstalled(web)).toBe(false);
        mkdirSync(join(root, ".venv", "bin"), { recursive: true });
        writeFileSync(join(root, ".venv", "bin", "python"), "");
        expect(await runtimeInstalled(web)).toBe(false); // Omega not built yet
        mkdirSync(join(root, "omega", "dist"), { recursive: true });
        writeFileSync(join(root, "omega", "dist", "workflow.js"), "");
        expect(await runtimeInstalled(web)).toBe(true);
      })().finally(() => rmSync(root, { recursive: true, force: true }));
    } catch (e) {
      rmSync(root, { recursive: true, force: true });
      throw e;
    }
  });
});

describe("home entry paths", () => {
  const tour = "/tour";
  const guide = "https://example.invalid/guide";
  it("path A is always the recorded tour, and needs nothing", () => {
    for (const v of [{ kind: "public" as const }, { kind: "first-time" as const, canStart: false }, { kind: "returning" as const, status: "x" }]) {
      expect(homePaths(v, tour, guide).explore.cta).toEqual({ label: "Start the tour", href: tour });
    }
  });
  it("a first-time visitor on a Mac without a workspace is offered guided setup", () => {
    const a = homePaths({ kind: "first-time", canStart: false }, tour, guide);
    expect(a.own.cta).toEqual({ label: "Set up Noxx on this Mac", href: "/live/setup" });
    expect(a.header.href).toBe("/live/setup");
  });
  it("with execution control on, the next step is the first shift, not setup", () => {
    expect(homePaths({ kind: "first-time", canStart: true }, tour, guide).own.cta).toEqual({ label: "Start your first night shift", href: "/live/launch" });
  });
  it("a returning user goes straight back to their workspace, with the latest status", () => {
    const a = homePaths({ kind: "returning", status: "Latest shift: Fix verified." }, tour, guide);
    expect(a.own.cta).toEqual({ label: "Open your workspace", href: "/live" });
    expect(a.own.body).toBe("Latest shift: Fix verified.");
  });
  it("the public site never links the workspace; its second path is the external guide", () => {
    const a = homePaths({ kind: "public" }, tour, guide);
    expect([a.explore.cta, a.own.cta, a.header].some((x) => x.href.startsWith("/live"))).toBe(false);
    expect(a.own.cta).toEqual({ label: "Read the setup guide", href: guide, external: true });
  });
});
