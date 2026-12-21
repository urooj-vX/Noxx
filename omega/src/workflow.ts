import { spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  createOmega,
  defineWorkflow,
  inputStep,
  jsonObjectSchema,
  outputStep,
  tool,
  toolStep,
  workflowEdge,
  type JsonObject,
  type JsonValue,
} from "@future-agi/omega-core";

const DEFAULT_STAGE_TIMEOUT_MS = 30 * 60 * 1000;
const DEFAULT_REPAIR_TIMEOUT_MS = 60 * 60 * 1000;
const DEFAULT_MAX_STEP_TIMEOUT_MS = 2 * 60 * 60 * 1000;

export function resolveEnvTimeoutMs(envName: string, fallbackMs: number): number {
  const raw = process.env[envName];
  if (!raw) {
    return fallbackMs;
  }
  const parsed = Number(raw);
  if (!Number.isFinite(parsed) || parsed < 1000) {
    return fallbackMs;
  }
  return Math.floor(parsed);
}

export function resolveNoxxRoot(): string {
  const envRoot = process.env.NOXX_ROOT?.trim();
  if (envRoot) {
    return path.resolve(envRoot);
  }
  const currentDir = path.dirname(fileURLToPath(import.meta.url));
  const candidateRoot = path.resolve(currentDir, "..", "..");
  if (
    existsSync(path.join(candidateRoot, "pyproject.toml")) ||
    existsSync(path.join(candidateRoot, "src", "noxx"))
  ) {
    return candidateRoot;
  }
  return process.cwd();
}

export function resolvePythonBin(noxxRoot: string): string {
  const envPython = process.env.NOXX_PYTHON?.trim();
  if (envPython) {
    return envPython;
  }
  const venvPython = path.join(noxxRoot, ".venv", "bin", "python");
  if (existsSync(venvPython)) {
    return venvPython;
  }
  return "python3";
}

function isPlainJsonObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * Parse a structured JSON object from stage stdout without trusting stray leading noise.
 * Rejects empty output or non-object results instead of coercing `{}`.
 */
export function parseStageJsonOutput(
  stage: string,
  stdout: string,
  stderr: string,
): JsonObject {
  const trimmed = stdout.trim();
  if (!trimmed) {
    throw new Error(
      `Stage ${stage} produced empty stdout${stderr.trim() ? ` (stderr=${stderr.trim().slice(0, 400)})` : ""}.`,
    );
  }

  try {
    const whole: unknown = JSON.parse(trimmed);
    if (isPlainJsonObject(whole)) {
      return whole;
    }
  } catch {
    // Fall back to checking the trailing JSON line if diagnostic text preceded it.
  }

  const lines = trimmed.split(/\r?\n/);
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const line = lines[i]?.trim() ?? "";
    if (!line.startsWith("{") || !line.endsWith("}")) {
      continue;
    }
    try {
      const parsed: unknown = JSON.parse(line);
      if (isPlainJsonObject(parsed)) {
        return parsed;
      }
    } catch {
      // Keep searching backwards.
    }
  }

  throw new Error(
    `Stage ${stage} did not emit a valid JSON object (stdout=${trimmed.slice(0, 400)}, stderr=${stderr.trim().slice(0, 400)})`,
  );
}

function resolvePayloadTimeoutMs(
  payload: JsonObject,
  fallbackMs: number,
): number {
  const raw = payload.timeoutMs;
  if (typeof raw === "number" && Number.isFinite(raw) && raw >= 1000) {
    return Math.floor(raw);
  }
  return fallbackMs;
}

const SHORT_STAGE_TIMEOUT_MS = resolveEnvTimeoutMs(
  "NOXX_STAGE_TIMEOUT_MS",
  DEFAULT_STAGE_TIMEOUT_MS,
);
const REPAIR_STAGE_TIMEOUT_MS = resolveEnvTimeoutMs(
  "NOXX_REPAIR_STAGE_TIMEOUT_MS",
  DEFAULT_REPAIR_TIMEOUT_MS,
);
const WORKFLOW_STEP_TIMEOUT_CEILING_MS = Math.max(
  SHORT_STAGE_TIMEOUT_MS,
  REPAIR_STAGE_TIMEOUT_MS,
  resolveEnvTimeoutMs("NOXX_MAX_STAGE_TIMEOUT_MS", DEFAULT_MAX_STEP_TIMEOUT_MS),
);

