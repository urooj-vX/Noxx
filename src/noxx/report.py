"""Regular-code one-page morning report generator (no LLM/agent)."""

from __future__ import annotations

from pathlib import Path

from noxx.models import IssueCheckpoint, Outcome, utc_now_iso
from noxx.state import CheckpointStore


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
    incomplete = [c for c in checkpoints if c.outcome is None]

    lines: list[str] = [
        f"# Noxx Morning Report — Run `{run_id}`",
        "",
        f"- **Generated (UTC):** {utc_now_iso()}",
        f"- **Target repo:** `{target_repo or 'local'}`",
        f"- **Issues processed:** {len(checkpoints)}",
        f"- **Reproduced and fixed:** {len(fixed)}",
        f"- **Reproduced only:** {len(repro_only)}",
        f"- **Couldn't reproduce:** {len(no_repro)}",
    ]
    if incomplete:
        lines.append(f"- **Incomplete / interrupted:** {len(incomplete)}")
    if log_path is not None:
        lines.append(f"- **Structured run log:** `{log_path}`")

    lines.extend(
        [
            "",
            "## Summary",
            "",
            "| Issue | Title | Outcome | Attempts | SonarQube | Draft PR |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )

    for cp in checkpoints:
        outcome_str = cp.outcome.value if cp.outcome else f"incomplete ({cp.stage.value})"
        sonar_status = "-"
        if cp.verification:
            sonar_status = "PASS" if cp.verification.get("sonarqube_gate_passed") else "FAIL"
        pr_cell = cp.draft_pr_url or "-"
        safe_title = cp.issue_title.replace("|", "\\|")[:60]
        lines.append(
            f"| #{cp.issue_number} | {safe_title} | {outcome_str} | "
            f"{len(cp.repair_attempts)} | {sonar_status} | {pr_cell} |"
        )

    lines.extend(["", "## Notes & Failure Details", ""])
    for cp in checkpoints:
        outcome_str = cp.outcome.value if cp.outcome else f"incomplete ({cp.stage.value})"
        lines.append(f"### #{cp.issue_number}: {cp.issue_title} — `{outcome_str}`")
        if cp.draft_pr_url:
            lines.append(f"- Draft PR: {cp.draft_pr_url}")
        if cp.reproducer:
            sha_short = str(cp.reproducer.get("sha256", ""))[:12]
            lines.append(f"- Reproducer hash: `{sha_short}` (`{cp.reproducer.get('path', '')}`)")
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
        if cp.verification and cp.verification.get("failure_reasons"):
            for reason in cp.verification["failure_reasons"]:
                lines.append(f"- Failure: {reason}")
        elif cp.triage and not cp.triage.get("actionable", True):
            lines.append(f"- Triage note: {cp.triage.get('reason', 'not actionable')}")
        elif cp.error:
            lines.append(f"- Error: {cp.error}")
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
