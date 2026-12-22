/**
 * The setup steps a Mac needs before its first night shift, each with a check this server can run locally.
 *
 * Every check is read-only and local: the process platform, whether files exist, `gh auth status`, and whether a key
 * file exists with owner-only permissions. No key is ever read, no model is contacted and no VM is started. The
 * public site never reaches this module (every /live page is 404 there).
 */
import { stat } from "node:fs/promises";
import { join, resolve } from "node:path";
import { controlConfig, vmStatus } from "@/lib/server/control";
import { ghReady, providerKeys } from "@/lib/server/shift";
import type { WorkspaceMode } from "@/lib/server/mode";

export type SetupId = "mac" | "install" | "vm" | "start" | "github" | "model";
export type SetupStep = {
  id: SetupId;
  title: string;
  why: string;
  /** What to run in Terminal, from the Noxx folder. null when nothing needs running. */
  command: string | null;
  /** How the user can tell the step worked, in their own terminal. */
  doneWhen: string;
  done: boolean;
  optional: boolean;
  /** What this server found, in plain words. */
  found: string;
};

export const WORKSPACE_URL = "http://127.0.0.1:4400/live";
export const KEY_COMMAND = "mkdir -p -m 700 ~/.noxx-secrets && (umask 077; read -rs K; printf '%s\\n' \"$K\" > ~/.noxx-secrets/gemini.key) && chmod 600 ~/.noxx-secrets/gemini.key";

const isFile = (p: string) => stat(p).then((s) => s.isFile(), () => false);

/** The Noxx checkout this server belongs to: NOXX_HOME when execution control names one, else the folder above web/. */
function checkoutHome(): string {
  const cfg = controlConfig();
  return cfg.enabled ? cfg.home : resolve(process.cwd(), "..");
}

export type SetupFacts = { platform: string; arch: string; installed: boolean; vm: { vmctl: boolean; images: boolean }; control: boolean; loopback: boolean; gh: { ok: boolean; detail: string }; key: { gemini: boolean; openrouter: boolean; loose: boolean } };

export async function setupFacts(loopback: boolean): Promise<SetupFacts> {
  const home = checkoutHome();
  const [installed, vm, gh, keys] = await Promise.all([
    Promise.all([isFile(join(home, ".venv", "bin", "python")), isFile(join(home, "omega", "dist", "workflow.js"))]).then(([a, b]) => a && b),
    vmStatus(home),
    ghReady(),
    providerKeys(),
  ]);
  return {
    platform: process.platform,
    arch: process.arch,
    installed,
    vm: { vmctl: vm.vmctl, images: vm.images },
    control: controlConfig().enabled,
    loopback,
    gh,
    key: { gemini: keys.gemini.present && keys.gemini.ownerOnly, openrouter: keys.openrouter.present && keys.openrouter.ownerOnly, loose: (keys.gemini.present && !keys.gemini.ownerOnly) || (keys.openrouter.present && !keys.openrouter.ownerOnly) },
  };
}

/** The steps, in order, from the facts. Pure, so every state can be tested. */
export function setupSteps(f: SetupFacts): SetupStep[] {
  const mac = f.platform === "darwin" && f.arch === "arm64";
  const connected = f.control && f.loopback;
  return [
    {
      id: "mac",
      title: "Check this Mac",
      why: "Noxx runs every repair inside a disposable virtual machine, which needs macOS on Apple silicon. Setup also needs Python 3.11+, Node.js 22.18+ and git; the next step checks those for you.",
      command: "uname -m",
      doneWhen: "It prints arm64.",
      done: mac,
      optional: false,
      found: mac ? "This is an Apple silicon Mac." : `This server is running on ${f.platform}/${f.arch}. Noxx's virtual machines need macOS on Apple silicon.`,
    },
    {
      id: "install",
      title: "Install Noxx",
      why: "Installs the Noxx runtime, its workflow engine and this workspace into the folder you cloned. It needs no administrator rights and is safe to run again.",
      command: "scripts/noxx-setup",
      doneWhen: "It ends without a line starting with “Missing”.",
      done: f.installed,
      optional: false,
      found: f.installed ? "The runtime and the workflow engine are installed in this folder." : "The runtime is not installed in this folder yet.",
    },
    {
      id: "vm",
      title: "Build the disposable machines",
      why: "Builds the virtual-machine launcher and its two guest images. Every download is signature-checked and every file is compared with the hashes pinned in the repository.",
      command: "brew install gnupg && scripts/noxx-setup --vm",
      doneWhen: "Each line ends with “matches the pin”.",
      done: f.vm.vmctl && f.vm.images,
      optional: false,
      found: f.vm.vmctl && f.vm.images ? "The launcher and the pinned guest images are in place." : !f.vm.vmctl ? "The launcher has not been built yet." : "The launcher is built, but the pinned guest images are missing.",
    },
    {
      id: "start",
      title: "Open the connected workspace",
      why: "Starts this workspace with your Noxx runtime connected, so it can start, follow and cancel night shifts. It listens on this Mac only.",
      command: "scripts/noxx-start",
      doneWhen: `It prints “Noxx workspace: ${WORKSPACE_URL}”. Open that address and continue there.`,
      done: connected,
      optional: false,
      found: connected ? "This page is served by the connected workspace." : f.control ? "Execution control is on, but this page was not opened at 127.0.0.1, so it cannot start runs from here." : "This page is served without the runtime connected (for example by a plain npm run dev).",
    },
    {
      id: "github",
      title: "Sign in to GitHub",
      why: "Noxx reads repositories and issues through the GitHub CLI. It only reads: it never pushes, comments or opens pull requests.",
      command: "gh auth login",
      doneWhen: "gh auth status says you are logged in.",
      done: f.gh.ok,
      optional: false,
      found: f.gh.ok ? "The GitHub CLI is signed in." : f.gh.detail,
    },
    {
      id: "model",
      title: "Add a free model key",
      why: "Without a model, Noxx still reproduces and verifies issues but does not attempt repairs. Noxx uses free tiers only. For Google Gemini, use a key from a project with no billing account linked. The command reads the key without showing it and saves it readable by you only.",
      command: KEY_COMMAND,
      doneWhen: "Paste the key, press Return, and nothing is printed.",
      done: f.key.gemini || f.key.openrouter,
      optional: true,
      found: f.key.gemini || f.key.openrouter ? `A key file is in place and readable by you only (${[f.key.gemini && "Gemini", f.key.openrouter && "OpenRouter"].filter(Boolean).join(", ")}). Its contents are never read by this page.` : f.key.loose ? "A key file exists but other users can read it. Run chmod 600 on it." : "No model key file yet.",
    },
  ];
}

/** Why this page was opened, when the workspace's own state explains it better than the steps alone. */
export function modeNote(m: WorkspaceMode, from: string | undefined): string | null {
  if (m.kind === "unavailable") return `Noxx is connected to ${m.rootLabel}, but cannot open it: ${m.error}. Check that the folder exists and is yours, then start the workspace again.`;
  if (m.kind === "viewer") return "This workspace can show your runs but cannot start them: it was started without execution control. Start it with scripts/noxx-start to run night shifts from here.";
  if (from === "launch") return "A night shift can only be started from the connected workspace. Finish the steps below first.";
  return null;
}
