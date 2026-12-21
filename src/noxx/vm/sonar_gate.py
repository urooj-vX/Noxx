"""SonarQube Quality Gate for a VM candidate revision (Phase 8).

The candidate exists only as Git objects in the host clone. It is materialized from those objects into a fresh
owner-only directory: no checkout, no hooks, no filters, no `.git`, no symlinks or submodules. The existing
sandboxed `SonarQubeClient` scans it with `sonar.scm.revision=<candidate>`. The result is bound only when the
Compute Engine task of *this* scan reports exactly that revision, names its analysis and the gate is OK.

Everything else is INCOMPLETE or FAILED with a reason; nothing here can turn into a pass by default.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any

from ..git_ops import _cat_blobs, _ls_tree_full

MAX_FILES = 20000
MAX_BYTES = 200 * 1024 * 1024
SONAR_REASON_NONE = "no SonarQube Quality Gate result is bound to this exact candidate revision"


class MaterializeError(Exception):
    pass


def _safe_rel(path: str) -> PurePosixPath:
    p = PurePosixPath(path)
    if p.is_absolute() or not p.parts or any(x in ("", ".", "..", ".git") for x in p.parts) or "\\" in path:
        raise MaterializeError(f"unsafe tree path {path!r}")
    return p


def materialize_commit(repo: Path, commit: str, dest: Path) -> dict[str, Any]:
    """Write every regular file of `commit` under `dest` (which must not exist). Returns a manifest."""
    entries = _ls_tree_full(repo, commit)
    if len(entries) > MAX_FILES:
        raise MaterializeError(f"{len(entries)} entries exceeds {MAX_FILES}")
    skipped = sorted(p for p, (mode, _) in entries.items() if mode not in ("100644", "100755"))
    files = {p: sha for p, (mode, sha) in entries.items() if mode in ("100644", "100755")}
    blobs = _cat_blobs(repo, list(files.values()))
    if sum(len(blobs[s]) for s in set(files.values())) > MAX_BYTES:
        raise MaterializeError("candidate tree too large to analyse")
    dest.mkdir(mode=0o700)
    h = hashlib.sha256()
    for path in sorted(files):
        rel = _safe_rel(path)
        target = dest.joinpath(*rel.parts)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(blobs[files[path]])
        h.update(f"{path}\0{files[path]}\n".encode())
    return {"commit": commit, "files": len(files), "skipped_non_regular": skipped, "tree_manifest_sha256": h.hexdigest()}


def gate_unconfigured(candidate: str, why: str) -> dict[str, Any]:
    return {"status": "INCOMPLETE", "candidate": candidate, "reason": f"{SONAR_REASON_NONE} ({why})"}


def sonar_config_from_spec(sonar: dict[str, Any]):
    from ..config import SonarQubeConfig
    tf = sonar.get("token_file")
    return SonarQubeConfig(enabled=True, host_url=str(sonar["host_url"]), project_key=str(sonar["project_key"]),
                           organization=str(sonar.get("organization", "")), region=str(sonar.get("region", "")),
                           scanner_binary=str(sonar.get("scanner_binary", "sonar-scanner")),
                           token_env=str(sonar.get("token_env", "NOXX_SONAR_TOKEN_UNSET")),
                           token_file=Path(tf).expanduser() if tf else None,
                           wait_seconds=int(sonar.get("wait_seconds", 300)))


def _scan(client: Any, repo: Path, commit: str, dest: Path, version: str) -> tuple[dict[str, Any], Any]:
    manifest = materialize_commit(repo, commit, dest)
    return manifest, client.check_quality_gate(worktree_dir=dest, branch_name="", scm_revision=commit,
                                               project_version=version)


def _summary(res: Any) -> dict[str, Any]:
    return {"analysis_id": getattr(res, "analysis_id", ""), "ce_task_id": getattr(res, "ce_task_id", ""),
            "revision": getattr(res, "revision", ""), "status": getattr(res, "status", "")}


def run_candidate_gate(spec: dict[str, Any], repo: Path, candidate: str, *, client: Any = None,
                       work_root: Path | None = None) -> dict[str, Any]:
    """Analyse exactly `candidate` and return the bound gate record (never raises for Sonar problems).

    The run's baseline is analysed first under its own project version, so that the candidate's analysis has
    a new-code reference ("previous version") and the gate's new-code conditions are actually evaluated. A
    gate that evaluated no conditions is never accepted as OK.

    Every evaluation uses a FRESH, single-use project (`<project_key>-<candidate[:12]>-<nonce>`). With SCM
    disabled, SonarQube dates a re-detected issue by its first sighting in the project, so in a shared project a
    defect already seen in an earlier analysis (a previous candidate, or this candidate before a crash) is no
    longer "new code" and the gate can pass vacuously. Observed against a real server in Phase 8.1."""
    from .stage_cli import bind_sonar_result
    sonar = spec.get("sonar") or {}
    if not sonar.get("enabled"):
        return gate_unconfigured(candidate, "SonarQube is not configured for this run")
    for k in ("host_url", "project_key"):
        if not sonar.get(k):
            return gate_unconfigured(candidate, f"sonar.{k} missing")
    if client is None and not sonar.get("accept_best_effort_scanner_forking"):
        # sonar-scanner launches a JVM; the host sandbox only permits that under the explicit, documented
        # best-effort descendant-containment risk acceptance (12.2.11 R2). Never assumed silently.
        return gate_unconfigured(candidate, "sonar.accept_best_effort_scanner_forking is not set")
    baseline = spec.get("baseline")
    if client is None:
        sonar = dict(sonar, project_key=f"{sonar['project_key']}-{candidate[:12]}-{secrets.token_hex(4)}")
    started = time.time()
    tmp = Path(tempfile.mkdtemp(prefix="noxx-sonar-cand-", dir=str(work_root) if work_root else None))
    try:
        if client is None:
            from ..sandbox import SandboxRunner
            from ..sonarqube import SonarQubeClient
            sb = SandboxRunner(tmp / "sandbox-home", require_os_sandbox=True,
                               best_effort_forking_profiles=["sonar_scanner"])
            client = SonarQubeClient(sonar_config_from_spec(sonar), sandbox=sb)
        base_rec: dict[str, Any] | None = None
        try:
            if baseline and baseline != candidate:
                _bm, bres = _scan(client, repo, baseline, tmp / "baseline", f"baseline-{baseline[:12]}")
                base_rec = _summary(bres)
                if getattr(bres, "revision", "") != baseline or not getattr(bres, "analysis_id", ""):
                    return {"status": "INCOMPLETE", "candidate": candidate, "baseline_analysis": base_rec,
                            "reason": f"{SONAR_REASON_NONE} (the baseline reference analysis could not be bound: "
                                      f"{getattr(bres, 'status', '?')})"}
            manifest, res = _scan(client, repo, candidate, tmp / "src", f"candidate-{candidate[:12]}")
        except MaterializeError as e:
            return {"status": "FAILED", "candidate": candidate, "reason": f"materialization refused: {e}"}
        except Exception as e:  # noqa: BLE001
            return {"status": "INCOMPLETE", "candidate": candidate,
                    "reason": f"{SONAR_REASON_NONE} (analysis error {type(e).__name__}: {str(e)[:200]})"}
        bound = bind_sonar_result(res, candidate)
        conditions = list(getattr(res, "conditions", []) or [])[:50]
        bound.update({
            "sonar_status": getattr(res, "status", ""), "analysis_revision": getattr(res, "revision", ""),
            "server_url": getattr(res, "server_url", ""), "conditions": conditions,
            "details": str(getattr(res, "details", "") or "")[:1500], "materialized": manifest,
            "analysis_id": bound.get("analysis_id") or getattr(res, "analysis_id", ""),
            "ce_task_id": bound.get("ce_task_id") or getattr(res, "ce_task_id", ""),
            "baseline_analysis": base_rec, "gate_project_key": sonar["project_key"], "started_at": round(started, 3), "finished_at": round(time.time(), 3),
        })
        if bound["status"] == "OK" and not conditions:
            bound["status"] = "INCOMPLETE"
            bound["reason"] = (f"{SONAR_REASON_NONE} (the Quality Gate evaluated no conditions: an OK with nothing "
                               f"checked is not accepted)")
        elif bound["status"] != "OK" and getattr(res, "executed", False) and getattr(res, "analysis_id", "") \
                and getattr(res, "revision", "") == candidate and getattr(res, "status", "") not in ("API_UNAVAILABLE",):
            bound["status"] = "FAILED"     # a real, bound analysis whose gate did not pass
            bound["reason"] = f"Quality Gate did not pass for {candidate} (status {getattr(res, 'status', '?')})"
        return bound
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
