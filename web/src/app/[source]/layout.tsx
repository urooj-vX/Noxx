import { isPublicDeployment } from "@/lib/public";
import { notFound } from "next/navigation";
import { Workspace } from "@/components/shell/workspace";
import { paletteIndex } from "@/lib/server/palette";
import { parseSource } from "@/lib/server/runs";

export const dynamic = "force-dynamic";

export default async function SourceLayout({ children, params }: { children: React.ReactNode; params: Promise<{ source: string }> }) {
  const src = parseSource((await params).source);
  if (!src) notFound();
  const runs = await paletteIndex(src);
  return (
    <Workspace source={src} runs={runs} publicSite={isPublicDeployment()}>
      {children}
    </Workspace>
  );
}
