/**
 * Pure derivation from raw backend artifacts to the view model. No I/O, no clocks except RawRun.now,
 * so every rule here is unit-tested against recorded runs.
 */
import type {
  AttemptView,
  AttentionItem,
  EventCategory,
  InferenceClass,
  IssueView,
  ProductOutcome,
  ProofItem,
  ProofState,
  RunListItem,
  RunStatus,
  RunView,
  SealState,
  SonarGateView,
  StageName,
  StageStatus,
  StageView,
  TimelineItem,
} from "./model";
import { STAGES } from "./model";
import type { RawEvent, RawIssue, RawRun, RawStage } from "./raw";

/** A live run with no recorded activity for this long is shown as stale rather than running. */
export const STALE_AFTER_S = 15 * 60;

type Obj = Record<string, unknown>;
const obj = (v: unknown): Obj | null => (v && typeof v === "object" && !Array.isArray(v) ? (v as Obj) : null);
const s = (v: unknown): string | null => (typeof v === "string" ? v : null);
const n = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const b = (v: unknown): boolean | null => (typeof v === "boolean" ? v : null);
const arr = (v: unknown): unknown[] => (Array.isArray(v) ? v : []);

export function short(sha: string | null | undefined, len = 7): string {
  return sha ? sha.slice(0, len) : "—";
}

export function inferenceOf(providerMode: string | null | undefined, real: boolean | null | undefined): InferenceClass {
  if (real === true) return "real";
  if (providerMode === "fixture" || providerMode === "fake") return "fixture";
  if (providerMode === "disabled" || providerMode === "none") return "none";
  if (providerMode && real === false) return "fixture";
  return "unknown";
}

function productOutcome(v: unknown): ProductOutcome | null {
  return v === "reproduced and fixed" || v === "reproduced only" || v === "couldn't reproduce" ? v : null;
}

// ───────────────────────────── stages ─────────────────────────────

function lastOmegaSteps(events: RawEvent[], issue: number): Record<string, string> | null {
  for (let i = events.length - 1; i >= 0; i--) {
    const e = events[i]!;
    if (e.event === "omega_run_finished" && e["issue"] === issue) {
      const out: Record<string, string> = {};
      for (const step of arr(e["steps"])) {
        const pair = arr(step);
        if (typeof pair[0] === "string" && typeof pair[1] === "string") out[pair[0]] = pair[1];
      }
      return out;
    }
  }
  return null;
}

/** Times at which a resumed driver started (crash or operator restart), in order. */
function resumedStarts(events: RawEvent[]): number[] {
  return events.filter((e) => e.event === "driver_started" && e["resumed"] === true).map((e) => e.t);
}

/** Ordinal string order (UTF-16 code units), the same as Array.prototype.sort's default, stated explicitly. */
const byCodeUnit = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0);

function issueActive(events: RawEvent[], issue: number): boolean {
  let active = false;
  for (const e of events) {
    if (e["issue"] === issue && ["omega_run_started", "omega_continue", "omega_reattach", "omega_rerun_after_authorization"].includes(e.event)) active = true;
    if (e["issue"] === issue && ["omega_run_finished", "issue_blocked_needs_operator", "issue_failed_before_outcome"].includes(e.event)) active = false;
  }
  return active;
}

function stageViews(raw: RawRun, issue: RawIssue, driverAlive: boolean, excluded: string[] = []): StageView[] {
  const steps = lastOmegaSteps(raw.events, issue.n);
  const resumes = resumedStarts(raw.events);
  const reproduced = s(obj(issue.stages.reproduce?.outputs)?.["reproduction_status"]);
  const report = issue.report;
  const active = issueActive(raw.events, issue.n) && driverAlive;
  const lastAttempt = issue.attempts[issue.attempts.length - 1];
  const views: StageView[] = [];
  let prevDone: number | null = issue.dispatch[0]?.t ? Date.parse(issue.dispatch[0].t) / 1000 : null;
  let runningAssigned = false;

  for (const name of STAGES) {
    const rec = issue.stages[name];
    const path = `issues/${issue.n}/stages/${name}.json`;
    if (!rec && excluded.includes(path)) {
      views.push({ name, status: "failed", note: `${raw.seals[path] === "unreadable" ? "Record unreadable" : "Record failed its seal"}; excluded from every claim`, checkpoint: null, startedAt: null, durationS: null, reusedAfterRestart: false, vmRuns: [] });
      continue;
    }
    if (rec) {
      const prevName = STAGES[STAGES.indexOf(name) - 1];
      const prevRec = prevName ? issue.stages[prevName] : undefined;
      const chainOk = prevName ? !!prevRec && rec.prev_record_sha256 === prevRec.record_sha256 : rec.prev_record_sha256 == null;
      const startedAt = prevDone;
      const vmRuns = arr(obj(rec.provenance)?.["vm_runs"]).filter((x): x is string => typeof x === "string");
      // A checkpoint written before a resumed driver start was reused by that restart, not executed again.
      const reused = resumes.some((t) => t > rec.completed_at);
      views.push({
        name,
        status: "completed",
        note: stageCompletedNote(name, rec),
        checkpoint: {
          stage: name,
          completedAt: rec.completed_at,
          recordSha256: rec.record_sha256 ?? null,
          prevRecordSha256: rec.prev_record_sha256 ?? null,
          chainOk,
          seal: raw.seals[path] ?? "absent",
        },
        startedAt,
        durationS: startedAt != null ? Math.max(0, rec.completed_at - startedAt) : null,
        reusedAfterRestart: reused,
        vmRuns,
      });
      prevDone = rec.completed_at;
      continue;
    }
    let status: StageStatus = "pending";
    let note = "Not started";
    const step = steps?.[name];
    if ((name === "repair" || name === "verify") && reproduced && reproduced !== "reproduced") {
      status = "skipped";
      note = "Not run: the defect was not reproduced";
    } else if (name === "repair" && report?.outcome === "REPAIR_BLOCKED" && !lastAttempt) {
      status = "blocked";
      note = s(report.reason) ?? "Repair not attempted";
    } else if (name === "verify" && views.some((v) => v.status === "blocked" || v.status === "interrupted" || v.status === "failed")) {
      status = "skipped";
      note = "Waits for a repair candidate";
    } else if (name === "repair" && lastAttempt && (lastAttempt.finished?.status !== "completed" || !lastAttempt.finished)) {
      const st = lastAttempt.finished?.status ?? null;
      if (active && !runningAssigned && !lastAttempt.finished) {
        status = "running";
        note = `Attempt ${lastAttempt.attempt} in progress`;
        runningAssigned = true;
      } else {
        status = st === "interrupted" || !st ? "interrupted" : st === "provider_rate_limited" || st === "request_budget_exhausted" ? "blocked" : "failed";
        note = st
          ? `Attempt ${lastAttempt.attempt} ended '${st}'${lastAttempt.replay ? "; replay authorized" : "; replay needs operator authorization"}`
          : `Attempt ${lastAttempt.attempt} started and never finished (uncertain)`;
      }
    } else if (step === "failed") {
      status = "failed";
      note = "Omega recorded this step as failed";
    } else if (active && !runningAssigned) {
      status = "running";
      note = "In progress";
      runningAssigned = true;
    }
    views.push({ name, status, note, checkpoint: null, startedAt: status === "running" ? prevDone : null, durationS: null, reusedAfterRestart: false, vmRuns: [] });
  }
  return views;
}

