/**
 * Reads the exact before/after file contents of a candidate from the run's repository and checks each one
 * against the SHA-256 the backend sealed in the repair record. The diff shown to a user is therefore
 * reconstructed evidence that is either verified or flagged, never an unverified claim.
 * git runs with a fixed argument vector (no shell), a timeout and an output cap.
 */
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";

const REV = /^[0-9a-f]{40}$/;
const SAFE_PATH = /^(?!\/)(?!.*(?:^|\/)\.\.(?:\/|$))[A-Za-z0-9._\-/ ]{1,300}$/;
const MAX_BYTES = 512 * 1024;

export type BlobSide = { sha256: string | null; expected: string | null; verified: boolean; text: string | null; missing: boolean };
export type CandidateFile = { path: string; before: BlobSide; after: BlobSide; binary: boolean };
export type CandidateFiles = {
  method: string;
  baseline: string;
  candidate: string;
  files: CandidateFile[];
  error?: string;
};

function git(repo: string, args: string[]): Promise<Buffer | null> {
  return new Promise((resolve) => {
    execFile(
      "git",
      ["-C", repo, "-c", "core.fsmonitor=false", "-c", "safe.directory=*", ...args],
      { encoding: "buffer", timeout: 10_000, maxBuffer: MAX_BYTES, env: { PATH: process.env.PATH ?? "/usr/bin:/bin", GIT_CONFIG_NOSYSTEM: "1", HOME: "/nonexistent" } as unknown as NodeJS.ProcessEnv },
      (err: Error | null, stdout: Buffer) => resolve(err ? null : stdout),
    );
  });
}

export async function readCandidateFiles(
  repo: string,
  baseline: string,
  candidate: string,
  record: Record<string, { before_sha256?: string | null; after_sha256?: string | null }>,
): Promise<CandidateFiles> {
  const method = "git cat-file of each changed path at the baseline and candidate commits; SHA-256 compared with stages/repair.json";
  if (!REV.test(baseline) || !REV.test(candidate)) return { method, baseline, candidate, files: [], error: "invalid revision" };
  const files: CandidateFile[] = [];
  for (const [path, want] of Object.entries(record)) {
    if (!SAFE_PATH.test(path)) continue;
    const side = async (rev: string, expected: string | null | undefined): Promise<BlobSide> => {
      const buf = await git(repo, ["cat-file", "blob", `${rev}:${path}`]);
      if (!buf) return { sha256: null, expected: expected ?? null, verified: expected == null, text: null, missing: true };
      const sha = createHash("sha256").update(buf).digest("hex");
      return { sha256: sha, expected: expected ?? null, verified: expected != null && sha === expected, text: buf.includes(0) ? null : buf.toString("utf8"), missing: false };
    };
    const before = await side(baseline, want.before_sha256);
    const after = await side(candidate, want.after_sha256);
    files.push({ path, before, after, binary: (!before.missing && before.text === null) || (!after.missing && after.text === null) });
  }
  return { method, baseline, candidate, files };
}
