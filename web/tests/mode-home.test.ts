import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { homeActions } from "@/lib/home";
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
  const demo = "/demo/r/featured";
  const guide = "https://example.invalid/guide";
  it("a first-time visitor sees the recording first, and setup second", () => {
    const a = homeActions({ kind: "first-time", canStart: false }, demo, guide);
    expect(a.primary).toEqual({ label: "Watch a recorded run", href: demo });
    expect(a.secondary).toEqual({ label: "Set up on your Mac", href: "/live" });
  });
  it("with execution control on, the next step is the first shift, not setup", () => {
    expect(homeActions({ kind: "first-time", canStart: true }, demo, guide).secondary).toEqual({ label: "Start your first shift", href: "/live/launch" });
  });
  it("a returning user goes straight back to their latest run", () => {
    const a = homeActions({ kind: "returning", latestHref: "/live/r/night-1" }, demo, guide);
    expect(a.primary).toEqual({ label: "Open workspace", href: "/live/r/night-1" });
    expect(a.header).toEqual(a.primary);
  });
  it("the public site never links the workspace; its second path is the external guide", () => {
    const a = homeActions({ kind: "public" }, demo, guide);
    expect([a.primary, a.secondary, a.header].some((x) => x.href.startsWith("/live"))).toBe(false);
    expect(a.secondary).toEqual({ label: "Run it on your Mac", href: guide, external: true });
  });
});