function stageCompletedNote(name: StageName, rec: RawStage): string {
  const o = rec.outputs;
  switch (name) {
    case "triage":
      return o["accepted"] === true ? "Accepted; reproducer locked" : "Triage recorded";
    case "reproduce":
      return o["reproduction_status"] === "reproduced" ? `Reproduced (${s(o["failure_category"]) ?? "failure"})` : `Not reproduced (${s(o["reproduction_status"]) ?? "unknown"})`;
    case "repair": {
      const files = arr(o["changed"]).length;
      return o["candidate"] ? `Candidate built; ${files} file${files === 1 ? "" : "s"} changed` : `No candidate (${s(o["candidate_status"]) ?? "unknown"})`;
    }
    case "verify":
      return s(o["product_outcome"]) ?? "Verified";
  }
}

// ───────────────────────────── proof ─────────────────────────────

function gateState(v: unknown): ProofState {
  return v === true ? "verified" : v === false ? "failed" : "not_evaluated";
}

function sonarView(gate: Obj | null, sonarEnabled: boolean | null): SonarGateView | null {
  if (!gate) return sonarEnabled === false ? { status: "NOT_EVALUATED", candidate: null, boundToCandidate: false, analysisId: null, ceTaskId: null, projectKey: null, baseline: null, conditions: [], reason: "SonarQube is disabled in this run's plan" } : null;
  const base = obj(gate["baseline_analysis"]);
  const candidate = s(gate["candidate"]);
  const analysisRevision = s(gate["analysis_revision"]);
  return {
    status: s(gate["status"]) ?? "INCOMPLETE",
    candidate,
    boundToCandidate: !!candidate && analysisRevision === candidate,
    analysisId: s(gate["analysis_id"]),
    ceTaskId: s(gate["ce_task_id"]),
    projectKey: s(gate["gate_project_key"]) ?? s(gate["project_key"]),
    baseline: base ? { analysisId: s(base["analysis_id"]), revision: s(base["revision"]), status: s(base["status"]) } : null,
    conditions: arr(gate["conditions"]).map((c) => {
      const o = obj(c) ?? {};
      return { metric: s(o["metricKey"]) ?? "?", status: s(o["status"]) ?? "?", actual: s(o["actualValue"]), comparator: s(o["comparator"]), threshold: s(o["errorThreshold"]) };
    }),
    reason: s(gate["reason"]),
  };
}

