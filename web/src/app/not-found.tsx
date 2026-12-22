import Link from "next/link";
import { Monogram } from "@/components/ui/brand";

export default function NotFound() {
  return (
    <main className="flex min-h-dvh flex-col items-center justify-center gap-4 bg-canvas p-6 text-center">
      <Monogram size={32} />
      <h1 className="text-[18px] font-semibold">Nothing recorded here</h1>
      <p className="max-w-sm text-[13px] text-fg-2">There is no run or issue at this address. The link may be mistyped, or the run may have been removed. Nothing is shown in its place.</p>
      <div className="flex gap-2">
        <Link href="/" className="inline-flex h-8 items-center rounded-md border border-line bg-s2 px-3 text-[13px] hover:bg-s3">Home</Link>
        <Link href="/demo" className="inline-flex h-8 items-center rounded-md border border-line bg-s2 px-3 text-[13px] hover:bg-s3">Recorded runs</Link>
      </div>
    </main>
  );
}
