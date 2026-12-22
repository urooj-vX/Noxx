// @vitest-environment jsdom
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import "./setup";
import { SETUP_STEPS, WorkspaceSetup, WORKSPACE_URL } from "@/components/shell/setup";
import type { WorkspaceMode } from "@/lib/server/mode";

const current = () => screen.getAllByRole("listitem").find((li) => li.getAttribute("aria-current") === "step");

describe("workspace setup", () => {
  it("a checkout without the runtime starts at step 1", () => {
    render(<WorkspaceSetup mode={{ kind: "disconnected", installed: false }} where="workspace" />);
    expect(screen.getByRole("status").textContent).toContain("isn't installed in this folder yet");
    expect(current()?.textContent).toContain(SETUP_STEPS[0]!.title);
  });

  it("an installed runtime started the wrong way is told to use noxx-start (step 3)", () => {
    render(<WorkspaceSetup mode={{ kind: "disconnected", installed: true }} where="workspace" />);
    expect(screen.getByRole("status").textContent).toMatch(/started without the runtime.*scripts\/noxx-start/s);
    expect(current()?.textContent).toContain("Start your workspace");
  });

  it("an unreadable runs folder says which folder, and why", () => {
    render(<WorkspaceSetup mode={{ kind: "unavailable", rootLabel: "~/.noxx-dev/runs", error: "EACCES" }} where="workspace" />);
    expect(screen.getByRole("status").textContent).toMatch(/~\/\.noxx-dev\/runs could not be opened \(EACCES\)/);
  });

  it("a watch-only workspace explains why it can't start runs", () => {
    render(<WorkspaceSetup mode={{ kind: "viewer", rootLabel: "~/runs" }} where="launch" />);
    expect(screen.getByRole("status").textContent).toMatch(/can watch runs, but not start them/);
  });

  it("execution control on a non-loopback host points to the 127.0.0.1 address", () => {
    render(<WorkspaceSetup mode={{ kind: "control", rootLabel: "~/runs" }} where="launch" loopback={false} />);
    expect(screen.getByRole("link", { name: WORKSPACE_URL }).getAttribute("href")).toBe(WORKSPACE_URL);
  });

  it("every step says why it is needed, gives a copyable command and says how to check it worked", () => {
    render(<WorkspaceSetup mode={{ kind: "disconnected", installed: false }} where="workspace" />);
    for (const s of SETUP_STEPS) {
      const li = screen.getAllByRole("listitem").find((l) => l.querySelector("h3")?.textContent?.includes(s.title))!;
      expect(li.textContent).toContain(s.why);
      expect(li.querySelector("button[aria-label^='Copy command']")).toBeTruthy();
      expect(li.textContent).toContain("Check:");
    }
  });

  it("the key-saving command never echoes the key and writes it owner-only", () => {
    render(<WorkspaceSetup mode={{ kind: "disconnected", installed: false }} where="workspace" />);
    const cmd = [...document.querySelectorAll("code")].map((c) => c.textContent ?? "").find((t) => t.includes("gemini.key"))!;
    expect(cmd).toMatch(/read -rs K/);
    expect(cmd).toMatch(/umask 077/);
    expect(cmd).toMatch(/chmod 600/);
    expect(cmd).not.toMatch(/echo \$K|AIza/);
  });
});