function proofItems(issue: RawIssue, sonar: SonarGateView | null): ProofItem[] {
  const tri = issue.stages.triage?.outputs;
  const rep = issue.stages.reproduce?.outputs;
  const fix = issue.stages.repair?.outputs;
  const ver = issue.stages.verify?.outputs;
  const gates = obj(ver?.["gates"]);
  const P = `issues/${issue.n}/stages`;
  const items: ProofItem[] = [];

  items.push({
    key: "reproduced",
    title: "Original defect reproduced",
    state: !rep ? "not_evaluated" : rep["baseline_failed"] === true && rep["reproduction_status"] === "reproduced" && rep["expected_failure_matched"] !== false ? "verified" : "failed",
    detail: !rep ? "No reproduce checkpoint" : rep["reproduction_status"] === "reproduced" ? `The reproducer failed on the baseline with the expected ${s(rep["expected_failure"]) ?? "failure"}` : `Reproduction status: ${s(rep["reproduction_status"]) ?? "unknown"}`,
    source: `${P}/reproduce.json › outputs.reproduction_status, baseline_failed, expected_failure_matched`,
    facts: rep ? [
      { label: "Exit code", value: String(n(rep["rc"]) ?? "—"), mono: true },
      { label: "Failure", value: s(rep["failure_category"]) ?? "—" },
      { label: "VM run", value: s(rep["vm_run"]) ?? "—", mono: true },
    ] : [],
  });

  const hostSha = s(tri?.["reproducer_sha256"]);
  const guestSha = s(rep?.["reproducer_sha256_in_guest"]);
  items.push({
    key: "locked",
    title: "Original reproducer locked",
    state: !tri ? "not_evaluated" : !rep ? "incomplete" : hostSha && guestSha && hostSha === guestSha && rep["reproducer_matches"] === true ? "verified" : "failed",
    detail: hostSha ? "SHA-256 recorded at triage and matched inside the guest before it ran" : "No reproducer hash recorded",
    source: `${P}/triage.json › outputs.reproducer_sha256; reproduce.json › outputs.reproducer_sha256_in_guest`,
    facts: [
      { label: "Reproducer", value: s(tri?.["reproducer"]) ?? "—", mono: true },
      { label: "Host SHA-256", value: hostSha ?? "—", mono: true },
      { label: "Guest SHA-256", value: guestSha ?? "—", mono: true },
    ],
  });

  const changed = arr(fix?.["changed"]).length;
  items.push({
    key: "candidate",
    title: "Candidate patch generated",
    state: !fix ? (issue.report?.outcome === "REPAIR_BLOCKED" || issue.attempts.length ? "incomplete" : "not_evaluated") : fix["candidate"] && fix["candidate_status"] === "built" ? "verified" : "failed",
    detail: fix ? (fix["candidate"] ? `${changed} file${changed === 1 ? "" : "s"} changed in a disposable VM; the agent's own claims are kept as untrusted` : `No candidate: ${s(fix["candidate_reason"]) ?? s(fix["candidate_status"]) ?? "unknown"}`) : s(issue.report?.reason) ?? "No repair checkpoint",
    source: `${P}/repair.json › outputs.candidate, candidate_status, changed`,
    facts: fix ? [
      { label: "Candidate", value: s(fix["candidate"]) ?? "—", mono: true },
      { label: "Status", value: s(fix["candidate_status"]) ?? "—" },
      { label: "Changed", value: arr(fix["changed"]).join(", ") || "—", mono: true },
    ] : [],
  });

  const g = (k: string) => (gates ? gateState(gates[k]) : ver ? "incomplete" : "not_evaluated") as ProofState;
  items.push({
    key: "integrity",
    title: "Reproducer integrity verified",
    state: g("reproducer_unchanged"),
    detail: "The candidate did not modify the locked reproducer or the protected paths",
    source: `${P}/verify.json › outputs.gates.reproducer_unchanged`,
    facts: [{ label: "Mismatches", value: ver ? String(arr(ver["mismatches"]).length) : "—" }],
  });
  items.push({
    key: "rerun",
    title: "Same reproducer executed against candidate",
    state: g("reproducer_passes_on_candidate"),
    detail: "The identical reproducer ran on the candidate in a fresh guest",
    source: `${P}/verify.json › outputs.gates.reproducer_passes_on_candidate, repro_rc`,
    facts: [{ label: "Exit code", value: ver ? String(n(ver["repro_rc"]) ?? "—") : "—", mono: true }],
  });
  items.push({
    key: "regression",
    title: "Existing regression tests evaluated",
    state: g("existing_tests_pass"),
    detail: "The repository's own test command on the candidate",
    source: `${P}/verify.json › outputs.gates.existing_tests_pass, tests_rc`,
    facts: [{ label: "Exit code", value: ver ? String(n(ver["tests_rc"]) ?? "—") : "—", mono: true }],
  });
  const bound = s(gates?.["candidate_bound"]);
  const cand = s(fix?.["candidate"]);
  items.push({
    key: "revision",
    title: "Candidate revision established",
    state: !gates ? (ver ? "incomplete" : "not_evaluated") : bound && cand && bound === cand && gates["candidate_provenance_verified"] === true ? "verified" : "failed",
    detail: "Verification is bound to the exact commit the repair produced, with its provenance checked",
    source: `${P}/verify.json › outputs.gates.candidate_bound, candidate_provenance_verified`,
    facts: [
      { label: "Bound to", value: bound ?? "—", mono: true },
      { label: "Provenance", value: gates ? String(b(gates["candidate_provenance_verified"]) ?? "—") : "—" },
    ],
  });
  items.push({
    key: "sonar",
    title: "SonarQube Quality Gate evaluated",
    state: !sonar || sonar.status === "NOT_EVALUATED" ? "not_evaluated" : sonar.status === "OK" && sonar.boundToCandidate ? "verified" : sonar.status === "FAILED" || sonar.status === "ERROR" ? "failed" : "incomplete",
    detail: !sonar ? "No Quality Gate result recorded" : sonar.status === "OK" ? (sonar.boundToCandidate ? "Gate OK on an analysis of this exact candidate revision" : "Gate OK, but not bound to this candidate") : sonar.reason ?? `Gate ${sonar.status}`,
    source: `${P}/verify.json › outputs.gates.sonar_quality_gate`,
    facts: sonar ? [
      { label: "Status", value: sonar.status },
      { label: "Analysis", value: sonar.analysisId ?? "—", mono: true },
      { label: "Project", value: sonar.projectKey ?? "—", mono: true },
    ] : [],
  });
  // Descriptions follow the recorded state: a step that was never evaluated is never described as if it passed.
  return items.map((p) => {
    const d = STATE_DETAIL[p.key]?.[p.state];
    return d ? { ...p, detail: d } : p;
  });
}

const STATE_DETAIL: Record<string, Partial<Record<ProofState, string>>> = {
  integrity: {
    verified: "The candidate did not modify the locked reproducer or the protected paths",
    failed: "The candidate changed the locked reproducer or a protected path",
    incomplete: "Verification ran but recorded no result for this check",
    not_evaluated: "Not checked yet: there is no candidate to compare against the locked reproducer",
  },
  rerun: {
    verified: "The identical reproducer passed on the candidate in a fresh guest",
    failed: "The identical reproducer still fails on the candidate",
    incomplete: "Verification ran but recorded no result for the reproducer",
    not_evaluated: "Not run: no candidate is available to test against the original failing test",
  },
  regression: {
    verified: "The repository's own test command passed on the candidate",
    failed: "The repository's own tests fail on the candidate",
    incomplete: "Verification ran but recorded no result for the existing tests",
    not_evaluated: "Not run: no candidate is available to run the existing tests against",
  },
  revision: {
    verified: "Verification is bound to the exact commit the repair produced, with its provenance checked",
    failed: "Verification could not be bound to the exact commit the repair produced",
    incomplete: "Verification started but did not record which commit it checked",
    not_evaluated: "Not established: no candidate commit exists",
  },
};

