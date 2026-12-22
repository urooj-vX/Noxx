import { stat } from "node:fs/promises";
import { join } from "node:path";
import { controlConfig } from "@/lib/server/control";
import { sourceState, type SourceState } from "@/lib/server/runs";
import { isPublicDeployment } from "@/lib/public";

/**
 * What the local workspace (/live) is connected to. Every workspace page explains itself from this one value, so the
 * same server never describes its own capabilities two different ways.
 *
 * - public:       the public, read-only website. /live does not exist there.
 * - control:      started with scripts/noxx-start: reads runs and can start, cancel and authorize (loopback only).
 * - viewer:       NOXX_RUNS_DIR is set but execution control is off: runs can be watched, not started.
 * - unavailable:  NOXX_RUNS_DIR is set but cannot be opened.
 * - disconnected: no runtime at all, typically a plain `npm run dev`.
 */
export type WorkspaceMode =
  | { kind: "public" }
  | { kind: "control"; rootLabel: string }
  | { kind: "viewer"; rootLabel: string }
  | { kind: "unavailable"; rootLabel: string; error: string }
  | { kind: "disconnected"; installed: boolean };

export function modeFrom({ publicSite, controlEnabled, state, installed }: { publicSite: boolean; controlEnabled: boolean; state: SourceState; installed: boolean }): WorkspaceMode {
  if (publicSite) return { kind: "public" };
  if (!state.configured) return { kind: "disconnected", installed };
  if (!state.available) return { kind: "unavailable", rootLabel: state.rootLabel, error: state.error };
  return controlEnabled ? { kind: "control", rootLabel: state.rootLabel } : { kind: "viewer", rootLabel: state.rootLabel };
}

/**
 * Whether the Noxx checkout this server runs from (web/ is its working directory) has the runtime installed, i.e.
 * scripts/noxx-setup has run. A local, read-only check of two files; it never looks anywhere else on the machine.
 */
export async function runtimeInstalled(webDir = process.cwd()): Promise<boolean> {
  const isFile = (p: string) => stat(p).then((s) => s.isFile(), () => false);
  return (await isFile(join(webDir, "..", ".venv", "bin", "python"))) && (await isFile(join(webDir, "..", "omega", "dist", "workflow.js")));
}

export async function workspaceMode(): Promise<WorkspaceMode> {
  const publicSite = isPublicDeployment();
  return modeFrom({ publicSite, controlEnabled: controlConfig().enabled, state: await sourceState("live"), installed: !publicSite && (await runtimeInstalled()) });
}

/** True when /live is reading a real runs directory, so "Live" is an honest label. */
export const isConnected = (m: WorkspaceMode) => m.kind === "control" || m.kind === "viewer";
