import { ArrowRight, Info } from "lucide-react";
import Link from "next/link";
import { SCREEN_GUIDE, type ScreenId } from "@/lib/guide";
import { href } from "@/lib/nav";
import type { SourceId } from "@/lib/domain/model";

/** One quiet line under the top bar: what this screen is, why it matters, and the next useful place to go. */
export function ScreenGuide({ screen, source, run }: { screen: ScreenId; source: SourceId; run: string }) {
  const g = SCREEN_GUIDE[screen];
  return (
    <aside aria-label="About this screen" className="no-print flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-line bg-s1/40 px-5 py-2 text-[12.5px]">
      <Info size={13} className="shrink-0 text-fg-3" aria-hidden />
      <p className="min-w-0 flex-1 text-fg-3">
        <span className="text-fg-2">{g.what}</span> {g.why}
      </p>
      <Link href={href(source, g.next.dest, run)} className="group inline-flex shrink-0 items-center gap-1 text-fg-2 hover:text-fg">
        <span className="sr-only">Next: </span>
        {g.next.label}
        <ArrowRight size={13} aria-hidden className="transition-transform group-hover:translate-x-0.5" />
      </Link>
    </aside>
  );
}