// ───────────────────────────── issue ─────────────────────────────

function issueView(raw: RawRun, issueIn: RawIssue, driverAlive: boolean, mr: Obj | null): IssueView {
  // A record that fails its seal (or cannot be read) never feeds a claim: drop it before anything is derived.
  const excluded = untrustedRecords(raw, issueIn);
  const issue: RawIssue = excluded.length
    ? {
        ...issueIn,
        stages: Object.fromEntries(Object.entries(issueIn.stages).filter(([k]) => !excluded.includes(`issues/${issueIn.n}/stages/${k}.json`))) as RawIssue["stages"],
        report: excluded.includes(`issues/${issueIn.n}/report.json`) ? null : issueIn.report,
      }
    : issueIn;
  const spec = issue.spec;
  const prov = obj(spec?.provenance);
  const iprov = obj(prov?.["issue"]);
  const url = s(iprov?.["url"]);
  const isGithub = !!url && /^https:\/\/github\.com\/[^/]+\/[^/]+\/issues\/\d+$/.test(url);
  const mrIssue0 = arr(mr?.["issues"]).map(obj).find((x) => x?.["issue"] === issue.n) ?? null;
  // Without report.json, fall back to the backend's own morning-report summary for this issue.
  // The morning-report summary is not used once any record of this issue is excluded: it may restate the excluded claim.
  // Once any record is excluded, report.json and the morning-report summary are not used either: they restate the excluded verdict.
  const report = excluded.length ? null : issue.report ?? (obj(mrIssue0?.["summary"]) as RawIssue["report"]);
  const ver = issue.stages.verify?.outputs;
  const fix = issue.stages.repair?.outputs;
  const rep = issue.stages.reproduce?.outputs;
  const gates = obj(ver?.["gates"]) ?? obj(report?.gates);
  const mrIssue = arr(mr?.["issues"]).map(obj).find((x) => x?.["issue"] === issue.n) ?? null;
  const sonar = sonarView(obj(gates?.["sonar_quality_gate"]), spec?.sonar?.enabled ?? null);
  const providerMode = s(report?.provider_mode) ?? s(obj(issue.stages.repair?.provenance)?.["provider_mode"]) ?? s(spec?.provider?.mode);
  const real = b(report?.real_inference) ?? b(obj(issue.stages.repair?.provenance)?.["real_inference"]);
  const providerRaw = obj(fix?.["provider"]) ?? obj(obj(issue.attempts[issue.attempts.length - 1]?.finished?.detail)?.["provider"]);
  // An attempt the driver is still running is in progress, not uncertain: uncertainty needs the driver to be gone.
  const working = issueActive(raw.events, issue.n) && driverAlive;
  const lastN = issue.attempts[issue.attempts.length - 1]?.attempt;
  const attempts: AttemptView[] = issue.attempts.map((a) => ({
    attempt: a.attempt,
    startedAt: a.started?.started_at ?? null,
    finishedAt: a.finished?.finished_at ?? null,
    status: a.finished?.status ?? null,
    uncertain: !!a.started && !a.finished && !(working && a.attempt === lastN),
    requestsSent: a.finished?.requests_sent ?? null,
    replayAuthorized: a.replay ? { by: a.replay.authorized_by, reason: a.replay.reason, at: a.replay.authorized_at ?? null } : null,
  }));
  const tirion = obj(fix?.["tirion_claims_untrusted"]);
  const disposition = issue.report ? "done" : (s(mrIssue?.["disposition"]) as IssueView["disposition"] | null) ?? derivedDisposition(issue, working);
  const times = [
    ...STAGES.map((st) => issue.stages[st]?.completed_at ?? null),
    ...attempts.flatMap((a) => [a.startedAt, a.finishedAt]),
    ...raw.events.filter((e) => e["issue"] === issue.n).map((e) => e.t),
  ].filter((x): x is number => x != null);
  const stages = stageViews(raw, issue, driverAlive, excluded);
  return {
    id: issue.n,
    title: s(spec?.issue.title) ?? s(mrIssue?.["title"]),
    body: s(spec?.issue.body),
    url,
    isGithub,
    sourceLabel: isGithub ? "GitHub issue" : s(iprov?.["source"])?.startsWith("TEST FIXTURE") ? "Test fixture" : s(iprov?.["source"]) ?? "Unknown source",
    author: s(iprov?.["author"]),
    githubRepo: s(iprov?.["repo"]),
    fetchedAt: s(iprov?.["fetched_at"]),
    baseline: s(spec?.baseline) ?? s(report?.baseline),
    upstream: s(prov?.["upstream_commit"]),
    candidate: s(report?.candidate) ?? s(fix?.["candidate"]),
    reproducerPath: s(spec?.issue.reproducer),
    reproducerSha256: s(issue.stages.triage?.outputs["reproducer_sha256"]),
    expectedFailure: s(spec?.issue.expected_failure),
    testsCommand: spec?.issue.tests ?? null,
    disposition,
    outcome: excluded.length ? null : s(report?.outcome) ?? s(ver?.["outcome"]),
    productOutcome: excluded.length ? null : productOutcome(report?.product_outcome ?? ver?.["product_outcome"]),
    excludedRecords: excluded,
    reason: excluded.length ? null : s(report?.reason) ?? s(ver?.["reason"]),
    failedGates: arr(excluded.length ? [] : ver?.["failed_gates"] ?? mrIssue?.["failed_gates"]).filter((x): x is string => typeof x === "string"),
    inference: inferenceOf(providerMode, real),
    providerMode,
    stages,
    attempts,
    budget: { max: issue.budget?.max_requests ?? n(report?.budget?.max_requests) ?? n(spec?.budget?.max_requests), used: issue.budget?.used ?? n(report?.budget?.used) },
    proof: proofItems(issue, sonar).map((p) => {
      const bad = excluded.find((x) => p.source.startsWith(x) || p.source.includes(`; ${x.split("/").pop()}`) || p.source.includes(`${x.split("/").pop()} ›`));
      return bad ? { ...p, state: "failed" as const, detail: `${bad} failed integrity verification; this step cannot be claimed`, facts: [] } : p;
    }),
    sonar,
    provider: providerRaw
      ? {
          provider: s(providerRaw["provider"]),
          mode: s(providerRaw["mode"]),
          model: s(providerRaw["model"]),
          requests: n(providerRaw["requests"]),
          statuses: arr(providerRaw["statuses"]).filter((x): x is number => typeof x === "number"),
          reportedCostUsd: n(providerRaw["reported_cost_usd"]),
          inputTokens: n(providerRaw["input_tokens"]),
          outputTokens: n(providerRaw["output_tokens"]),
          consecutive429: n(providerRaw["consecutive_429"]),
        }
      : null,
    baselineOutput: rep ? { rc: n(rep["rc"]), tail: s(rep["output_tail"]), category: s(rep["failure_category"]), matched: b(rep["expected_failure_matched"]) } : null,
    candidateOutput: ver ? { reproRc: n(ver["repro_rc"]), reproTail: s(ver["repro_tail"]), testsRc: n(ver["tests_rc"]), testsTail: s(ver["tests_tail"]) } : null,
    changedFiles: Object.entries(obj(fix?.["files"]) ?? {}).map(([path, v]) => ({ path, beforeSha256: s(obj(v)?.["before_sha256"]), afterSha256: s(obj(v)?.["after_sha256"]) })),
    tirionClaim: tirion
      ? {
          text: s(tirion["final_text"]),
          status: s(obj(tirion["outcome"])?.["status"]),
          tools: arr(tirion["tools"]).map((t) => (typeof t === "string" ? t : s(obj(t)?.["name"]) ?? "")).filter(Boolean),
        }
      : null,
    dispatches: issue.dispatch.map((d) => ({ kind: d.kind, omegaRunId: d.omega_run_id ?? null, t: d.t ?? null })),
    lastActivity: times.length ? Math.max(...times) : null,
    notEligibleReason: null,
  };
}

