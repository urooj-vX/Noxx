import { listRuns, loadRun } from "./runs";
import type { ProductOutcome, RunStatus, SourceId } from "@/lib/domain/model";

export interface PaletteRun {
  id: string;
  label: string | null;
  repoLabel: string;
  status: RunStatus;
  last: number | null;
  issues: { id: number; title: string | null; url: string | null; isGithub: boolean; productOutcome: ProductOutcome | null; hasProof: boolean }[];
}

export async function paletteIndex(source: SourceId): Promise<PaletteRun[]> {
  const runs = await listRuns(source);
  const full = await Promise.all(runs.map((r) => loadRun(source, r.id)));
  return runs.map((r, i) => ({
    id: r.id,
    label: r.label,
    repoLabel: r.repoLabel,
    status: r.status,
    last: r.last,
    issues: (full[i]?.issues ?? []).map((x) => ({ id: x.id, title: x.title, url: x.isGithub ? x.url : null, isGithub: x.isGithub, productOutcome: x.productOutcome, hasProof: x.stages.some((s) => s.checkpoint) })),
  }));
}