const STAGE_ERROR_PROTOCOL_PREFIX = "__NOXX_STAGE_ERROR_V1__=";
const VM_NONRETRYABLE_EXIT_CODE = 5;
const NON_RETRYABLE_EXIT_CODES = new Set<number>([2, 3, 4]);
const NON_RETRYABLE_FAILURE_KINDS = new Set<string>([
  "fatal_sandbox_error",
  "worktree_state_error",
  "execution_failure",
]);

class NonRetryableStageError extends Error {
  readonly retryable = false;
  readonly exitCode: number;
  readonly failureKind: string;

  constructor(message: string, exitCode: number, failureKind: string) {
    super(message);
    this.name = "NonRetryableStageError";
    this.exitCode = exitCode;
    this.failureKind = failureKind;
  }
}

export function shouldRetryStageError(error: unknown): boolean {
  return !(error instanceof NonRetryableStageError);
}

interface ParsedProtocolError {
  exit_code?: number;
  error_type?: string;
  failure_kind?: string;
  message?: string;
  token?: string;
}

function parseAuthenticatedStageError(
  stderr: string,
  protocolToken: string,
): ParsedProtocolError | null {
  const lines = stderr.split(/\r?\n/);
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const line = lines[i] ?? "";
    if (!line.startsWith(STAGE_ERROR_PROTOCOL_PREFIX)) {
      continue;
    }
    const rawJson = line.slice(STAGE_ERROR_PROTOCOL_PREFIX.length);
    try {
      const parsed = JSON.parse(rawJson) as ParsedProtocolError;
      if (
        parsed &&
        typeof parsed === "object" &&
        typeof parsed.token === "string" &&
        parsed.token === protocolToken &&
        typeof parsed.failure_kind === "string"
      ) {
        return parsed;
      }
    } catch {
      // Ignore malformed or unauthenticated lines.
    }
  }
  return null;
}

function stripProtocolLines(stderr: string): string {
  return stderr
    .split(/\r?\n/)
    .filter((ln) => !ln.startsWith(STAGE_ERROR_PROTOCOL_PREFIX))
    .join("\n")
    .trim();
}