function untrustedRecords(raw: RawRun, issue: RawIssue): string[] {
  const P = `issues/${issue.n}/`;
  return Object.entries(raw.seals)
    .filter(([p, st]) => p.startsWith(P) && (st === "mismatch" || st === "unreadable"))
    .map(([p]) => p)
    .sort(byCodeUnit);
}

function derivedDisposition(issue: RawIssue, working: boolean): IssueView["disposition"] {
  const last = issue.attempts[issue.attempts.length - 1];
  if (last && !(working && !last.finished)) {
    if (last.replay && !issue.stages.repair) return "authorized_replay";
    if (!issue.stages.repair && (!last.finished || last.finished.status !== "completed")) return "blocked";
  }
  return "pending";
}

// ───────────────────────────── timeline ─────────────────────────────

const EVENT_COPY: Record<string, [EventCategory, string, TimelineItem["severity"]]> = {
  driver_started: ["system", "Driver started", "info"],
  driver_finished: ["system", "Driver finished", "success"],
  driver_interrupted: ["recovery", "Driver interrupted", "danger"],
  acquire_repo: ["system", "Repository acquired", "info"],
  issue_ingested: ["system", "Issue ingested", "info"],
  queue_sealed: ["system", "Queue sealed", "info"],
  omega_started: ["system", "Omega server started", "info"],
  omega_stopped: ["system", "Omega server stopped", "info"],
  omega_stale_server_found: ["recovery", "Stale Omega server found", "warning"],
  omega_stale_server_stopped: ["recovery", "Stale Omega server stopped", "info"],
  omega_run_started: ["agent", "Workflow dispatched to Omega", "info"],
  omega_continue: ["recovery", "Omega run continued from checkpoint", "warning"],
  omega_reattach: ["recovery", "Reattached to running Omega run", "warning"],
  omega_rerun_after_authorization: ["recovery", "Rerun after replay authorization", "warning"],
  omega_rerun_failed: ["recovery", "Rerun failed", "danger"],
  omega_run_finished: ["agent", "Workflow finished", "info"],
  omega_cancel_requested: ["system", "Cancel sent to Omega", "warning"],
  cancel_requested: ["system", "Cancel requested", "warning"],
  cancel_request_archived_at_start: ["system", "Stale cancel request archived", "info"],
  issue_admitted: ["agent", "Issue admitted", "info"],
  issue_queued: ["watch", "Issue queued", "info"],
  issue_not_eligible: ["watch", "Not eligible", "warning"],
  issue_skipped_already_done: ["system", "Already done; skipped", "info"],
  issue_blocked_needs_operator: ["recovery", "Blocked: needs operator", "danger"],
  issue_failed_before_outcome: ["agent", "Stopped before an outcome", "danger"],
  issue_replay_authorized_during_watch: ["recovery", "Replay authorized during watch", "info"],
  replay_authorized: ["recovery", "Replay authorized", "info"],
  queue_budget_exhausted: ["provider", "Queue request budget exhausted", "danger"],
  watch_started: ["watch", "Watch started", "info"],
  watch_poll: ["watch", "Polled issues", "info"],
  watch_poll_failed: ["watch", "Poll failed", "warning"],
  watch_rate_limited: ["provider", "GitHub rate limit pause", "warning"],
  watch_rate_limit_reserve: ["provider", "Rate-limit reserve reached", "warning"],
  watch_max_issues_reached: ["watch", "Issue cap reached", "info"],
  watch_finished: ["watch", "Watch finished", "success"],
  idle_started: ["watch", "Idle", "info"],
  idle_ended: ["watch", "Idle ended", "info"],
};

