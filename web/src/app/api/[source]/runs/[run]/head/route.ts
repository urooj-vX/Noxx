import { parseSource, runHead } from "@/lib/server/runs";

export const dynamic = "force-dynamic";

export async function GET(_req: Request, ctx: { params: Promise<{ source: string; run: string }> }) {
  const { source, run } = await ctx.params;
  const src = parseSource(source);
  const head = src ? await runHead(src, run) : null;
  if (!head) return Response.json({ error: "not found" }, { status: 404 });
  return Response.json(head, { headers: { "Cache-Control": "no-store" } });
}
