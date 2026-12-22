import { LaunchForm } from "@/components/control/actions";
import { Details } from "@/components/ui/kit";
import { StatusGlyph } from "@/components/ui/status";
import type { PlanResult, PlanSummary } from "@/lib/server/control";

export const MODE: Record<PlanSummary["provider"]["mode"], string> = {
  disabled: "No model. Repair is not attempted; issues are reproduced only.",
  fixture: "Deterministic test fixture. No AI provider is called; results are labelled as fixture.",
  openrouter: "Real inference through OpenRouter (free models only, via Noxx's restricted broker).",
  gemini: "Real inference through Google Gemini's free tier (only when no billing is linked).",
};

function hours(s: number) {
  return s >= 3600 ? `${(s / 3600).toFixed(s % 3600 ? 1 : 0)} h` : `${Math.round(s / 60)} min`;
}

/** One plan, as the backend's load_plan read it: everything the operator approves by starting it. */
export function PlanCard({ p, token, disabledReason }: { p: PlanResult; token: string; disabledReason: string | null }) {
  return (
                  <div className="overflow-hidden rounded-lg border border-line bg-s1">
                    <div className="flex items-center gap-2.5 border-b border-line px-4 py-3">
                      <StatusGlyph kind={p.ok ? "finished" : "failed"} size={15} />
                      <span className="font-mono text-[13px] text-fg">{p.file}</span>
                      {p.ok && <span className="ml-auto text-[12px] text-fg-3">{p.fixture ? "Test fixture" : p.github}</span>}
                    </div>
                    {!p.ok ? (
                      <p className="px-4 py-3 text-[13px] text-bad">This plan does not validate: {p.error}</p>
                    ) : (
                      <div className="space-y-4 px-4 py-4">
                        <dl className="grid grid-cols-1 gap-x-6 gap-y-2.5 text-[13px] sm:grid-cols-2">
                          <div><dt className="label">Repository</dt><dd className="mt-0.5 text-fg">{p.fixture ? "Local fixture repository" : p.github} <span className="font-mono text-[12px] text-fg-3">@ {p.commit.slice(0, 10)}</span></dd></div>
                          <div><dt className="label">Mode</dt><dd className="mt-0.5 text-fg">{p.watch ? `Watch “${p.watch.label}” for ${hours(p.watch.duration_seconds ?? 0)}` : `Queue of ${p.issues.length} issue${p.issues.length === 1 ? "" : "s"}`}</dd></div>
                          <div className="sm:col-span-2"><dt className="label">Model</dt><dd className="mt-0.5 text-fg">{MODE[p.provider.mode]}{p.provider.model ? <span className="font-mono text-[12px] text-fg-3"> · {p.provider.model}</span> : null}</dd></div>
                          <div><dt className="label">Request budget</dt><dd className="mt-0.5 font-mono text-fg">{p.budget.max_requests ?? 20} per issue{p.budget.queue_max_requests != null ? ` · ${p.budget.queue_max_requests} per queue` : ""}</dd></div>
                          <div><dt className="label">Repair limits</dt><dd className="mt-0.5 font-mono text-fg">{p.max_repair_attempts} attempt{p.max_repair_attempts === 1 ? "" : "s"} · {hours(p.repair_seconds)} each</dd></div>
                          <div><dt className="label">Whole run stops after</dt><dd className="mt-0.5 font-mono text-fg">{hours(p.max_queue_seconds)}</dd></div>
                          <div><dt className="label">Code-quality gate</dt><dd className="mt-0.5 text-fg">{p.sonar ? (p.sonar.token?.present ? "SonarQube, token present" : "SonarQube, token file missing") : "Not configured; fixes are reported as reproduced only"}</dd></div>
                          {(p.provider.mode === "openrouter" || p.provider.mode === "gemini") && (
                            <div className="sm:col-span-2"><dt className="label">Provider key</dt><dd className={`mt-0.5 ${p.provider.key?.present && p.provider.key.owner_only ? "text-fg" : "text-bad"}`}>{!p.provider.key?.present ? "Key file missing" : p.provider.key.owner_only ? "Key file present and owner-only. Its contents are never read by this page." : "Key file is readable by others; chmod 600 it"}</dd></div>
                          )}
                        </dl>
                        <Details summary={`Issues and their pinned tests (${p.issues.length})`}>
                          <ul className="mt-1 space-y-2">
                            {p.issues.map((i) => (
                              <li key={i.number} className="rounded-md border border-line bg-canvas px-3 py-2 font-mono text-[12px]">
                                <span className="text-fg">#{i.number}</span> <span className="text-fg-3">reproducer</span> <span className="text-fg-2">{i.reproducer}</span>
                                {!i.harness_ok && <span className="text-bad"> · harness file missing</span>}
                                <div className="mt-1 break-all text-fg-3">tests: {i.tests.join(" ")}</div>
                              </li>
                            ))}
                          </ul>
                        </Details>
                        <LaunchForm
                          token={token}
                          plan={p.file}
                          queueId={p.queue_id}
                          disabledReason={disabledReason}
                        />
                      </div>
                    )}
                  </div>
  );
}