function eventDetail(e: RawEvent): string | null {
  const parts: string[] = [];
  const pick = (k: string, label?: string) => {
    const v = e[k];
    if (v === undefined || v === null) return;
    parts.push(`${label ?? k}: ${typeof v === "object" ? JSON.stringify(v) : String(v)}`);
  };
  switch (e.event) {
    case "driver_started":
      parts.push(e["resumed"] ? "resumed from durable state" : "fresh start");
      pick("provider_mode", "provider");
      break;
    case "omega_run_finished": {
      pick("status");
      const steps = arr(e["steps"]).map((x) => arr(x).join(" ")).join(" · ");
      if (steps) parts.push(steps);
      break;
    }
    case "issue_blocked_needs_operator":
    case "issue_not_eligible":
    case "issue_failed_before_outcome":
    case "replay_authorized":
      pick("reason");
      pick("by");
      break;
    case "watch_poll":
      pick("http");
      pick("new");
      pick("queued_total", "queued");
      break;
    case "idle_ended":
      if (n(e["seconds"]) != null) parts.push(`${n(e["seconds"])!.toFixed(1)} s idle`);
      break;
    case "watch_finished":
      pick("reason");
      pick("polls");
      break;
    case "omega_run_started":
    case "omega_continue":
    case "omega_rerun_after_authorization":
      pick("omega_run_id", "run");
      break;
    case "issue_admitted":
      pick("max_requests", "request budget");
      break;
    case "acquire_repo":
      pick("commit");
      break;
  }
  return parts.length ? parts.join(" — ") : null;
}

export function timeline(raw: RawRun): TimelineItem[] {
  const items: TimelineItem[] = raw.events.map((e, i) => {
    const [category, title, sev] = EVENT_COPY[e.event] ?? (["system", e.event.replace(/_/g, " "), "info"] as const);
    let severity = sev;
    if (e.event === "omega_run_finished") severity = e["status"] === "succeeded" ? "success" : "danger";
    if (e.event === "driver_started" && e["resumed"] === true) return { id: `e${i}`, t: e.t, ts: e.ts, kind: e.event, category: "recovery" as const, title: "Driver resumed", detail: eventDetail(e), issue: n(e["issue"]), stage: null, derived: false, source: `events.jsonl:${i + 1}`, severity: "warning" as const };
    return { id: `e${i}`, t: e.t, ts: e.ts, kind: e.event, category, title, detail: eventDetail(e), issue: n(e["issue"]), stage: null, derived: false, source: `events.jsonl:${i + 1}`, severity };
  });
  for (const issue of raw.issues) {
    for (const st of STAGES) {
      const rec = issue.stages[st];
      if (!rec) continue;
      items.push({
        id: `c${issue.n}${st}`,
        t: rec.completed_at,
        ts: new Date(rec.completed_at * 1000).toISOString().replace(/\.\d+Z$/, "Z"),
        kind: `checkpoint:${st}`,
        category: st === "verify" || st === "reproduce" ? "verification" : "agent",
        title: `${st[0]!.toUpperCase()}${st.slice(1)} checkpoint sealed`,
        detail: stageCompletedNote(st, rec),
        issue: issue.n,
        stage: st,
        derived: true,
        source: `issues/${issue.n}/stages/${st}.json`,
        severity: st === "verify" ? (rec.outputs["product_outcome"] === "reproduced and fixed" ? "success" : "warning") : "info",
      });
    }
    for (const a of issue.attempts) {
      if (a.started) items.push({ id: `a${issue.n}s${a.attempt}`, t: a.started.started_at, ts: iso(a.started.started_at), kind: "attempt_started", category: "agent", title: `Repair attempt ${a.attempt} started`, detail: "Tirion in a disposable VM", issue: issue.n, stage: "repair", derived: true, source: `issues/${issue.n}/attempts/${a.attempt}.started.json`, severity: "info" });
      if (a.finished) {
        const ok = a.finished.status === "completed";
        items.push({ id: `a${issue.n}f${a.attempt}`, t: a.finished.finished_at, ts: iso(a.finished.finished_at), kind: "attempt_finished", category: ok ? "agent" : a.finished.status.startsWith("provider") || a.finished.status.includes("budget") ? "provider" : "recovery", title: `Repair attempt ${a.attempt} ${ok ? "completed" : a.finished.status.replace(/_/g, " ")}`, detail: a.finished.requests_sent != null ? `${a.finished.requests_sent} provider request(s)` : null, issue: issue.n, stage: "repair", derived: true, source: `issues/${issue.n}/attempts/${a.attempt}.finished.json`, severity: ok ? "success" : "danger" });
      }
    }
  }
  return items.sort((x, y) => x.t - y.t || (x.derived === y.derived ? 0 : x.derived ? 1 : -1));
}

const iso = (t: number) => new Date(t * 1000).toISOString().replace(/\.\d+Z$/, "Z");

// ───────────────────────────── attention ─────────────────────────────

