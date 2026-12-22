/**
 * Exports a recorded Noxx state directory as a publishable evidence bundle for demo mode.
 *
 *   node scripts/export-evidence.ts --state <state-dir> --name <bundle-id> --label "<what this run demonstrates>"
 *
 * Only artifacts listed in docs/FRONTEND_HANDOFF.md are copied. Omega's private store, tokens, logs, locks and
 * spec.json are never copied; spec.json is replaced by a projection without local paths or credential
 * locations. Every string is scrubbed of absolute paths. A manifest records the SHA-256 of each original
 * file and which files the scrub changed, so a changed sealed record is reported, never passed off as intact.
 * Candidate file contents are read with git and verified against the sealed repair record.
 */
import { createHash } from "node:crypto";
import { existsSync, lstatSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { basename, dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { scrubDeep, scrubString } from "../src/lib/evidence/scrub.ts";
import { readCandidateFiles } from "../src/lib/evidence/git-blobs.ts";
import { byCodeUnit } from "../src/lib/sort.ts";

const args = new Map<string, string>();
for (let i = 2; i < process.argv.length; i += 2) args.set(process.argv[i]!.replace(/^--/, ""), process.argv[i + 1] ?? "");
const state = resolve(args.get("state") ?? "");
const name = args.get("name") ?? "";
const label = args.get("label") ?? "";
if (!/^[a-z0-9][a-z0-9-]{0,63}$/.test(name) || !existsSync(join(state, "events.jsonl"))) {
  console.error("usage: export-evidence.ts --state <state-dir with events.jsonl> --name <lowercase-id> --label <text>");
  process.exit(2);
}
const out = join(dirname(fileURLToPath(import.meta.url)), "..", "evidence", name);
rmSync(out, { recursive: true, force: true });
mkdirSync(out, { recursive: true });

const sha = (b: Buffer | string) => createHash("sha256").update(b).digest("hex");
const manifest: { path: string; original_sha256: string; exported_sha256: string; scrubbed: boolean }[] = [];

function copy(rel: string, transform?: (text: string) => string) {
  const src = join(state, rel);
  if (!existsSync(src) || !lstatSync(src).isFile()) return;
  const raw = readFileSync(src);
  let text = raw.toString("utf8");
  text = transform ? transform(text) : scrubString(text);
  const dst = join(out, rel);
  mkdirSync(dirname(dst), { recursive: true });
  writeFileSync(dst, text);
  manifest.push({ path: rel, original_sha256: sha(raw), exported_sha256: sha(text), scrubbed: sha(raw) !== sha(text) });
}
const list = (rel: string) => (existsSync(join(state, rel)) ? readdirSync(join(state, rel)).sort(byCodeUnit) : []);

for (const f of ["events.jsonl", "morning-report.json", "morning-report.md", "queue.json", "watch.json"]) copy(f);
for (const f of list("queue.d")) if (/^\d+\.json$/.test(f)) copy(`queue.d/${f}`);
for (const f of list("dispatch")) if (/^\d+\.\d+\.json$/.test(f)) copy(`dispatch/${f}`);

for (const n of list("issues")) {
  if (!/^\d+$/.test(n)) continue;
  const base = `issues/${n}`;
  for (const f of ["report.json", "budget.json"]) copy(`${base}/${f}`);
  for (const f of list(`${base}/stages`)) if (/^(triage|reproduce|repair|verify)\.json$/.test(f)) copy(`${base}/stages/${f}`);
  for (const f of list(`${base}/attempts`)) if (/^\d+\.(started|finished|replay-authorized)\.json$/.test(f)) copy(`${base}/attempts/${f}`);

  const specPath = join(state, base, "spec.json");
  if (!existsSync(specPath)) continue;
  const spec = JSON.parse(readFileSync(specPath, "utf8"));
  const projected = scrubDeep({
    v: spec.v,
    run_id: spec.run_id,
    baseline: spec.baseline,
    issue: spec.issue,
    provenance: spec.provenance,
    provider: { mode: spec.provider?.mode, model: spec.provider?.model, fixture: spec.provider?.fixture },
    budget: spec.budget,
    max_repair_attempts: spec.max_repair_attempts,
    repair_seconds: spec.repair_seconds,
    sonar: spec.sonar ? { enabled: spec.sonar.enabled, project_key: spec.sonar.project_key } : undefined,
    _projection: "spec.json projected for publication: repository, VM and credential-file locations removed",
  });
  writeFileSync(join(out, base, "spec.public.json"), JSON.stringify(projected, null, 2) + "\n");

  const repairPath = join(state, base, "stages", "repair.json");
  if (existsSync(repairPath)) {
    const repair = JSON.parse(readFileSync(repairPath, "utf8"));
    const o = repair.outputs ?? {};
    if (o.candidate && typeof spec.repo === "string" && existsSync(spec.repo)) {
      const files = await readCandidateFiles(spec.repo, repair.baseline, o.candidate, o.files ?? {});
      writeFileSync(join(out, base, "candidate-files.json"), JSON.stringify(scrubDeep(files), null, 2) + "\n");
    }
  }
}

writeFileSync(
  join(out, "EVIDENCE.json"),
  JSON.stringify(
    {
      bundle: name,
      label,
      source_state_dir: basename(dirname(state)) + "/" + basename(state),
      exported_at: new Date().toISOString(),
      note: "Recorded Noxx run exported for demo mode. Files are byte-identical to the originals except where scrubbed is true.",
      files: manifest,
    },
    null,
    2,
  ) + "\n",
);
console.log(`${name}: ${manifest.length} files, ${manifest.filter((m) => m.scrubbed).length} scrubbed`);
