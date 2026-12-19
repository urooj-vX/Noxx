"""Command-line interface for Noxx."""

from __future__ import annotations

import argparse
from pathlib import Path

from noxx.config import NoxxConfig, load_config
from noxx.github_client import GhCliClient
from noxx.logging_utils import RunLogger
from noxx.pipeline import IssuePipeline, new_run_id
from noxx.report import write_morning_report
from noxx.sandbox import SandboxRunner
from noxx.sonarqube import SonarQubeClient
from noxx.state import CheckpointStore
from noxx.tirion_runner import TirionCliRunner


def _build_pipeline(
    cfg: NoxxConfig,
    *,
    run_id: str,
) -> tuple[CheckpointStore, RunLogger, IssuePipeline]:
    store = CheckpointStore(cfg.state_db_path)
    logger = RunLogger(cfg.logs_dir, run_id)
    gh = GhCliClient(issue_repo=cfg.github.issue_repo, fork_repo=cfg.github.fork_repo)
    env_dir = cfg.config_path.parent if cfg.config_path else Path.cwd()
    sandbox = SandboxRunner(
        cfg.sandbox_home_dir,
        require_os_sandbox=cfg.sandbox.require_os_sandbox,
        allow_network=cfg.sandbox.allow_network,
        sandbox_exec_binary=cfg.sandbox.sandbox_exec_binary,
        tirion_home=cfg.tirion_home_dir,
        denied_read_paths=[
            cfg.state_db_path,
            cfg.logs_dir,
            cfg.paths.runtime_dir / "git_meta",
            cfg.paths.target_repo_dir,
            env_dir / ".env",
        ],
    )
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="noxx", description="Night Shift autonomous issue fixer.")
    sub = parser.add_subparsers(dest="command", required=True)

    for cmd_name in ("run-one", "run-queue", "resume", "report"):
        p = sub.add_parser(cmd_name)
        p.add_argument("--config", type=Path, default=Path("noxx.toml"), help="Path to noxx.toml")
        p.add_argument("--run-id", type=str, default="", help="Optional run ID")
        if cmd_name == "run-one":
            p.add_argument("--issue", type=int, required=True, help="GitHub issue number")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    run_id = args.run_id or new_run_id()

    if args.command == "run-one":
        store, logger, pipeline = _build_pipeline(cfg, run_id=run_id)
        store.start_run(run_id)
        try:
            issue = pipeline.github.get_issue(args.issue)
            cp = pipeline.process_issue(run_id, issue)
            store.finish_run(run_id, "completed")
        except Exception as exc:
            store.finish_run(run_id, "failed")
            logger.log("run_failed", level="ERROR", details={"error": str(exc)})
            raise
        report_path = write_morning_report(
            store,
            run_id=run_id,
            target_repo=cfg.github.fork_repo,
            output_path=cfg.report_path,
            log_path=logger.run_log_path,
        )
        print(
            f"Issue #{cp.issue_number}: {cp.outcome.value if cp.outcome else cp.stage.value} "
            f"(report: {report_path})"
        )
        return 0

    if args.command == "run-queue":
        store, logger, pipeline = _build_pipeline(cfg, run_id=run_id)
        issues = pipeline.github.list_issues(
            label=cfg.github.issue_label,
            limit=cfg.github.max_issues,
        )
        checkpoints = pipeline.run_queue(run_id, issues)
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
        checkpoints = pipeline.resume_run(target_run_id)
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
