import { parseSource, readReportArtifact } from "@/lib/server/runs";

export const dynamic = "force-dynamic";

/** Serves the backend's own morning report artifact (scrubbed of local paths). Only these two names exist. */
export async function GET(_req: Request, ctx: { params: Promise<{ source: string; run: string; name: string }> }) {
  const { source, run, name } = await ctx.params;
  const src = parseSource(source);
  const kind = name === "morning-report.md" ? "md" : name === "morning-report.json" ? "json" : null;
  if (!src || !kind) return new Response("not found", { status: 404 });
  const text = await readReportArtifact(src, run, kind);
  if (text == null) return new Response("This run has no backend-generated morning report.", { status: 404 });
  return new Response(text, {
    headers: {
      "Content-Type": kind === "md" ? "text/markdown; charset=utf-8" : "application/json; charset=utf-8",
      "Content-Disposition": `attachment; filename="${run}-${name}"`,
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}
