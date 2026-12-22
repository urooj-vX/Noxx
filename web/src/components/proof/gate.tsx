import type { IssueView } from "@/lib/domain/model";
import { Hash } from "@/components/ui/copy";
import { Field } from "@/components/ui/kit";
import { StatusMark } from "@/components/ui/status";

const METRIC: Record<string, string> = { new_coverage: "Coverage on new code", new_duplicated_lines_density: "Duplication on new code", new_violations: "New issues", new_security_hotspots_reviewed: "Hotspots reviewed", new_reliability_rating: "Reliability rating", new_security_rating: "Security rating", new_maintainability_rating: "Maintainability rating" };

export function QualityGate({ issue }: { issue: IssueView }) {
  const g = issue.sonar;
  if (!g) return <p className="px-4 py-8 text-center text-[13px] text-fg-3">No SonarQube result is recorded for this issue. A gate is never shown as passed without one.</p>;
  const kind = g.status === "OK" && g.boundToCandidate ? "verified" : g.status === "FAILED" || g.status === "ERROR" ? "failed" : g.status === "NOT_EVALUATED" ? "pending" : "attention";
  return (
    <div className="grid grid-cols-1 gap-4 p-4 lg:grid-cols-[320px_1fr]">
      <div>
        <div className="flex items-center gap-2">
          <StatusMark kind={kind} size="md">{g.status === "OK" ? (g.boundToCandidate ? "Quality gate passed" : "Gate passed on another revision") : g.status === "NOT_EVALUATED" ? "Quality gate not evaluated" : g.status === "FAILED" ? "Quality gate failed" : g.status === "ERROR" ? "Quality gate errored" : `Quality gate ${g.status.toLowerCase()}`}</StatusMark>
          {g.status === "OK" && <span className={`text-[12px] ${g.boundToCandidate ? "text-ok" : "text-warn"}`}>{g.boundToCandidate ? "bound to this candidate" : "not bound to this candidate"}</span>}
        </div>
        {g.reason && <p className="mt-2 text-[12.5px] text-fg-2">{g.reason}</p>}
        <dl className="mt-3 divide-y divide-line/60">
          <Field label="Candidate"><Hash value={g.candidate} len={12} /></Field>
          <Field label="Analysis"><Hash value={g.analysisId} len={13} /></Field>
          <Field label="Compute task"><Hash value={g.ceTaskId} len={13} /></Field>
          <Field label="Project" mono>{g.projectKey ?? "—"}</Field>
          {g.baseline && <Field label="Baseline analysis">{g.baseline.status ?? "—"} · <Hash value={g.baseline.revision} /></Field>}
        </dl>
      </div>
      <div className="min-w-0">
        {g.conditions.length ? (
          <table className="w-full text-[12.5px]">
            <thead>
              <tr className="border-b border-line text-left">
                <th className="label py-2 font-normal">Condition</th>
                <th className="label py-2 text-right font-normal">Actual</th>
                <th className="label py-2 text-right font-normal">Threshold</th>
                <th className="label py-2 text-right font-normal">Status</th>
              </tr>
            </thead>
            <tbody>
              {g.conditions.map((c) => (
                <tr key={c.metric} className="border-b border-line/60">
                  <td className="py-2 text-fg">{METRIC[c.metric] ?? c.metric}<span className="ml-2 font-mono text-[11px] text-fg-3">{c.metric}</span></td>
                  <td className="py-2 text-right font-mono tabular text-fg-2">{c.actual ?? "—"}</td>
                  <td className="py-2 text-right font-mono tabular text-fg-3">{c.comparator === "LT" ? "≥" : c.comparator === "GT" ? "≤" : c.comparator} {c.threshold ?? ""}</td>
                  <td className="py-2 text-right"><span className="inline-flex justify-end"><StatusMark kind={c.status === "OK" ? "verified" : "failed"}>{c.status === "OK" ? "Pass" : c.status}</StatusMark></span></td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <p className="text-[12.5px] text-fg-3">No gate conditions recorded.</p>
        )}
        <p className="mt-3 font-mono text-[11px] text-fg-3">Source: issues/{issue.id}/stages/verify.json › outputs.gates.sonar_quality_gate</p>
      </div>
    </div>
  );
}