async function runPythonStage(
  stage: "triage" | "reproduce" | "repair" | "verify",
  payload: JsonObject,
  defaultTimeoutMs: number,
  signal?: AbortSignal,
  stageModule: "noxx.stage_cli" | "noxx.vm.stage_cli" = "noxx.stage_cli",
): Promise<JsonObject> {
  const cwd = resolveNoxxRoot();
  const pythonBin = resolvePythonBin(cwd);
  const timeoutMs = resolvePayloadTimeoutMs(payload, defaultTimeoutMs);
  const protocolToken = randomUUID();

  return new Promise((resolve, reject) => {
    const childEnv: NodeJS.ProcessEnv = { ...process.env };
    childEnv.NOXX_STAGE_PROTOCOL_TOKEN = protocolToken;
    if (!childEnv.PYTHONPATH) {
      const srcDir = path.join(cwd, "src");
      if (existsSync(srcDir)) {
        childEnv.PYTHONPATH = srcDir;
      }
    }

    const child = spawn(pythonBin, ["-m", stageModule, "--stage", stage], {
      cwd,
      env: childEnv,
      stdio: ["pipe", "pipe", "pipe"],
    });

    let stdout = "";
    let stderr = "";
    let settled = false;

    const cleanup = (): void => {
      clearTimeout(timer);
      if (signal) {
        signal.removeEventListener("abort", onAbort);
      }
    };

    const failAndTerminate = (err: Error): void => {
      if (!settled) {
        settled = true;
        cleanup();
        child.kill("SIGTERM");
        reject(err);
      }
    };

    const onAbort = (): void => {
      failAndTerminate(new Error(`Stage ${stage} aborted by Omega runtime`));
    };

    if (signal) {
      if (signal.aborted) {
        onAbort();
        return;
      }
      signal.addEventListener("abort", onAbort, { once: true });
    }

    const timer = setTimeout(() => {
      failAndTerminate(new Error(`Stage ${stage} timed out after ${timeoutMs}ms`));
    }, timeoutMs);

    child.stdout.on("data", (chunk: Buffer) => {
      stdout += chunk.toString("utf8");
    });
    child.stderr.on("data", (chunk: Buffer) => {
      stderr += chunk.toString("utf8");
    });
    child.on("error", (err: Error) => {
      if (!settled) {
        settled = true;
        cleanup();
        reject(err);
      }
    });
    child.on("close", (code: number | null) => {
      if (settled) {
        return;
      }
      settled = true;
      cleanup();
      if (code !== 0) {
        const authErr = parseAuthenticatedStageError(stderr, protocolToken);
        const exitCodeNum = code ?? -1;
        const cleanStderr = stripProtocolLines(stderr);
        const cleanDetail = authErr?.message || cleanStderr || stdout.trim();
        let failureKind = "";
        if (exitCodeNum === 2) {
          failureKind = "fatal_sandbox_error";
        } else if (exitCodeNum === 3) {
          failureKind = "worktree_state_error";
        } else if (exitCodeNum === 4) {
          failureKind = "execution_failure";
        } else if (exitCodeNum === VM_NONRETRYABLE_EXIT_CODE) {
          // noxx.vm.stage_cli: every failure is classified by the stage (rate limit, budget, cancelled, ...)
          failureKind = authErr?.failure_kind || "vm_stage_failure";
        } else if (authErr?.failure_kind && NON_RETRYABLE_FAILURE_KINDS.has(authErr.failure_kind)) {
          failureKind = authErr.failure_kind;
        }

        if (
          NON_RETRYABLE_EXIT_CODES.has(exitCodeNum) ||
          exitCodeNum === VM_NONRETRYABLE_EXIT_CODE ||
          (failureKind && NON_RETRYABLE_FAILURE_KINDS.has(failureKind))
        ) {
          const effectiveKind = failureKind || "execution_failure";
          const envelope = JSON.stringify({
            exit_code: exitCodeNum,
            error_type: authErr?.error_type || "StageError",
            failure_kind: effectiveKind,
            message: cleanDetail,
          });
          reject(
            new NonRetryableStageError(
              `Stage ${stage} exited with non-retryable code ${exitCodeNum}: ${cleanDetail}\n${STAGE_ERROR_PROTOCOL_PREFIX}${envelope}`,
              exitCodeNum,
              effectiveKind,
            ),
          );
          return;
        }

        reject(
          new Error(
            `Stage ${stage} exited with code ${code}: ${cleanStderr || stdout.trim()}`,
          ),
        );
        return;
      }
      try {
        resolve(parseStageJsonOutput(stage, stdout, stderr));
      } catch (parseErr) {
        reject(parseErr instanceof Error ? parseErr : new Error(String(parseErr)));
      }
    });

    child.stdin.write(JSON.stringify(payload));
    child.stdin.end();
  });
}

const STAGE_INPUT_SCHEMA = jsonObjectSchema(
  {
    issueNumber: "integer",
    configPath: "string",
    runId: "string",
    timeoutMs: {
      anyOf: [{ type: "integer", minimum: 1000 }, { type: "null" }],
    },
  },
  { required: ["issueNumber", "configPath", "runId"] },
);

const triageTool = tool({
  name: "noxx_triage",
  description: "Role 1: Triage a GitHub issue for actionability and hints.",
  inputSchema: STAGE_INPUT_SCHEMA,
  execute: async (input, context) =>
    runPythonStage("triage", input, SHORT_STAGE_TIMEOUT_MS, context?.signal),
});

const reproduceTool = tool({
  name: "noxx_reproduce",
  description: "Role 2: Investigate and create a hash-locked baseline reproducer.",
  inputSchema: STAGE_INPUT_SCHEMA,
  execute: async (input, context) =>
    runPythonStage("reproduce", input, SHORT_STAGE_TIMEOUT_MS, context?.signal),
});

const repairTool = tool({
  name: "noxx_repair",
  description: "Role 3: Run Tirion repair attempts within strict retry limits.",
  inputSchema: STAGE_INPUT_SCHEMA,
  execute: async (input, context) =>
    runPythonStage("repair", input, REPAIR_STAGE_TIMEOUT_MS, context?.signal),
});

const verifyTool = tool({
  name: "noxx_verify",
  description: "Role 4: Verify hashes, baseline-fail/post-pass, tests, and SonarQube gate.",
  inputSchema: STAGE_INPUT_SCHEMA,
  execute: async (input, context) =>
    runPythonStage("verify", input, SHORT_STAGE_TIMEOUT_MS, context?.signal),
});

