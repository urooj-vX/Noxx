"""Regular-code one-page morning report generator and PR body formatter (no LLM/agent)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from noxx.models import GitHubIssue, IssueCheckpoint, Outcome, Stage, VerificationResult, utc_now_iso
from noxx.state import CheckpointStore

if TYPE_CHECKING:
    from noxx.publication import VerificationManifest


def build_draft_pr_body(
    issue: GitHubIssue,
    checkpoint: IssueCheckpoint,
    verify_res: VerificationResult,
    *,
    commit_sha: str,
    diff_stat: str,
    project_key: str = "",
    server_url: str = "",
    manifest: VerificationManifest | None = None,
) -> str:
    """Build a consistent draft PR body containing all 5 verification gates and full provenance.

    When `manifest` is given (always, for real publication) every provenance value — reproducer
    SHA-256, baseline, diff fingerprint, Sonar analysisId/ceTaskId/project/server — is taken from
    the validated immutable manifest, never from mutable checkpoint verification state.
    """
    repro_sha = ""
    if checkpoint.reproducer:
        repro_sha = str(checkpoint.reproducer.get("sha256", ""))
    analysis_id = verify_res.sonar_analysis_id
    ce_task_id = verify_res.sonar_ce_task_id
    baseline_sha = checkpoint.baseline_commit or ""
    diff_fp = verify_res.diff_fingerprint or ""
    if manifest is not None:
        repro_sha = manifest.reproducer_sha256
        analysis_id = manifest.sonar_analysis_id
        ce_task_id = manifest.sonar_ce_task_id
        baseline_sha = manifest.baseline_commit
        diff_fp = manifest.diff_fingerprint
        project_key = manifest.sonar_project_key
        server_url = manifest.sonar_server_url
    analysis_note = f", analysisId=`{analysis_id}`" if analysis_id else ""
    ce_note = f", ceTaskId=`{ce_task_id}`" if ce_task_id else ""
    proj_note = f", projectKey=`{project_key}`" if project_key else ""
    srv_note = f", serverUrl=`{server_url.rstrip('/')}`" if server_url else ""
    scope_note = (
        f" (scope: `{verify_res.test_scope}`, command: `{' '.join(verify_res.relevant_test_command)}`)"
        if verify_res.relevant_test_command
        else ""
    )
    diag_line = (
        f"- Diagnostic full-suite result: passed=`{verify_res.diagnostic_full_suite_passed}` "
        f"({verify_res.diagnostic_full_suite_summary})\n"
        if verify_res.diagnostic_full_suite_executed
        else ""
    )
    manifest_line = f"Verification_manifest: `{manifest.manifest_sha256}`\n" if manifest is not None else ""
    return (
        f"Automated Night Shift draft PR for #{issue.number}.\n\n"
        "### Verification Gates\n"
        f"- Baseline reproducer failed: `{verify_res.baseline_reproducer_failed}`\n"
        f"- Reproducer hash unchanged (`{repro_sha}`): `{verify_res.reproducer_hash_unchanged}`\n"
        f"- Post-patch reproducer passed: `{verify_res.post_patch_reproducer_passed}`\n"
        f"- Existing tests passed{scope_note}: `{verify_res.existing_tests_passed}`\n"
        f"- SonarQube quality gate passed: `{verify_res.sonarqube_gate_passed}` "
        f"({verify_res.sonar_details}{analysis_note}{ce_note}{proj_note}{srv_note})\n"
        f"{diag_line}\n"
        f"Commit: `{commit_sha}`\n"
        f"Baseline: `{baseline_sha}`\n"
        f"Diff_fingerprint: `{diff_fp}`\n"
        f"{manifest_line}"
        f"{diff_stat}\n"
    )


def classify_checkpoint_status(cp: IssueCheckpoint) -> str:
    """Classify an issue checkpoint into one explicit operational/verification state."""
    if cp.failure_kind == "manual_review_required":
        return "manual review required"
    if cp.failure_kind == "verification_invalidated":
        return "manual review required"
    if cp.failure_kind in ("publication_lock_contention", "publication_pending_reconciliation"):
        return f"incomplete ({cp.failure_kind})"
    if cp.outcome == Outcome.REPRODUCED_AND_FIXED:
        if cp.failure_kind == "existing_verified_pr":
            return "existing verified pr"
        return "verified fix"
    if cp.stage == Stage.FAILED or cp.failure_kind in ("execution_failure", "resumable_failure"):
        return "execution failure"
    if cp.outcome == Outcome.REPRODUCED_ONLY:
        if cp.failure_kind == "verification_failure" or (
            cp.verification and cp.verification.get("failure_reasons")
        ):
            return "verification failure"
        return "reproduced only"
    if cp.outcome == Outcome.COULD_NOT_REPRODUCE:
        return "couldn't reproduce"
    if cp.error:
        return "execution failure"
    return f"incomplete ({cp.stage.value})"


def render_morning_report(
    checkpoints: list[IssueCheckpoint],
    *,
    run_id: str,
    target_repo: str,
    log_path: Path | None = None,
) -> str:
    """Render a concise one-page Markdown morning report from durable checkpoints."""
    fixed = [c for c in checkpoints if c.outcome == Outcome.REPRODUCED_AND_FIXED]
    repro_only = [c for c in checkpoints if c.outcome == Outcome.REPRODUCED_ONLY]
    no_repro = [c for c in checkpoints if c.outcome == Outcome.COULD_NOT_REPRODUCE]
    statuses = [classify_checkpoint_status(c) for c in checkpoints]
    verification_failures = [c for c, st in zip(checkpoints, statuses) if st == "verification failure"]
    manual_reviews = [c for c, st in zip(checkpoints, statuses) if st == "manual review required"]
    exec_failures = [c for c, st in zip(checkpoints, statuses) if st == "execution failure"]
    incomplete = [c for c, st in zip(checkpoints, statuses) if st.startswith("incomplete ")]

    lines: list[str] = [
        f"# Noxx Morning Report — Run `{run_id}`",
        "",
        f"- **Generated (UTC):** {utc_now_iso()}",
        f"- **Target repo:** `{target_repo or 'local'}`",
        f"- **Issues queued/processed:** {len(checkpoints)}",
        f"- **Reproduced and fixed:** {len(fixed)} (`verified fix`)",
        f"- **Reproduced only:** {len(repro_only)}",
        f"- **Verification failures:** {len(verification_failures)}",
        f"- **Couldn't reproduce:** {len(no_repro)}",
        f"- **Execution failures:** {len(exec_failures)}",
    ]
    if manual_reviews:
        lines.append(f"- **Manual review required:** {len(manual_reviews)}")
    if incomplete:
        lines.append(f"- **Incomplete / interrupted:** {len(incomplete)}")
    if log_path is not None:
        lines.append(f"- **Structured run log:** `{log_path}`")

    lines.extend(
        [
            "",
            "## Summary",
            "",
            "| Issue | Title | Outcome | Classification | Attempts | SonarQube | Draft PR |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )

    for cp, status_label in zip(checkpoints, statuses):
        outcome_str = cp.outcome.value if cp.outcome else f"incomplete ({cp.stage.value})"
        sonar_status = "-"
        if cp.verification:
            sonar_status = "PASS" if cp.verification.get("sonarqube_gate_passed") else "FAIL"
        pr_cell = cp.draft_pr_url or "-"
        safe_title = cp.issue_title.replace("|", "\\|")[:60]
        lines.append(
            f"| #{cp.issue_number} | {safe_title} | {outcome_str} | {status_label} | "
            f"{len(cp.repair_attempts)} | {sonar_status} | {pr_cell} |"
        )

    lines.extend(["", "## Notes & Failure Details", ""])
    for cp, status_label in zip(checkpoints, statuses):
        lines.append(f"### #{cp.issue_number}: {cp.issue_title} — `{status_label}`")
        if cp.draft_pr_url:
            lines.append(f"- Draft PR: {cp.draft_pr_url}")
        if cp.reproducer:
            sha_short = str(cp.reproducer.get("sha256", ""))[:12]
            method = str(cp.reproducer.get("reproduction_method", "")).strip()
            method_note = f", method=`{method}`" if method else ""
            lines.append(
                f"- Reproducer hash: `{sha_short or 'none'}` (`{cp.reproducer.get('path', '')}`{method_note})"
            )
        if cp.repair_attempts:
            for att in cp.repair_attempts:
                if "repair_outcome" in att or "patch_applied" in att:
                    excerpt = str(att.get("tirion_excerpt", "")).strip()
                    suffix = f", excerpt=`{excerpt[:180]}`" if excerpt else ""
                    lines.append(
                        f"- Repair attempt {att.get('attempt', '?')}: "
                        f"repair_outcome=`{att.get('repair_outcome') or att.get('tirion_outcome', '-')}`, "
                        f"patch_applied=`{att.get('patch_applied', False)}`, "
                        f"cli_outcome=`{att.get('cli_outcome') or '-'}`"
                        f"{suffix}"
                    )
        if cp.verification:
            v_scope = cp.verification.get("test_scope")
            v_cmd = cp.verification.get("relevant_test_command")
            if v_scope and v_cmd:
                lines.append(f"- Test scope: `{v_scope}` (`{' '.join(str(x) for x in v_cmd)}`)")
            if cp.verification.get("diagnostic_full_suite_executed"):
                lines.append(
                    f"- Diagnostic full suite: passed=`{cp.verification.get('diagnostic_full_suite_passed')}` "
                    f"({cp.verification.get('diagnostic_full_suite_summary', '')})"
                )
        if cp.verification and cp.verification.get("failure_reasons"):
            for reason in cp.verification["failure_reasons"]:
                lines.append(f"- Verification failure: {reason}")
        elif cp.triage and not cp.triage.get("actionable", True):
            lines.append(f"- Triage note: {cp.triage.get('reason', 'not actionable')}")
        if cp.error:
            lines.append(f"- Execution error ({cp.failure_kind or cp.stage.value}): {cp.error}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_morning_report(
    store: CheckpointStore,
    *,
    run_id: str,
    target_repo: str,
    output_path: Path,
    log_path: Path | None = None,
) -> Path:
    """Load checkpoints for `run_id` and write the Markdown morning report."""
    checkpoints = store.list_checkpoints(run_id)
    content = render_morning_report(
        checkpoints,
        run_id=run_id,
        target_repo=target_repo,
        log_path=log_path,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8")
    return output_path
