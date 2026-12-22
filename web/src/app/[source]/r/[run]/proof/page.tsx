import { notFound, redirect } from "next/navigation";
import { loadRun, parseSource } from "@/lib/server/runs";

export default async function ProofIndex({ params }: { params: Promise<{ source: string; run: string }> }) {
  const p = await params;
  const src = parseSource(p.source);
  const run = src ? await loadRun(src, decodeURIComponent(p.run)) : null;
  if (!src || !run) notFound();
  const pick = run.issues.find((i) => i.candidate) ?? run.issues[0];
  if (pick) redirect(`/${src}/r/${encodeURIComponent(run.id)}/proof/${pick.id}`);
  redirect(`/${src}/r/${encodeURIComponent(run.id)}`);
}