// RETIRED (Phase 8): this host-pipeline workflow is no longer served by omega/omega.studio.json. Omega Studio
// never loaded it (its retryOn function is not a JSON graph), and its repair stage targets the host pipeline,
// which refuses Tirion. It is kept only because the legacy unit tests import it. The single production-intended
// workflow is vmIssuePipelineWorkflow below (entry "noxx-vm-issue-pipeline").
export const issuePipelineWorkflow = defineWorkflow({
  name: "noxx-issue-pipeline",
  steps: [
    inputStep("input"),
    toolStep("triage", triageTool, {
      arguments: {
        issueNumber: "{{input.issueNumber}}",
        configPath: "{{input.configPath}}",
        runId: "{{input.runId}}",
        timeoutMs: "{{input.stageTimeoutMs}}",
      },
      retry: { maxAttempts: 2, backoffMs: 1000, backoffFactor: 2, retryOn: shouldRetryStageError },
      config: { timeout: WORKFLOW_STEP_TIMEOUT_CEILING_MS },
    }),
    toolStep("reproduce", reproduceTool, {
      arguments: {
        issueNumber: "{{input.issueNumber}}",
        configPath: "{{input.configPath}}",
        runId: "{{input.runId}}",
        timeoutMs: "{{input.stageTimeoutMs}}",
      },
      retry: { maxAttempts: 2, backoffMs: 1000, backoffFactor: 2, retryOn: shouldRetryStageError },
      config: { timeout: WORKFLOW_STEP_TIMEOUT_CEILING_MS },
    }),
    toolStep("repair", repairTool, {
      arguments: {
        issueNumber: "{{input.issueNumber}}",
        configPath: "{{input.configPath}}",
        runId: "{{input.runId}}",
        timeoutMs: "{{input.repairTimeoutMs}}",
      },
      retry: { maxAttempts: 1, backoffMs: 1000, backoffFactor: 1, retryOn: shouldRetryStageError },
      config: { timeout: WORKFLOW_STEP_TIMEOUT_CEILING_MS },
    }),
    toolStep("verify", verifyTool, {
      arguments: {
        issueNumber: "{{input.issueNumber}}",
        configPath: "{{input.configPath}}",
        runId: "{{input.runId}}",
        timeoutMs: "{{input.stageTimeoutMs}}",
      },
      retry: { maxAttempts: 1, backoffMs: 1000, backoffFactor: 1, retryOn: shouldRetryStageError },
      config: { timeout: WORKFLOW_STEP_TIMEOUT_CEILING_MS },
    }),
    outputStep("final", {
      input: {
        triage: "{{nodes.triage.content}}",
        reproduce: "{{nodes.reproduce.content}}",
        repair: "{{nodes.repair.content}}",
        verify: "{{nodes.verify.content}}",
      } satisfies Record<string, JsonValue>,
    }),
  ],
  edges: [
    workflowEdge("input", "triage"),
    workflowEdge("triage", "reproduce", {
      kind: "branch",
      condition: { path: "output.content.actionable", equals: true },
    }),
    workflowEdge("triage", "final", { kind: "fallback" }),
    workflowEdge("reproduce", "repair", {
      kind: "branch",
      condition: { path: "output.content.baseline_failed", equals: true },
    }),
    workflowEdge("reproduce", "final", { kind: "fallback" }),
    workflowEdge("repair", "verify"),
    workflowEdge("verify", "final"),
  ],
});

// ---- Phase 7: the disposable-VM pipeline (repair = real Tirion in guest-v5, verify = fresh guest-v4) ----------
//
// Every step has maxAttempts 1 and NO retryOn function: Omega Studio only loads graphs that are plain JSON,
// and a stage that spent provider requests must never be re-run by an automatic retry. Each Python stage is
// idempotent over Noxx's durable run store, so Omega's own re-execution of an interrupted step (Continue)
// returns the sealed record of a completed stage, and an interrupted repair is never replayed without an
// explicit, recorded authorization.
const VM_STAGE_TIMEOUT_MS = resolveEnvTimeoutMs("NOXX_VM_STAGE_TIMEOUT_MS", 15 * 60 * 1000);
const VM_REPAIR_TIMEOUT_MS = resolveEnvTimeoutMs("NOXX_VM_REPAIR_TIMEOUT_MS", 45 * 60 * 1000);