function attention(raw: RawRun, issues: IssueView[], notEligible: { id: number; reason: string }[], status: RunStatus): AttentionItem[] {
  const out: AttentionItem[] = [];
  for (const i of issues) {
    const last = i.attempts[i.attempts.length - 1];
    if (i.excludedRecords.length) {
      out.push({ id: `integrity-${i.id}`, actionable: true, title: `Evidence for #${i.id} failed integrity checks`, detail: `${i.excludedRecords.join(", ")} did not verify. These records are excluded, so no outcome is claimed for #${i.id}. Inspect the state directory before trusting this run.`, issue: i.id, command: null, source: i.excludedRecords[0]! });
    }
    if (i.disposition === "blocked" && last) {
      out.push({
        id: `replay-${i.id}`,
        actionable: true,
        title: `Replay authorization required for #${i.id}`,
        detail: last.uncertain ? `Repair attempt ${last.attempt} started and never finished. Its provider requests are uncertain, so it is never retried automatically.` : `Repair attempt ${last.attempt} ended '${last.status}'. A replay needs an explicit, recorded authorization.`,
        issue: i.id,
        command: `noxx night-shift authorize-replay --state-dir <state> --issue ${i.id} --attempt ${last.attempt} --by <you> --reason "<why>"`,
        action: { kind: "authorize-replay", issue: i.id, attempt: last.attempt },
        source: `issues/${i.id}/attempts/${last.attempt}.*.json`,
      });
    }
    if (i.outcome === "REPAIR_BLOCKED" && i.providerMode === "disabled") {
      out.push({ id: `provider-${i.id}`, actionable: true, title: `No inference provider for #${i.id}`, detail: i.reason ?? "Repair was not attempted because no provider is configured.", issue: i.id, command: null, source: `issues/${i.id}/report.json › reason` });
    }
    if (last?.status === "request_budget_exhausted") out.push({ id: `budget-${i.id}`, actionable: true, title: `Request budget exhausted for #${i.id}`, detail: `${i.budget.used ?? "?"} of ${i.budget.max ?? "?"} requests used.`, issue: i.id, command: null, source: `issues/${i.id}/budget.json` });
    if (last?.status === "provider_rate_limited") out.push({ id: `rl-${i.id}`, actionable: true, title: `Provider rate-limited #${i.id}`, detail: "The attempt stopped on HTTP 429. Retry in an off-peak window.", issue: i.id, command: null, source: `issues/${i.id}/attempts/${last.attempt}.finished.json` });
    if (i.sonar && (i.sonar.status === "INCOMPLETE" || i.sonar.status === "ERROR") && i.candidate) {
      out.push({ id: `sonar-${i.id}`, actionable: true, title: `Quality Gate incomplete for #${i.id}`, detail: i.sonar.reason ?? "No SonarQube result is bound to this candidate.", issue: i.id, command: null, source: `issues/${i.id}/stages/verify.json › outputs.gates.sonar_quality_gate` });
    }
    if (i.sonar?.status === "FAILED") out.push({ id: `sonarf-${i.id}`, actionable: true, title: `Quality Gate failed for #${i.id}`, detail: i.sonar.reason ?? "One or more gate conditions failed on the candidate.", issue: i.id, command: null, source: `issues/${i.id}/stages/verify.json › outputs.gates.sonar_quality_gate` });
  }
  for (const e of raw.events) if (e.event === "issue_failed_before_outcome") out.push({ id: `fbo-${String(e["issue"])}`, actionable: true, title: `#${String(e["issue"])} stopped before an outcome`, detail: s(e["reason"]) ?? "", issue: n(e["issue"]), command: null, source: "events.jsonl" });
  for (const ne of notEligible) {
    const harness = /reproducer harness/.test(ne.reason);
    out.push({ id: `ne-${ne.id}`, actionable: harness, title: harness ? `Missing reproducer for #${ne.id}` : `#${ne.id} not eligible`, detail: ne.reason, issue: ne.id, command: null, source: "morning-report.json › watch.not_eligible" });
  }
  if (status === "interrupted") out.push({ id: "driver-int", actionable: true, title: "Driver interrupted", detail: "The driver stopped without finishing. Rerunning the same command resumes from the durable checkpoints.", issue: null, command: "noxx night-shift run --plan <plan> --state-dir <state>", source: "events.jsonl" });
  if (status === "stale") out.push({ id: "driver-stale", actionable: true, title: "No recent driver activity", detail: `No event for over ${STALE_AFTER_S / 60} minutes and no driver_finished. The driver may have stopped.`, issue: null, command: null, source: "events.jsonl" });
  return out.sort((x, y) => Number(y.actionable) - Number(x.actionable));
}

// ───────────────────────────── run ─────────────────────────────

function runStatus(raw: RawRun): { status: RunStatus; alive: boolean; note: string } {
  const life = raw.events.filter((e) => ["driver_started", "driver_finished", "driver_interrupted"].includes(e.event));
  const last = life[life.length - 1];
  if (!last) return { status: "empty", alive: false, note: "No driver activity recorded" };
  if (last.event === "driver_finished") return { status: "completed", alive: false, note: `Finished ${last.ts}` };
  if (last.event === "driver_interrupted") return { status: "interrupted", alive: false, note: `Interrupted ${last.ts}${s(last["signal"]) ? ` by ${s(last["signal"])}` : ""}` };
  const lastT = raw.events[raw.events.length - 1]!.t;
  if (raw.source === "demo") return { status: "unterminated", alive: false, note: "The recording ends without a driver_finished event" };
  if (raw.now - lastT > STALE_AFTER_S) return { status: "stale", alive: false, note: `Last event ${Math.round((raw.now - lastT) / 60)} min ago` };
  return { status: "running", alive: true, note: "Driver running" };
}

