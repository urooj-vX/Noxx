"use client";

import Link from "next/link";
import { Monogram } from "@/components/ui/brand";

/**
 * Any page that fails while reading a run (an unreadable file, a malformed record). It says so plainly, offers a retry
 * and a way out, and shows only the opaque digest: never the error message, which can contain local paths.
 */
export default function ErrorPage({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  return (
    <main role="alert" className="flex min-h-dvh flex-col items-center justify-center gap-4 bg-canvas p-6 text-center">
      <Monogram size={32} />
      <h1 className="text-[18px] font-semibold">This page couldn&apos;t be shown</h1>
      <p className="max-w-sm text-[13px] text-fg-2">Noxx couldn&apos;t read what this page needs. Nothing was changed. If a run is in progress, it keeps running; try again in a moment.</p>
      {error.digest && <p className="font-mono text-[11.5px] text-fg-3">Reference {error.digest}</p>}
      <div className="flex gap-2">
        <button type="button" onClick={reset} className="inline-flex h-8 items-center rounded-md bg-accent px-3 text-[13px] font-medium text-accent-ink hover:brightness-110">Try again</button>
        <Link href="/" className="inline-flex h-8 items-center rounded-md border border-line bg-s2 px-3 text-[13px] hover:bg-s3">Home</Link>
        <Link href="/demo" className="inline-flex h-8 items-center rounded-md border border-line bg-s2 px-3 text-[13px] hover:bg-s3">Recorded runs</Link>
      </div>
    </main>
  );
}