function vmStageTool(
  stage: "triage" | "reproduce" | "repair" | "verify",
  description: string,
  timeoutMs: number,
) {
  return tool({
    name: `noxx_vm_${stage}`,
    description,
    inputSchema: STAGE_INPUT_SCHEMA,
    // Truthful: re-executing a stage has the same effect. A completed stage returns its sealed record, reproduce
    // and verify spend nothing, and repair refuses to replay an interrupted attempt without a recorded
    // authorization (it never re-sends provider requests by itself). This lets Omega's journal re-run a step
    // that was interrupted mid-flight instead of failing it as "indeterminate"; succeeded steps still replay.
    annotations: { idempotent: true, openWorld: false },
    execute: async (input, context) =>
      runPythonStage(stage, input, timeoutMs, context?.signal, "noxx.vm.stage_cli"),
  });
}

const VM_STEP_ARGUMENTS = {
  issueNumber: "{{input.issueNumber}}",
  configPath: "{{input.configPath}}",
  runId: "{{input.runId}}",
};
const VM_NO_RETRY = { maxAttempts: 1 };

export const vmIssuePipelineWorkflow = defineWorkflow({
  name: "noxx-vm-issue-pipeline",
  steps: [
    inputStep("input"),
    toolStep("triage", vmStageTool("triage", "Role 1: deterministic intake; pins issue, baseline and reproducer hash.", VM_STAGE_TIMEOUT_MS), {
      arguments: { ...VM_STEP_ARGUMENTS, timeoutMs: "{{input.stageTimeoutMs}}" },
      retry: VM_NO_RETRY,
      config: { timeout: VM_STAGE_TIMEOUT_MS + 60_000 },
    }),
    toolStep("reproduce", vmStageTool("reproduce", "Role 2: run the hash-locked reproducer on the baseline in a fresh guest.", VM_STAGE_TIMEOUT_MS), {
      arguments: { ...VM_STEP_ARGUMENTS, timeoutMs: "{{input.stageTimeoutMs}}" },
      retry: VM_NO_RETRY,
      config: { timeout: VM_STAGE_TIMEOUT_MS + 60_000 },
    }),
    toolStep("repair", vmStageTool("repair", "Role 3: one real Tirion repair attempt in a disposable guest via the provider broker.", VM_REPAIR_TIMEOUT_MS), {
      arguments: { ...VM_STEP_ARGUMENTS, timeoutMs: "{{input.repairTimeoutMs}}" },
      retry: VM_NO_RETRY,
      config: { timeout: VM_REPAIR_TIMEOUT_MS + 60_000 },
    }),
    toolStep("verify", vmStageTool("verify", "Role 4: unchanged reproducer + tests on the candidate in a fresh guest; gates.", VM_STAGE_TIMEOUT_MS), {
      arguments: { ...VM_STEP_ARGUMENTS, timeoutMs: "{{input.stageTimeoutMs}}" },
      retry: VM_NO_RETRY,
      config: { timeout: VM_STAGE_TIMEOUT_MS + 60_000 },
    }),
    outputStep("final", {
      input: {
        triage: "{{nodes.triage.content}}",
        reproduce: "{{nodes.reproduce.content}}",
        repair: "{{nodes.repair.content}}",
        verify: "{{nodes.verify.content}}",
      } satisfies Record<string, JsonValue>,
    }),
  ],
  edges: [
    workflowEdge("input", "triage"),
    workflowEdge("triage", "reproduce", { kind: "branch", condition: { path: "output.content.actionable", equals: true } }),
    workflowEdge("triage", "final", { kind: "fallback" }),
    workflowEdge("reproduce", "repair", { kind: "branch", condition: { path: "output.content.baseline_failed", equals: true } }),
    workflowEdge("reproduce", "final", { kind: "fallback" }),
    workflowEdge("repair", "verify", { kind: "branch", condition: { path: "output.content.candidate_ready", equals: true } }),
    workflowEdge("repair", "final", { kind: "fallback" }),
    workflowEdge("verify", "final"),
  ],
});

/**
 * Omega Studio runtime application required by `@future-agi/omega` to bind a
 * runnable workflow fixture without duplicating the workflow's tool definitions.
 */
export const app = createOmega();
