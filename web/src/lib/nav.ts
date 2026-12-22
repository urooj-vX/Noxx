import type { SourceId } from "@/lib/domain/model";

export type Dest = "mission" | "queue" | "replay" | "proof" | "brief" | "repositories" | "settings";

export const DESTS: { id: Dest; label: string; key: string; runScoped: boolean }[] = [
  { id: "mission", label: "Mission Control", key: "m", runScoped: true },
  { id: "queue", label: "Issue Queue", key: "q", runScoped: true },
  { id: "replay", label: "Execution Replay", key: "e", runScoped: true },
  { id: "proof", label: "Proof Engine", key: "p", runScoped: true },
  { id: "brief", label: "Morning Brief", key: "b", runScoped: true },
  { id: "repositories", label: "Repositories", key: "r", runScoped: false },
  { id: "settings", label: "Settings", key: "s", runScoped: false },
];

export function href(source: SourceId, dest: Dest, run?: string | null, issue?: number | null): string {
  const base = `/${source}`;
  if (dest === "repositories" || dest === "settings") return `${base}/${dest}`;
  if (!run) return base;
  const r = `${base}/r/${encodeURIComponent(run)}`;
  switch (dest) {
    case "mission":
      return r;
    case "queue":
      return issue != null ? `${r}/queue?issue=${issue}` : `${r}/queue`;
    case "replay":
      return `${r}/replay`;
    case "proof":
      return issue != null ? `${r}/proof/${issue}` : `${r}/proof`;
    case "brief":
      return `${r}/brief`;
  }
}

export function issueHref(source: SourceId, run: string, issue: number) {
  return `/${source}/r/${encodeURIComponent(run)}/issues/${issue}`;
}

/** Parses /<source>/r/<run>/<dest>... into its parts. */
export function parsePath(pathname: string): { run: string | null; dest: Dest } {
  const m = /^\/(?:live|demo)(?:\/r\/([^/]+)(?:\/([^/]+))?)?(?:\/([^/]+))?/.exec(pathname);
  if (!m) return { run: null, dest: "mission" };
  const run = m[1] ? decodeURIComponent(m[1]) : null;
  const seg = run ? m[2] : m[3];
  const dest: Dest = seg === "queue" || seg === "issues" ? "queue" : seg === "replay" ? "replay" : seg === "proof" ? "proof" : seg === "brief" ? "brief" : seg === "repositories" ? "repositories" : seg === "settings" ? "settings" : "mission";
  return { run, dest };
}
