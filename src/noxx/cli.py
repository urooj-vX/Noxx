"""Command-line interface for Noxx."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from noxx.config import NoxxConfig, load_config
from noxx.github_client import GhCliClient
from noxx.logging_utils import RunLogger
from noxx.pipeline import IssuePipeline, new_run_id, validate_selected_queue_issues
from noxx.report import write_morning_report
from noxx.sandbox import SandboxRunner
from noxx.sonarqube import SonarQubeClient
from noxx.state import CheckpointStore
from noxx.tirion_runner import TirionCliRunner

# Phase 8: the canonical execution path is `noxx night-shift` (real Omega orchestrating disposable VMs; Tirion
# only inside a guest). The legacy host pipeline (`run-one`, `run-queue`, `resume`) ran target code on the host
# under sandbox-exec and could never run Tirion (it is refused on the host), so it is disabled. This flag exists
# only for in-process tests of the legacy fixtures; it is deliberately not reachable from noxx.toml, the
# environment or the command line.
_LEGACY_HOST_PIPELINE_FOR_TESTS = False
LEGACY_COMMANDS = ("run-one", "run-queue", "resume")
LEGACY_REFUSAL = (
    "noxx: '{cmd}' ran the retired host-side pipeline and is disabled. Untrusted code and Tirion run only in "
    "disposable VMs orchestrated by Omega: use `noxx night-shift --plan PLAN.json --state-dir DIR` "
    "(see PHASE_8_REAL_WORLD_INTEGRATION_REPORT.md)."
)


def _build_pipeline(
    cfg: NoxxConfig,
    *,
    run_id: str,
) -> tuple[CheckpointStore, RunLogger, IssuePipeline]:
    store = CheckpointStore(cfg.state_db_path)
    logger = RunLogger(cfg.logs_dir, run_id)
    gh = GhCliClient(
        issue_repo=cfg.github.issue_repo,
        fork_repo=cfg.github.fork_repo,
        timeout_seconds=cfg.github.gh_timeout_seconds,
    )
    sandbox = SandboxRunner.from_config(cfg)
    tirion = TirionCliRunner(cfg.tirion, sandbox=sandbox, tirion_home=cfg.tirion_home_dir)
    sonar = SonarQubeClient(cfg.sonarqube, sandbox=sandbox)
    pipeline = IssuePipeline(
        config=cfg,
        store=store,
        logger=logger,
        github=gh,
        tirion=tirion,
        sonar=sonar,
    )
    return store, logger, pipeline


def _safe_write_report_on_failure(
    store: CheckpointStore,
    *,
    run_id: str,
    target_repo: str,
    output_path: Path,
    log_path: Path,
) -> None:
    """Best-effort morning report generation on failure without masking active exceptions."""
    try:
        write_morning_report(
            store,
            run_id=run_id,
            target_repo=target_repo,
            output_path=output_path,
            log_path=log_path,
        )
    except Exception as report_exc:  # noqa: BLE001
        print(
            f"[noxx] warning: failed to write morning report after error: {report_exc}",
            file=sys.stderr,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="noxx", description="Night Shift autonomous issue fixer.")
    sub = parser.add_subparsers(dest="command", required=True)

    for cmd_name in ("run-one", "run-queue", "resume", "report"):
        p = sub.add_parser(cmd_name)
        p.add_argument("--config", type=Path, default=Path("noxx.toml"), help="Path to noxx.toml")
        p.add_argument("--run-id", type=str, default="", help="Optional run ID")
        if cmd_name == "run-one":
            p.add_argument("--issue", type=int, required=True, help="GitHub issue number")

    ns = sub.add_parser("night-shift", help="Canonical: run an issue queue through Omega + disposable VMs")
    ns.add_argument("night_args", nargs=argparse.REMAINDER, help="arguments for python -m noxx.vm.night_shift")

    # Phase 1 U1 (Phase 0D M3): the only way an executable bit can be accepted from repair output.
    ap = sub.add_parser("approve-exec", help="Approve one executable entry for one issue, baseline and blob")
    ap.add_argument("--config", type=Path, default=Path("noxx.toml"), help="Path to noxx.toml")
    ap.add_argument("--issue", type=int, required=True)
    ap.add_argument("--baseline", required=True, help="40-hex baseline commit")
    ap.add_argument("--path", required=True, help="Repository-relative path")
    ap.add_argument("--blob", required=True, help="40-hex git blob SHA of the exact approved content")

    args = parser.parse_args(argv)
    if args.command == "night-shift":
        from noxx.vm.night_shift import main as night_shift_main
        return night_shift_main(args.night_args)
    if args.command in LEGACY_COMMANDS and _LEGACY_HOST_PIPELINE_FOR_TESTS is not True:
        print(LEGACY_REFUSAL.format(cmd=args.command), file=sys.stderr)
        return 2
    cfg = load_config(args.config)
    if args.command == "approve-exec":
        CheckpointStore(cfg.state_db_path).record_exec_bit_approval(
            issue_number=args.issue,
            baseline_commit=args.baseline.strip().lower(),
            path=args.path,
            blob_sha=args.blob.strip().lower(),
            approved_by="cli",
        )
        print(f"Approved executable entry {args.path!r} (blob {args.blob[:12]}) for issue #{args.issue}.")
        return 0
    run_id = getattr(args, "run_id", "") or new_run_id()

    if args.command == "run-one":
        store, logger, pipeline = _build_pipeline(cfg, run_id=run_id)
        cp = None
        run_started = False
        active_exc: BaseException | None = None
        report_path = cfg.report_path
        try:
            store.start_run(run_id)
            run_started = True
            issue = pipeline.github.get_issue(args.issue)
            cp = pipeline.process_issue(run_id, issue)
            store.finish_run(run_id, "completed")
        except BaseException as exc:
            active_exc = exc
            if run_started:
                try:
                    store.finish_run(run_id, "failed")
                except Exception as db_exc:  # noqa: BLE001
                    print(
                        f"[noxx] warning: failed to mark run {run_id!r} failed: {db_exc}",
                        file=sys.stderr,
                    )
            try:
                logger.log("run_failed", level="ERROR", details={"error": str(exc)})
            except Exception as log_exc:  # noqa: BLE001
                print(
                    f"[noxx] warning: failed to log run failure: {log_exc}",
                    file=sys.stderr,
                )
            raise
        finally:
            if active_exc is not None:
                if run_started:
                    _safe_write_report_on_failure(
                        store,
                        run_id=run_id,
                        target_repo=cfg.github.fork_repo,
                        output_path=cfg.report_path,
                        log_path=logger.run_log_path,
                    )
            else:
                report_path = write_morning_report(
                    store,
                    run_id=run_id,
                    target_repo=cfg.github.fork_repo,
                    output_path=cfg.report_path,
                    log_path=logger.run_log_path,
                )
        assert cp is not None
        print(
            f"Issue #{cp.issue_number}: {cp.outcome.value if cp.outcome else cp.stage.value} "
            f"(report: {report_path})"
        )
        return 0

    if args.command == "run-queue":
        store, logger, pipeline = _build_pipeline(cfg, run_id=run_id)
        checkpoints = []
        queue_started = False
        active_exc = None
        report_path = cfg.report_path
        try:
            issues = pipeline.github.list_issues(
                label=cfg.github.issue_label,
                limit=cfg.github.max_issues + 1,
            )
            validate_selected_queue_issues(
                issues,
                max_issues=cfg.github.max_issues,
                expected_queue_size=cfg.github.expected_queue_size,
                reject_duplicates=True,
            )
            queue_started = True
            checkpoints = pipeline.run_queue(run_id, issues)
        except BaseException as exc:
            active_exc = exc
            raise
        finally:
            if active_exc is not None:
                if queue_started:
                    _safe_write_report_on_failure(
                        store,
                        run_id=run_id,
                        target_repo=cfg.github.fork_repo,
                        output_path=cfg.report_path,
                        log_path=logger.run_log_path,
                    )
            else:
                report_path = write_morning_report(
                    store,
                    run_id=run_id,
                    target_repo=cfg.github.fork_repo,
                    output_path=cfg.report_path,
                    log_path=logger.run_log_path,
                )
        print(f"Processed {len(checkpoints)} issue(s). Morning report: {report_path}")
        return 0

    if args.command == "resume":
        store = CheckpointStore(cfg.state_db_path)
        target_run_id = args.run_id or store.latest_run_id()
        if not target_run_id:
            print("No previous run found to resume.")
            return 1
        _, logger, pipeline = _build_pipeline(cfg, run_id=target_run_id)
        checkpoints = []
        active_exc = None
        report_path = cfg.report_path
        try:
            checkpoints = pipeline.resume_run(target_run_id)
        except BaseException as exc:
            active_exc = exc
            raise
        finally:
            if active_exc is not None:
                _safe_write_report_on_failure(
                    store,
                    run_id=target_run_id,
                    target_repo=cfg.github.fork_repo,
                    output_path=cfg.report_path,
                    log_path=logger.run_log_path,
                )
            else:
                report_path = write_morning_report(
                    store,
                    run_id=target_run_id,
                    target_repo=cfg.github.fork_repo,
                    output_path=cfg.report_path,
                    log_path=logger.run_log_path,
                )
        print(
            f"Resumed run {target_run_id}: finished {len(checkpoints)} incomplete issue(s). "
            f"Report: {report_path}"
        )
        return 0

    # report
    store = CheckpointStore(cfg.state_db_path)
    target_run_id = args.run_id or store.latest_run_id()
    if not target_run_id:
        print("No runs found in state store.")
        return 1
    logger = RunLogger(cfg.logs_dir, target_run_id)
    report_path = write_morning_report(
        store,
        run_id=target_run_id,
        target_repo=cfg.github.fork_repo,
        output_path=cfg.report_path,
        log_path=logger.run_log_path,
    )
    print(f"Morning report written to {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
