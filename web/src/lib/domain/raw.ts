/**
 * Runtime schemas for the backend artifacts. They validate only the fields the frontend reads and let
 * everything else pass through, so a backend that adds fields keeps working and a malformed file is
 * reported as an integrity problem instead of crashing a page.
 */
import { z } from "zod";
import type { SealState } from "./model";

const num = z.number().finite();
const str = z.string();

export const EventSchema = z.looseObject({ t: num, ts: str, event: str });
export type RawEvent = z.infer<typeof EventSchema> & Record<string, unknown>;

export const StageRecordSchema = z.looseObject({
  stage: z.enum(["triage", "reproduce", "repair", "verify"]),
  completed_at: num,
  outputs: z.record(str, z.unknown()),
  provenance: z.record(str, z.unknown()).optional(),
  record_sha256: str.optional(),
  prev_record_sha256: str.nullable().optional(),
  baseline: str.optional(),
});
export type RawStage = z.infer<typeof StageRecordSchema>;

export const AttemptStartedSchema = z.looseObject({ attempt: num, started_at: num });
export const AttemptFinishedSchema = z.looseObject({
  attempt: num,
  finished_at: num,
  status: str,
  requests_sent: num.optional(),
  detail: z.record(str, z.unknown()).optional(),
});
export const ReplaySchema = z.looseObject({ attempt: num, authorized_by: str, reason: str, authorized_at: num.optional() });

export const ReportSchema = z.looseObject({
  outcome: str.optional(),
  product_outcome: str.nullable().optional(),
  reason: str.nullable().optional(),
  provider_mode: str.nullable().optional(),
  real_inference: z.boolean().nullable().optional(),
  candidate: str.nullable().optional(),
  baseline: str.nullable().optional(),
  gates: z.record(str, z.unknown()).nullable().optional(),
  budget: z.looseObject({ max_requests: num.optional(), used: num.optional() }).nullable().optional(),
});

export const SpecSchema = z.looseObject({
  run_id: str.optional(),
  baseline: str.optional(),
  issue: z.looseObject({
    id: num,
    title: str.optional(),
    body: str.optional(),
    reproducer: str.optional(),
    expected_failure: str.nullable().optional(),
    tests: z.array(str).optional(),
  }),
  provenance: z.record(str, z.unknown()).optional(),
  provider: z.looseObject({ mode: str.optional(), model: str.nullable().optional() }).optional(),
  budget: z.looseObject({ max_requests: num.optional() }).optional(),
  sonar: z.looseObject({ enabled: z.boolean().optional(), project_key: str.optional() }).optional(),
});

export const BudgetSchema = z.looseObject({ max_requests: num, used: num });
export const DispatchSchema = z.looseObject({ kind: str, omega_run_id: str.optional(), t: str.optional() });

export interface RawAttempt {
  attempt: number;
  started: z.infer<typeof AttemptStartedSchema> | null;
  finished: z.infer<typeof AttemptFinishedSchema> | null;
  replay: z.infer<typeof ReplaySchema> | null;
}

export interface RawIssue {
  n: number;
  spec: z.infer<typeof SpecSchema> | null;
  report: z.infer<typeof ReportSchema> | null;
  budget: z.infer<typeof BudgetSchema> | null;
  stages: Partial<Record<RawStage["stage"], RawStage>>;
  attempts: RawAttempt[];
  dispatch: z.infer<typeof DispatchSchema>[];
}

export interface RawRun {
  source: "live" | "demo";
  id: string;
  label: string | null;
  events: RawEvent[];
  morningReport: Record<string, unknown> | null;
  morningReportMd: boolean;
  queue: Record<string, unknown> | null;
  watch: Record<string, unknown> | null;
  issues: RawIssue[];
  /** Seal state per artifact path relative to the state directory. */
  seals: Record<string, SealState>;
  problems: { path: string; problem: string }[];
  now: number;
}
