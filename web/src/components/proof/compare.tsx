import { Lock } from "lucide-react";
import type { IssueView } from "@/lib/domain/model";
import { Hash } from "@/components/ui/copy";

function Terminal({ text, empty }: { text: string | null | undefined; empty: string }) {
  return text ? (
    <pre tabIndex={0} role="region" aria-label="Command output" className="max-h-[260px] min-h-[120px] overflow-auto rounded-md border border-line bg-canvas p-3 font-mono text-[11.5px] leading-relaxed text-fg-2">{text.trimEnd()}</pre>
  ) : (
    <div className="flex min-h-[120px] items-center justify-center rounded-md border border-dashed border-line text-[12.5px] text-fg-3">{empty}</div>
  );
}

function Exit({ rc, expectFail }: { rc: number | null | undefined; expectFail: boolean }) {
  if (rc == null) return <span className="shrink-0 font-mono text-[24px] font-medium leading-none text-fg-3">—</span>;
  const good = expectFail ? rc !== 0 : rc === 0;
  return (
    <span className={`shrink-0 whitespace-nowrap font-mono text-[24px] font-medium leading-none tabular ${rc === 0 ? "text-ok" : "text-bad"}`} aria-label={`exit code ${rc}${good ? ", as required" : ""}`}>
      exit {rc}
    </span>
  );
}

/** Baseline failure versus candidate result, joined by the identity of the one locked reproducer. */
export function BeforeAfter({ issue }: { issue: IssueView }) {
  const reproGuest = issue.proof.find((p) => p.key === "locked");
  const unchanged = issue.proof.find((p) => p.key === "integrity");
  return (
    <div className="grid grid-cols-1 gap-0 lg:grid-cols-[1fr_auto_1fr]">
      <section aria-label="Baseline" className="min-w-0 p-4">
        <div className="flex items-center justify-between">
          <span className="label">Before · original code</span>
          <Hash value={issue.baseline} className="text-[12px] text-fg-2" />
        </div>
        <div className="mt-3 flex items-baseline gap-3">
          <Exit rc={issue.baselineOutput?.rc} expectFail />
          <span className="text-[12.5px] text-fg-2">{issue.baselineOutput ? `Failed as expected: ${issue.expectedFailure ?? issue.baselineOutput.category ?? "failure"}` : "Not run"}</span>
        </div>
        <p className="mt-1 text-[12px] text-fg-3">The original test must fail here, or there is nothing to fix.</p>
        <div className="mt-3"><Terminal text={issue.baselineOutput?.tail} empty="No baseline run recorded" /></div>
      </section>

      <div className="relative flex items-center justify-center border-y border-line px-3 py-4 lg:w-[190px] lg:border-x lg:border-y-0 lg:py-0">
        <div className="flex flex-col items-center gap-2 text-center">
          <span className="flex size-9 items-center justify-center rounded-md border border-line-strong bg-s2"><Lock size={16} className="text-fg-2" /></span>
          <span className="label">Same reproducer</span>
          <span className="break-all font-mono text-[11.5px] text-fg-2">{issue.reproducerPath ?? "—"}</span>
          <Hash value={issue.reproducerSha256} len={12} className="text-[11px] text-fg-3" />
          <span className={`text-[11.5px] ${reproGuest?.state === "verified" ? "text-ok" : "text-fg-3"}`}>{reproGuest?.state === "verified" ? "✓ locked at triage, matched in guest" : "lock not verified yet"}</span>
          <span className={`text-[11.5px] ${unchanged?.state === "verified" ? "text-ok" : unchanged?.state === "failed" ? "text-bad" : "text-fg-3"}`}>
            {unchanged?.state === "verified" ? "✓ unchanged by the candidate" : unchanged?.state === "failed" ? "✗ modified by the candidate" : "Not checked yet: no candidate"}
          </span>
        </div>
      </div>

      <section aria-label="Candidate" className="min-w-0 p-4">
        <div className="flex items-center justify-between">
          <span className="label">After · proposed change</span>
          <Hash value={issue.candidate} className="text-[12px] text-fg-2" />
        </div>
        <div className="mt-3 flex items-baseline gap-3">
          <Exit rc={issue.candidateOutput?.reproRc} expectFail={false} />
          <span className="text-[12.5px] text-fg-2">
            {issue.candidateOutput ? (issue.candidateOutput.reproRc === 0 ? "Reproducer passes on the candidate" : "Reproducer still fails") : issue.candidate ? "Verification not recorded" : "No candidate to run"}
          </span>
        </div>
        <p className="mt-1 text-[12px] text-fg-3">
          Existing tests:{" "}
          {issue.candidateOutput?.testsRc == null ? "not run" : issue.candidateOutput.testsRc === 0 ? <span className="text-ok">pass (exit 0)</span> : <span className="text-bad">fail (exit {issue.candidateOutput.testsRc})</span>}
        </p>
        <div className="mt-3"><Terminal text={issue.candidateOutput?.reproTail} empty={issue.candidate ? "No verification output recorded" : "No change to test yet: the repair did not produce a candidate"} /></div>
      </section>
    </div>
  );
}