export function deriveRun(raw: RawRun): RunView {
  const mr = raw.morningReport;
  const { status, alive, note } = runStatus(raw);
  const issues = raw.issues.map((i) => issueView(raw, i, alive, mr));
  const watchRec = obj(mr?.["watch"]);
  const notEligibleMap = obj(watchRec?.["not_eligible"]) ?? {};
  const notEligible: { id: number; reason: string }[] = Object.entries(notEligibleMap).map(([k, v]) => ({ id: Number(k), reason: String(v) }));
  for (const e of raw.events) if (e.event === "issue_not_eligible" && n(e["issue"]) != null && !notEligible.some((x) => x.id === e["issue"])) notEligible.push({ id: n(e["issue"])!, reason: s(e["reason"]) ?? "not eligible" });

  const first = raw.events[0]?.t ?? null;
  const last = raw.events[raw.events.length - 1]?.t ?? null;
  const elapsed = first != null && last != null ? last - first : null;
  const idleLogged = n(watchRec?.["idle_seconds_logged"]);
  const idleFromEvents = raw.events.filter((e) => e.event === "idle_ended").reduce((a, e) => a + (n(e["seconds"]) ?? 0), 0);
  const mode: "queue" | "watch" = raw.watch || watchRec || raw.events.some((e) => e.event === "watch_started") ? "watch" : "queue";
  const idle = mode === "watch" ? idleLogged ?? idleFromEvents : null;
  // Unrecorded gap: time between the last event before a resumed start and that start.
  let downtime = 0;
  let crashRecoveries = 0;
  let operatorRestarts = 0;
  raw.events.forEach((e, i) => {
    if (e.event === "driver_started" && e["resumed"] === true && i > 0) {
      const prev = raw.events[i - 1]!;
      downtime += Math.max(0, e.t - prev.t);
      if (prev.event === "driver_finished" || prev.event === "replay_authorized") operatorRestarts++;
      else crashRecoveries++;
    }
  });
  const active = elapsed != null ? Math.max(0, elapsed - (idle ?? 0) - downtime) : null;

  const firstIssue = issues[0];
  const gh = issues.find((i) => i.isGithub && i.githubRepo);
  const repo: RunView["repo"] = gh
    ? { label: gh.githubRepo!, kind: "github", url: `https://github.com/${gh.githubRepo}` }
    : raw.events.some((e) => e.event === "acquire_repo" && e["fixture"] === true) || firstIssue?.sourceLabel === "Test fixture" || mode === "watch"
      ? { label: "Fixture repository", kind: "fixture", url: null }
      : { label: "Unknown repository", kind: "unknown", url: null };

  const starts = raw.events.filter((e) => e.event === "driver_started");
  const providerMode = issues[0]?.providerMode ?? s(starts[0]?.["provider_mode"]);
  const realAny = starts.some((e) => e["real_inference"] === true) || issues.some((i) => i.inference === "real");
  const inference: InferenceClass = realAny ? "real" : issues.length && issues.every((i) => i.inference === "none") ? "none" : inferenceOf(providerMode, false);
  const budgets = issues.filter((i) => i.budget.max != null);
  const lastFinish = [...raw.events].reverse().find((e) => e.event === "driver_finished");
  const vmState = obj(lastFinish?.["vm_state"]);
  const timelineItems = timeline(raw);

  const integrityProblems = [...raw.problems];
  let verified = 0;
  const redacted: string[] = [];
  for (const [path, st] of Object.entries(raw.seals)) {
    if (st === "verified") verified++;
    else if (st === "mismatch") integrityProblems.push({ path, problem: "seal mismatch: the stored record_sha256 does not match its content" });
    else if (st === "unreadable") integrityProblems.push({ path, problem: "record could not be parsed for seal verification" });
    else if (st === "redacted") redacted.push(path);
  }
  for (const i of issues) for (const st of i.stages) if (st.checkpoint && !st.checkpoint.chainOk) integrityProblems.push({ path: `issues/${i.id}/stages/${st.name}.json`, problem: "checkpoint does not chain to the previous stage's record" });

  return {
    source: raw.source,
    id: raw.id,
    label: raw.label,
    queueId: s(raw.queue?.["queue_id"]) ?? s(raw.watch?.["queue_id"]) ?? s(mr?.["queue_id"]),
    mode,
    repo,
    status,
    statusNote: note,
    inference,
    providerMode,
    model: issues.find((i) => i.provider?.model)?.provider?.model ?? null,
    window: { first, last, generatedAt: s(mr?.["generated_at"]) },
    durations: { elapsedS: elapsed, idleS: idle, downtimeS: downtime, activeS: active },
    driver: { starts: starts.length, crashRecoveries, operatorRestarts, finished: status === "completed" },
    issues,
    notEligible,
    timeline: timelineItems,
    attention: attention(raw, issues, notEligible, status),
    integrity: { verified, problems: integrityProblems, redacted, checked: Object.keys(raw.seals).length },
    watch: mode === "watch"
      ? {
          label: s(watchRec?.["label"]) ?? s(raw.watch?.["label"]),
          durationS: n(watchRec?.["duration_seconds"]) ?? n(raw.watch?.["duration_seconds"]),
          deadline: s(watchRec?.["deadline_at"]) ?? s(raw.watch?.["deadline_at"]),
          polls: n(watchRec?.["polls"]) ?? raw.events.filter((e) => e.event === "watch_poll").length,
          pollsFailed: n(watchRec?.["polls_failed"]),
          rateLimited: n(watchRec?.["rate_limited"]),
          finishedReason: s(watchRec?.["finished_reason"]),
        }
      : null,
    report: { json: !!mr, md: raw.morningReportMd },
    budget: budgets.length ? { used: budgets.reduce((a, i) => a + (i.budget.used ?? 0), 0), max: budgets.reduce((a, i) => a + (i.budget.max ?? 0), 0) } : null,
    providerRequests: issues.some((i) => i.budget.used != null) ? issues.reduce((a, i) => a + (i.budget.used ?? 0), 0) : null,
    reportedCostUsd: issues.some((i) => i.provider?.reportedCostUsd != null) ? issues.reduce((a, i) => a + (i.provider?.reportedCostUsd ?? 0), 0) : null,
    vmCleanupClean: vmState ? arr(vmState["runs"]).length === 0 && arr(vmState["ledger"]).length === 0 : null,
  };
}

export function listItem(v: RunView): RunListItem {
  return {
    source: v.source,
    id: v.id,
    label: v.label,
    mode: v.mode,
    repoLabel: v.repo.label,
    status: v.status,
    first: v.window.first,
    last: v.window.last,
    issues: v.issues.length,
    fixed: v.issues.filter((i) => i.productOutcome === "reproduced and fixed").length,
    inference: v.inference,
  };
}

export function sealFor(state: SealState): { label: string; tone: "ok" | "warn" | "bad" | "muted" } {
  switch (state) {
    case "verified":
      return { label: "Seal verified", tone: "ok" };
    case "mismatch":
      return { label: "Seal mismatch", tone: "bad" };
    case "redacted":
      return { label: "Redacted in export", tone: "warn" };
    case "unreadable":
      return { label: "Unreadable", tone: "bad" };
    case "unsealed":
      return { label: "Unsealed", tone: "muted" };
    default:
      return { label: "No record", tone: "muted" };
  }
}
