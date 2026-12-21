"""Host-only GitHub client via `gh` CLI (never invoked inside target sandbox)."""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import tempfile
import urllib.parse
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from noxx.models import ExistingPullRequest, GitHubIssue, Outcome, Stage
from noxx.publication_errors import GitHubTimeoutError

if TYPE_CHECKING:
    from noxx.config import SonarQubeConfig
    from noxx.state import CheckpointStore

MAX_GH_PAGES = 10
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ANALYSIS_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$")
_CE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{5,127}$")
_PR_URL_NUM_RE = re.compile(r"/pull/(\d+)(?:[/?#]|$)")


def build_draft_pr_journal_payload(
    *,
    issue_number: int,
    repo: str,
    head_branch: str,
    base_branch: str,
    pr_url: str,
    commit_sha: str,
    baseline_commit: str,
    reproducer_sha256: str,
    verify_res: Any,
    project_key: str = "",
    server_url: str = "",
) -> dict[str, Any]:
    """Build a complete, canonical side-effect journal record for draft PR creation."""
    m_num = _PR_URL_NUM_RE.search(pr_url or "")
    pr_num = int(m_num.group(1)) if m_num else 0
    if isinstance(verify_res, dict):
        diff_fp = str(verify_res.get("diff_fingerprint", "")).lower()
        aid = str(verify_res.get("sonar_analysis_id", ""))
        ce_id = str(verify_res.get("sonar_ce_task_id", ""))
        v_proj = str(verify_res.get("sonar_project_key", ""))
        v_srv = str(verify_res.get("sonar_server_url", "")).rstrip("/")
        s_status = str(verify_res.get("sonar_status", "")).upper()
    else:
        diff_fp = str(getattr(verify_res, "diff_fingerprint", "") or "").lower()
        aid = str(getattr(verify_res, "sonar_analysis_id", "") or "")
        ce_id = str(getattr(verify_res, "sonar_ce_task_id", "") or "")
        v_proj = str(getattr(verify_res, "sonar_project_key", "") or "")
        v_srv = str(getattr(verify_res, "sonar_server_url", "") or "").rstrip("/")
        s_status = str(getattr(verify_res, "sonar_status", "") or "").upper()
    return {
        "issue_number": int(issue_number),
        "repo": repo.strip(),
        "head_branch": head_branch,
        "base_branch": base_branch,
        "draft_pr_url": pr_url,
        "pr_number": pr_num,
        "commit_sha": commit_sha.strip().lower(),
        "baseline_commit": baseline_commit.strip().lower(),
        "reproducer_sha256": reproducer_sha256.strip().lower(),
        "diff_fingerprint": diff_fp,
        "sonar_analysis_id": aid,
        "sonar_ce_task_id": ce_id,
        "sonar_project_key": (v_proj or project_key).strip(),
        "sonar_server_url": (v_srv or server_url).rstrip("/"),
        "sonar_status": s_status,
    }


@dataclass(frozen=True)
class ExistingPrDecision:
    """Result of fail-closed preflight PR inspection for a candidate issue."""

    status: str  # "none" | "verified_existing_pr" | "manual_review_required"
    pr: ExistingPullRequest | None = None
    reason: str = ""


@dataclass(frozen=True)
class _ClaimedPrEvidence:
    analysis_id: str
    ce_task_id: str
    commit_sha: str
    baseline_sha: str
    reproducer_sha256: str
    diff_fingerprint: str
    project_key: str
    server_url: str


def _issue_branch_matches(head_branch: str, issue_number: int) -> bool:
    prefix = f"noxx/issue-{issue_number}"
    return head_branch == prefix or head_branch.startswith(f"{prefix}-")


def _pr_references_issue(pr: ExistingPullRequest, issue_number: int) -> bool:
    pattern = re.compile(rf"(?<!\d)#{issue_number}\b")
    return bool(pattern.search(pr.title) or pattern.search(pr.body))


def _extract_claimed_pr_evidence(body: str) -> tuple[_ClaimedPrEvidence | None, str]:
    """Extract strict, full-length provenance tokens from PR body; never infer from short prefixes."""
    if not body:
        return None, "empty PR body"
    low = body.lower()
    if "provenance_mismatch" in low:
        return None, "PR body contains PROVENANCE_MISMATCH"

    for line in body.splitlines():
        l_low = line.lower()
        if any(
            marker in l_low
            for marker in (
                "baseline reproducer failed",
                "reproducer hash",
                "post-patch reproducer",
                "existing tests",
                "relevant",
                "sonarqube quality gate",
            )
        ):
            if re.search(r"\b(false|error|not_configured)\b", l_low):
                return None, f"contradictory or failing gate line: {line.strip()[:80]}"
            if "quality gate" in l_low and re.search(r"\bfailed\b", l_low):
                return None, f"failing quality gate line: {line.strip()[:80]}"

    # Reject duplicate or contradictory occurrences of any provenance field
    field_marker_patterns = (
        ("reproducer hash", r"(?im)reproducer hash"),
        ("commit", r"(?im)\bcommit\s*[:=]"),
        ("baseline", r"(?im)\bbaseline(?:_commit| commit| sha)?\s*[:=]"),
        ("diff_fingerprint", r"(?im)\bdiff[_\s]fingerprint\s*[:=]"),
        ("analysisId", r"(?im)\b(?:analysisid|analysis_id|analysis id)\s*[:=]"),
        ("ceTaskId", r"(?im)\b(?:cetaskid|ce_task_id|ce task id)\s*[:=]"),
        ("projectKey", r"(?im)\b(?:project_key|projectKey|sonar_project_key)\s*[:=]"),
        ("serverUrl", r"(?im)\b(?:server_url|serverUrl|sonar_server_url)\s*[:=]"),
    )
    for fname, fpat in field_marker_patterns:
        if len(re.findall(fpat, body)) > 1:
            return None, f"duplicate or contradictory {fname} provenance field(s) in PR body"

    gate_patterns = (
        ("baseline reproducer failed", r"(?im)baseline reproducer failed[^\n]*\b(true|pass|ok)\b"),
        ("post-patch reproducer passed", r"(?im)post-patch reproducer[^\n]*\b(true|pass|ok|passed)\b"),
        ("existing/relevant tests passed", r"(?im)(?:existing tests|relevant[^\n]*tests)[^\n]*\b(true|pass|ok|passed)\b"),
        ("sonarqube quality gate ok", r"(?im)sonarqube quality gate[^\n]*\b(?:true|ok)\b[^\n]*\bOK\b"),
    )
    missing_gates = [name for name, pat in gate_patterns if not re.search(pat, body)]
    if missing_gates:
        return None, f"missing/incomplete gate lines ({', '.join(missing_gates)})"

    # Full 64-char SHA-256 required for reproducer hash (never infer from a short prefix)
    repro_line = re.search(r"(?im)reproducer hash[^\n]*", body)
    if not repro_line or not re.search(r"\b(true|pass|ok)\b", repro_line.group(0), flags=re.I):
        return None, "missing passing reproducer hash gate line"
    repro_sha_matches = re.findall(r"\b([0-9a-fA-F]{64})\b", repro_line.group(0))
    if len(repro_sha_matches) != 1:
        return None, "missing full 64-hex reproducer SHA-256 (short prefixes or duplicates are not trusted)"
    repro_sha = repro_sha_matches[0].lower()

    commit_m = re.search(r"(?im)\bcommit\s*[:=]\s*`?([0-9a-fA-F]{40})`?", body)
    if not commit_m:
        return None, "missing full 40-hex commit SHA provenance"
    commit_sha = commit_m.group(1).lower()

    base_m = re.search(r"(?im)\bbaseline(?:_commit| commit| sha)?\s*[:=]\s*`?([0-9a-fA-F]{40})`?", body)
    if not base_m:
        return None, "missing full 40-hex baseline commit SHA provenance"
    baseline_sha = base_m.group(1).lower()

    diff_m = re.search(r"(?im)\bdiff[_\s]fingerprint\s*[:=]\s*`?([0-9a-fA-F]{64})`?", body)
    if not diff_m:
        return None, "missing full 64-hex diff fingerprint provenance"
    diff_fp = diff_m.group(1).lower()

    aid_m = re.search(r"(?im)\b(?:analysisid|analysis_id|analysis id)\s*[:=]\s*`?([^\s`,)]+)`?", body)
    if not aid_m or not _ANALYSIS_ID_RE.match(aid_m.group(1)):
        return None, "missing or malformed SonarQube analysisId"
    analysis_id = aid_m.group(1)

    ce_m = re.search(r"(?im)\b(?:cetaskid|ce_task_id|ce task id)\s*[:=]\s*`?([^\s`,)]+)`?", body)
    if not ce_m or not _CE_TASK_ID_RE.match(ce_m.group(1)):
        return None, "missing or malformed SonarQube ceTaskId"
    ce_task_id = ce_m.group(1)

    proj_m = re.search(r"(?im)\b(?:project_key|projectKey|sonar_project_key)\s*[:=]\s*`?([^\s`,)]+)`?", body)
    if not proj_m or not proj_m.group(1).strip():
        return None, "missing SonarQube projectKey provenance"
    project_key = proj_m.group(1).strip()

    srv_m = re.search(r"(?im)\b(?:server_url|serverUrl|sonar_server_url)\s*[:=]\s*`?([^\s`,)]+)`?", body)
    if not srv_m or not srv_m.group(1).strip():
        return None, "missing SonarQube serverUrl provenance"
    server_url = srv_m.group(1).strip().rstrip("/")

    if commit_sha == baseline_sha:
        return None, "contradictory commit SHA equals baseline SHA"
    if repro_sha == diff_fp:
        return None, "contradictory reproducer SHA equals diff fingerprint"

    return (
        _ClaimedPrEvidence(
            analysis_id=analysis_id,
            ce_task_id=ce_task_id,
            commit_sha=commit_sha,
            baseline_sha=baseline_sha,
            reproducer_sha256=repro_sha,
            diff_fingerprint=diff_fp,
            project_key=project_key,
            server_url=server_url,
        ),
        "",
    )


def _validate_persisted_provenance(
    claimed: _ClaimedPrEvidence,
    pr: ExistingPullRequest,
    *,
    issue_number: int,
    base_branch: str,
    expected_fork_repo: str = "",
    expected_proj: str = "",
    expected_host: str = "",
    store: CheckpointStore | None,
) -> tuple[bool, str]:
    """Fail-closed reconciliation against durable CheckpointStore + side_effect_journal state."""
    if store is None:
        return False, "No local CheckpointStore available to establish original verified provenance."

    if hasattr(store, "list_issue_checkpoints"):
        history = store.list_issue_checkpoints(issue_number)
    else:
        one = store.find_latest_checkpoint_for_issue(issue_number)
        history = [one] if one is not None else []
    if not history:
        return False, f"No durable local checkpoint provenance exists for issue #{issue_number}."

    verified_candidates = [
        cp
        for cp in history
        if cp.stage == Stage.DONE
        and cp.outcome == Outcome.REPRODUCED_AND_FIXED
        and cp.draft_pr_url == pr.url
        and cp.verification is not None
    ]
    if not verified_candidates:
        return False, (
            f"No durable local verified-publication checkpoint matches draft PR {pr.url!r}."
        )

    prior = verified_candidates[0]
    prior_idx = history.index(prior)

    # Reject contradictory provenance across historical checkpoints referencing this PR, analysisId,
    # or any newer/unlinked verification checkpoint for this issue.
    for idx, other in enumerate(history):
        if other.draft_pr_url and other.draft_pr_url != pr.url and (
            other.verification and other.verification.get("sonar_analysis_id") == claimed.analysis_id
        ):
            return False, "SonarQube analysisId appears under a conflicting persisted draft_pr_url."
        same_or_unlinked_newer = (
            other.draft_pr_url == pr.url
            or idx < prior_idx
            or (
                not other.draft_pr_url
                and other.verification is not None
                and other.outcome != Outcome.REPRODUCED_ONLY
            )
        )
        if same_or_unlinked_newer and (
            other.baseline_commit or other.reproducer or other.verification
        ):
            if other.baseline_commit and other.baseline_commit.lower() != claimed.baseline_sha:
                return False, "Baseline SHA contradicts persisted checkpoint history for this PR."
            if other.reproducer:
                other_repro = str(other.reproducer.get("sha256", "")).lower()
                if other_repro and other_repro != claimed.reproducer_sha256:
                    return False, "Reproducer SHA-256 contradicts persisted checkpoint history for this PR."
            if other.verification:
                other_aid = str(other.verification.get("sonar_analysis_id", ""))
                if other_aid and other_aid != claimed.analysis_id:
                    return False, "SonarQube analysisId contradicts persisted checkpoint history for this PR."
                other_ce = str(other.verification.get("sonar_ce_task_id", ""))
                if other_ce and other_ce != claimed.ce_task_id:
                    return False, "SonarQube ceTaskId contradicts persisted checkpoint history for this PR."
                other_fp = str(other.verification.get("diff_fingerprint", "")).lower()
                if other_fp and other_fp != claimed.diff_fingerprint:
                    return False, "Diff fingerprint contradicts persisted checkpoint history for this PR."

    if prior.branch_name and prior.branch_name != pr.head_branch:
        return False, f"PR branch {pr.head_branch!r} contradicts persisted branch {prior.branch_name!r}."

    stored_baseline = (prior.baseline_commit or "").strip().lower()
    if not _HEX40_RE.match(stored_baseline) or stored_baseline != claimed.baseline_sha:
        return False, "Missing or mismatched persisted baseline_commit in local checkpoint."

    if not prior.reproducer:
        return False, "Missing persisted reproducer provenance in local checkpoint."
    stored_repro_sha = str(prior.reproducer.get("sha256", "")).strip().lower()
    if not _HEX64_RE.match(stored_repro_sha) or stored_repro_sha != claimed.reproducer_sha256:
        return False, "Missing or mismatched persisted reproducer SHA-256 in local checkpoint."

    ver = prior.verification or {}
    if not ver.get("verified") or not ver.get("sonarqube_gate_passed"):
        return False, "Persisted verification record does not confirm all gates verified."
    if str(ver.get("sonar_status", "")).strip().upper() != "OK":
        return False, "Persisted verification record lacks explicit SonarQube status=OK."
    stored_aid = str(ver.get("sonar_analysis_id", "")).strip()
    if not stored_aid or stored_aid != claimed.analysis_id:
        return False, "Missing or mismatched persisted SonarQube analysisId."
    stored_ce = str(ver.get("sonar_ce_task_id", "")).strip()
    if not stored_ce or stored_ce != claimed.ce_task_id:
        return False, "Missing or mismatched persisted SonarQube ceTaskId."
    stored_fp = str(ver.get("diff_fingerprint", "")).strip().lower()
    if not _HEX64_RE.match(stored_fp) or stored_fp != claimed.diff_fingerprint:
        return False, "Missing or mismatched persisted diff_fingerprint."
    ver_proj = str(ver.get("sonar_project_key", "")).strip()
    if ver_proj and expected_proj and ver_proj != expected_proj:
        return False, "Persisted verification project_key contradicts configured project_key."
    ver_srv = str(ver.get("sonar_server_url", "")).strip().rstrip("/")
    if ver_srv and expected_host and ver_srv != expected_host:
        return False, "Persisted verification server_url contradicts configured host_url."

    if prior.repair_attempts:
        latest = prior.repair_attempts[-1]
        att_aid = str(latest.get("sonar_analysis_id", "")).strip()
        if att_aid and att_aid != claimed.analysis_id:
            return False, "SonarQube analysisId contradicts persisted repair attempt record."
        att_ce = str(latest.get("sonar_ce_task_id", "")).strip()
        if att_ce and att_ce != claimed.ce_task_id:
            return False, "SonarQube ceTaskId contradicts persisted repair attempt record."
        att_fp = str(latest.get("diff_fingerprint", "")).strip().lower()
        if att_fp and att_fp != claimed.diff_fingerprint:
            return False, "Diff fingerprint contradicts persisted repair attempt record."

    # Mandatory durable side-effect journal binding PR head SHA to exact published commit SHA
    journal = store.get_journal(prior.run_id, issue_number, "create_draft_pr")
    if not isinstance(journal, dict):
        return False, "Missing durable create_draft_pr side-effect journal record."
    if journal.get("recovered_existing"):
        return False, "Side-effect journal reflects recovered PR without original publication proof."
    if str(journal.get("draft_pr_url", "")) != pr.url:
        return False, "Side-effect journal draft_pr_url contradicts PR URL."
    j_num = int(journal.get("pr_number") or 0)
    if pr.number > 0 and j_num > 0 and j_num != pr.number:
        return False, f"Side-effect journal pr_number {j_num} != PR #{pr.number}."
    if journal.get("issue_number") is not None and int(journal["issue_number"]) != issue_number:
        return False, "Side-effect journal issue_number contradicts issue."

    journal_commit = str(journal.get("commit_sha", "")).strip().lower()
    if not _HEX40_RE.match(journal_commit):
        return False, "Side-effect journal is missing a valid 40-hex commit_sha."
    if journal_commit != pr.head_sha.lower():
        return False, (
            f"PR head SHA ({pr.head_sha[:12]}) does not match durable journal commit_sha ({journal_commit[:12]})."
        )

    j_repo = str(journal.get("repo", "")).strip()
    if expected_fork_repo and (not j_repo or j_repo != expected_fork_repo):
        return False, f"Side-effect journal repo {j_repo!r} does not match configured {expected_fork_repo!r}."
    j_head_branch = str(journal.get("head_branch", "")).strip()
    if not j_head_branch or j_head_branch != pr.head_branch:
        return False, "Side-effect journal head_branch missing or mismatched."
    j_base_branch = str(journal.get("base_branch", "")).strip()
    if not j_base_branch or j_base_branch != base_branch:
        return False, "Side-effect journal base_branch missing or mismatched."
    if str(journal.get("baseline_commit", "")).strip().lower() != stored_baseline:
        return False, "Side-effect journal baseline_commit missing or contradicts checkpoint."
    if str(journal.get("reproducer_sha256", "")).strip().lower() != stored_repro_sha:
        return False, "Side-effect journal reproducer_sha256 missing or contradicts checkpoint."
    if str(journal.get("diff_fingerprint", "")).strip().lower() != stored_fp:
        return False, "Side-effect journal diff_fingerprint missing or contradicts checkpoint."
    if str(journal.get("sonar_analysis_id", "")).strip() != stored_aid:
        return False, "Side-effect journal sonar_analysis_id missing or contradicts checkpoint."
    if str(journal.get("sonar_ce_task_id", "")).strip() != stored_ce:
        return False, "Side-effect journal sonar_ce_task_id missing or contradicts checkpoint."
    if expected_proj and str(journal.get("sonar_project_key", "")).strip() != expected_proj:
        return False, "Side-effect journal sonar_project_key missing or contradicts config."
    if expected_host and str(journal.get("sonar_server_url", "")).strip().rstrip("/") != expected_host:
        return False, "Side-effect journal sonar_server_url missing or contradicts config."
    if str(journal.get("sonar_status", "")).strip().upper() != "OK":
        return False, "Side-effect journal sonar_status is not OK."

    # Immutable verification manifest binding: the journal, the checkpoint verification record,
    # and the PR body claims must all agree with one integrity-checked manifest.
    from noxx.publication import load_validated_manifest
    from noxx.publication_errors import PublicationIntegrityError

    try:
        manifest = load_validated_manifest(
            prior.verification_manifest,
            verification=prior.verification,
            reproducer=prior.reproducer,
            baseline_commit=stored_baseline,
            expected_issue_number=issue_number,
            expected_repo=expected_fork_repo or str(journal.get("repo", "")).strip(),
            expected_sonar_project=expected_proj,
            expected_sonar_server=expected_host,
        )
    except PublicationIntegrityError as exc:
        return False, f"Verification manifest rejected: {exc}"
    j_manifest = str(journal.get("manifest_sha256", "")).strip().lower()
    if not j_manifest or j_manifest != manifest.manifest_sha256:
        return False, "Side-effect journal manifest_sha256 missing or contradicts verification manifest."
    if (
        manifest.diff_fingerprint != claimed.diff_fingerprint
        or manifest.sonar_analysis_id != claimed.analysis_id
        or manifest.sonar_ce_task_id != claimed.ce_task_id
        or manifest.reproducer_sha256 != claimed.reproducer_sha256
        or manifest.baseline_commit != claimed.baseline_sha
    ):
        return False, "PR body provenance contradicts the verification manifest."

    return True, ""


def _pr_has_verified_provenance(
    pr: ExistingPullRequest,
    *,
    issue_number: int,
    base_branch: str,
    expected_fork_repo: str = "",
    sonar: Any = None,
    sonarqube_config: SonarQubeConfig | None = None,
    store: CheckpointStore | None = None,
) -> tuple[bool, str]:
    """Independently verify existing PR against metadata, durable store/journal, head SHA, and SonarQube API."""
    if pr.state.upper() != "OPEN":
        return False, f"PR #{pr.number} is not open (state={pr.state!r})."
    if not pr.is_draft:
        return False, f"PR #{pr.number} is not a draft PR (is_draft=False); manual review required."
    if pr.base_branch != base_branch:
        return False, (
            f"PR #{pr.number} base branch {pr.base_branch!r} does not match expected {base_branch!r}."
        )
    if not _issue_branch_matches(pr.head_branch, issue_number):
        return False, (
            f"PR #{pr.number} head branch {pr.head_branch!r} does not match expected issue branch "
            f"prefix 'noxx/issue-{issue_number}'."
        )
    if not _pr_references_issue(pr, issue_number):
        return False, f"PR #{pr.number} does not explicitly reference #{issue_number}."
    if not _HEX40_RE.match(pr.head_sha):
        return False, f"PR #{pr.number} is missing a valid 40-hex head commit SHA."
    if expected_fork_repo and pr.url.startswith(("https://github.com/", "http://github.com/")):
        parsed_path = urllib.parse.urlsplit(pr.url).path
        if not parsed_path.startswith(f"/{expected_fork_repo}/pull/"):
            return False, (
                f"PR #{pr.number} URL {pr.url!r} does not belong to configured repository {expected_fork_repo!r}."
            )

    if (
        sonar is None
        or not hasattr(sonar, "fetch_quality_gate_by_analysis_id")
        or sonarqube_config is None
        or not sonarqube_config.enabled
    ):
        return False, (
            f"PR #{pr.number} cannot be independently verified against SonarQube API; manual review required."
        )

    expected_proj = sonarqube_config.project_key.strip()
    expected_host = sonarqube_config.host_url.rstrip("/")
    if not expected_proj or not expected_host:
        return False, "SonarQube project_key/host_url not configured; refusing PR provenance trust."

    claimed, parse_err = _extract_claimed_pr_evidence(pr.body)
    if claimed is None:
        return False, f"PR #{pr.number} verification provenance invalid ({parse_err}); manual review required."

    if claimed.commit_sha != pr.head_sha.lower():
        return False, (
            f"PR #{pr.number} head SHA ({pr.head_sha[:12]}) does not match claimed commit SHA ({claimed.commit_sha[:12]})."
        )
    if claimed.project_key != expected_proj:
        return False, (
            f"PR #{pr.number} claimed Sonar project {claimed.project_key!r} != configured {expected_proj!r}."
        )
    if claimed.server_url != expected_host:
        return False, (
            f"PR #{pr.number} claimed Sonar server {claimed.server_url!r} != configured {expected_host!r}."
        )

    ok_store, store_err = _validate_persisted_provenance(
        claimed,
        pr,
        issue_number=issue_number,
        base_branch=base_branch,
        expected_fork_repo=expected_fork_repo,
        expected_proj=expected_proj,
        expected_host=expected_host,
        store=store,
    )
    if not ok_store:
        return False, f"PR #{pr.number}: {store_err}"

    sonar_res = sonar.fetch_quality_gate_by_analysis_id(
        analysis_id=claimed.analysis_id,
        ce_task_id=claimed.ce_task_id,
        expected_project_key=expected_proj,
        expected_server_url=expected_host,
    )
    if not (
        sonar_res.executed
        and sonar_res.passed
        and sonar_res.status == "OK"
        and (sonar_res.sonar_status or sonar_res.status).upper() == "OK"
    ):
        return False, (
            f"PR #{pr.number} SonarQube analysis {claimed.analysis_id!r} failed independent lookup "
            f"(status={sonar_res.status!r}: {sonar_res.details})."
        )
    if not sonar_res.analysis_id or sonar_res.analysis_id != claimed.analysis_id:
        return False, f"PR #{pr.number} SonarQube returned missing or mismatched analysisId."
    if not sonar_res.ce_task_id or sonar_res.ce_task_id != claimed.ce_task_id:
        return False, f"PR #{pr.number} SonarQube returned missing or mismatched ceTaskId."
    if not sonar_res.project_key or sonar_res.project_key != expected_proj:
        return False, f"PR #{pr.number} SonarQube project {sonar_res.project_key!r} != {expected_proj!r}."
    if not sonar_res.server_url or sonar_res.server_url.rstrip("/") != expected_host:
        return False, f"PR #{pr.number} SonarQube server {sonar_res.server_url!r} != {expected_host!r}."
    res_rev = str(getattr(sonar_res, "revision", "") or "").strip().lower()
    if not _HEX40_RE.match(res_rev):
        return False, (
            f"PR #{pr.number} SonarQube analysis is missing a valid 40-hex commit revision (got {res_rev!r})."
        )
    if res_rev not in {pr.head_sha.lower(), claimed.baseline_sha}:
        return False, (
            f"PR #{pr.number} SonarQube analysis revision ({res_rev[:12]}) does not match PR head or baseline commit."
        )

    return True, (
        f"PR #{pr.number} ({pr.head_branch}) independently verified via durable journal head SHA {pr.head_sha[:12]} "
        f"and SonarQube CE/analysis {claimed.ce_task_id}/{claimed.analysis_id}."
    )


def evaluate_existing_issue_prs(
    github: Any,
    *,
    issue_number: int,
    base_branch: str,
    expected_fork_repo: str = "",
    sonar: Any = None,
    sonarqube_config: SonarQubeConfig | None = None,
    store: CheckpointStore | None = None,
) -> ExistingPrDecision:
    """Fail-closed PR preflight for an issue; requires independent provenance, never markdown alone."""
    if hasattr(github, "find_prs_for_issue"):
        all_prs = list(github.find_prs_for_issue(issue_number=issue_number, base_branch=base_branch))
    else:
        existing_url = github.find_existing_pr(
            head_branch=f"noxx/issue-{issue_number}",
            base_branch=base_branch,
        )
        if not existing_url:
            return ExistingPrDecision(status="none")
        pr_stub = ExistingPullRequest(
            number=0,
            url=existing_url,
            title=f"Existing PR for #{issue_number}",
            state="OPEN",
            head_branch=f"noxx/issue-{issue_number}",
            base_branch=base_branch,
        )
        return ExistingPrDecision(
            status="manual_review_required",
            pr=pr_stub,
            reason=(
                f"Existing open PR {existing_url} found without inspectable verification provenance; "
                "refusing duplicate PR and requiring manual review."
            ),
        )

    associated_open: list[ExistingPullRequest] = []
    for pr in all_prs:
        if pr.state.upper() != "OPEN":
            continue
        if _issue_branch_matches(pr.head_branch, issue_number) or _pr_references_issue(pr, issue_number):
            associated_open.append(pr)

    if not associated_open:
        return ExistingPrDecision(status="none")

    if len(associated_open) > 1:
        urls = ", ".join(p.url or f"#{p.number}" for p in associated_open)
        return ExistingPrDecision(
            status="manual_review_required",
            pr=associated_open[0],
            reason=f"Multiple open PRs reference issue #{issue_number} ({urls}); manual review required.",
        )

    candidate = associated_open[0]
    ok, reason = _pr_has_verified_provenance(
        candidate,
        issue_number=issue_number,
        base_branch=base_branch,
        expected_fork_repo=expected_fork_repo,
        sonar=sonar,
        sonarqube_config=sonarqube_config,
        store=store,
    )
    if ok:
        return ExistingPrDecision(status="verified_existing_pr", pr=candidate, reason=reason)
    return ExistingPrDecision(status="manual_review_required", pr=candidate, reason=reason)


def find_any_open_pr_for_issue(
    github: Any,
    *,
    issue_number: int,
    expected_head_branch: str,
    base_branch: str,
) -> str | None:
    """Return an existing open PR URL matching exact branch or any `noxx/issue-<N>` variant."""
    exact = github.find_existing_pr(head_branch=expected_head_branch, base_branch=base_branch)
    if exact:
        return str(exact)
    if hasattr(github, "find_prs_for_issue"):
        for pr in github.find_prs_for_issue(issue_number=issue_number, base_branch=base_branch):
            if pr.state.upper() != "OPEN":
                continue
            if pr.base_branch == base_branch and _issue_branch_matches(pr.head_branch, issue_number):
                return pr.url
    return None


class IssueSource(Protocol):
    """Protocol for fetching GitHub issues and opening draft PRs."""

    def list_issues(self, *, label: str, limit: int) -> list[GitHubIssue]: ...

    def get_issue(self, issue_number: int) -> GitHubIssue: ...

    def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None: ...

    def create_draft_pr(
        self,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
    ) -> str: ...


class GhCliClient:
    """GitHub client backed by the `gh` CLI on the host."""

    def __init__(self, *, issue_repo: str, fork_repo: str, timeout_seconds: float = 120.0) -> None:
        self.issue_repo = issue_repo
        self.fork_repo = fork_repo
        self.timeout_seconds = float(timeout_seconds)

    def _run_gh(self, args: list[str]) -> str:
        """Run `gh` with a hard timeout; on expiry the whole process group is killed (N4).

        A hung GitHub call therefore cannot block a worker (and keep its publication lease
        heartbeat renewing) indefinitely. The timeout is a `PublicationTransientError`, so a
        publication interrupted by it is journaled and reconciled on the next run.

        12.2.12 (R8): output goes to anonymous files, not pipes, so a descendant that detached
        from gh's process group and kept stdout open can no longer delay Noxx past the timeout.
        `gh` is trusted host software; such a detached helper is not killed (macOS offers no
        reliable descendant tracking outside the sandbox) - see the 12.2.12 report.
        """
        with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
            proc = subprocess.Popen(
                ["gh", *args],
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                start_new_session=True,
            )
            try:
                proc.wait(timeout=self.timeout_seconds)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with contextlib.suppress(Exception):
                    proc.wait(timeout=5)
                raise GitHubTimeoutError(
                    f"gh {args[0] if args else ''} timed out after {self.timeout_seconds:.0f}s; process group killed."
                ) from None
            except BaseException:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise
            out_f.seek(0)
            err_f.seek(0)
            stdout = out_f.read().decode("utf-8", errors="replace")
            stderr = err_f.read().decode("utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError(
                f"gh {' '.join(args)} failed (exit {proc.returncode}): {(stderr or '').strip()}"
            )
        return stdout or ""

    def _paginate_rest_list(self, endpoint_base: str, *, max_pages: int = MAX_GH_PAGES) -> list[dict[str, Any]]:
        """Fetch deterministic bounded pages from GitHub REST API; fail closed on truncated/malformed pages."""
        per_page = 100
        collected: list[dict[str, Any]] = []
        sep = "&" if "?" in endpoint_base else "?"
        for page in range(1, max_pages + 1):
            output = self._run_gh(["api", f"{endpoint_base}{sep}per_page={per_page}&page={page}"])
            page_items = json.loads(output or "[]")
            if not isinstance(page_items, list):
                raise RuntimeError(f"Unexpected JSON payload from `gh api {endpoint_base}` page {page}.")
            for item in page_items:
                if not isinstance(item, dict):
                    raise RuntimeError(f"Non-object entry in `gh api {endpoint_base}` page {page}.")
                collected.append(item)
            if len(page_items) < per_page:
                return collected
        raise RuntimeError(
            f"GitHub pagination exceeded bounded limit ({max_pages * per_page} items) for {endpoint_base}; "
            "refusing silent truncation."
        )

    def list_issues(self, *, label: str, limit: int) -> list[GitHubIssue]:
        """Fetch open GitHub issues deterministically sorted ascending by `issue.number`."""
        if not _REPO_SLUG_RE.match(self.issue_repo):
            raise RuntimeError(f"Invalid GitHub issue_repo format: {self.issue_repo!r}")
        endpoint = f"repos/{self.issue_repo}/issues?state=open&sort=created&direction=asc"
        if label:
            endpoint += f"&labels={urllib.parse.quote(label)}"
        raw = self._paginate_rest_list(endpoint)
        seen_by_number: dict[int, GitHubIssue] = {}
        for item in raw:
            if "pull_request" in item:
                continue
            issue_num = int(item["number"])
            issue_obj = GitHubIssue(
                number=issue_num,
                title=str(item.get("title", "")),
                body=str(item.get("body", "") or ""),
                url=str(item.get("html_url") or item.get("url") or ""),
                labels=tuple(str(lbl.get("name", "")) for lbl in item.get("labels", []) if isinstance(lbl, dict)),
            )
            existing = seen_by_number.get(issue_num)
            if existing is not None:
                if existing != issue_obj:
                    raise RuntimeError(
                        f"Conflicting duplicate GitHub issue representation for #{issue_num} during pagination."
                    )
                continue
            seen_by_number[issue_num] = issue_obj
        issues = sorted(seen_by_number.values(), key=lambda i: i.number)
        if limit > 0:
            return issues[:limit]
        return issues

    def get_issue(self, issue_number: int) -> GitHubIssue:
        """Fetch full details and comments for one GitHub issue."""
        args = [
            "issue",
            "view",
            str(issue_number),
            "--repo",
            self.issue_repo,
            "--json",
            "number,title,body,url,labels,comments",
        ]
        item = json.loads(self._run_gh(args))
        return GitHubIssue(
            number=int(item["number"]),
            title=str(item.get("title", "")),
            body=str(item.get("body", "")),
            url=str(item.get("url", "")),
            labels=tuple(str(lbl.get("name", "")) for lbl in item.get("labels", [])),
            comments=tuple(str(c.get("body", "")) for c in item.get("comments", [])),
        )

    def find_existing_pr(self, *, head_branch: str, base_branch: str) -> str | None:
        """Return URL of an existing open PR for `head_branch` -> `base_branch`, if any."""
        output = self._run_gh(
            [
                "pr",
                "list",
                "--repo",
                self.fork_repo,
                f"--head={head_branch}",
                f"--base={base_branch}",
                "--state",
                "open",
                "--limit",
                "1",
                "--json",
                "url",
            ]
        )
        items = json.loads(output or "[]")
        if isinstance(items, list) and items:
            url = items[0].get("url")
            return str(url) if url else None
        return None

    def find_prs_for_issue(
        self,
        *,
        issue_number: int,
        base_branch: str,  # noqa: ARG002
    ) -> list[ExistingPullRequest]:
        """List all paginated PRs (bounded, deterministic) matching `issue_number` or its branch."""
        if not _REPO_SLUG_RE.match(self.fork_repo):
            raise RuntimeError(f"Invalid GitHub fork_repo format: {self.fork_repo!r}")
        raw = self._paginate_rest_list(
            f"repos/{self.fork_repo}/pulls?state=all&sort=created&direction=asc"
        )
        matches: list[ExistingPullRequest] = []
        seen_numbers: set[int] = set()
        for item in raw:
            pr_num = int(item.get("number", 0))
            if pr_num in seen_numbers:
                continue
            seen_numbers.add(pr_num)
            head_info = item.get("head") if isinstance(item.get("head"), dict) else {}
            base_info = item.get("base") if isinstance(item.get("base"), dict) else {}
            pr = ExistingPullRequest(
                number=pr_num,
                url=str(item.get("html_url") or item.get("url") or ""),
                title=str(item.get("title", "") or ""),
                body=str(item.get("body", "") or ""),
                state=str(item.get("state", "")).upper(),
                is_draft=bool(item.get("draft", item.get("isDraft", False))),
                head_branch=str(head_info.get("ref", item.get("headRefName", ""))),
                base_branch=str(base_info.get("ref", item.get("baseRefName", ""))),
                head_sha=str(head_info.get("sha", item.get("headRefOid", ""))),
                head_repo=_repo_full_name(head_info.get("repo")),
                base_repo=_repo_full_name(base_info.get("repo")),
            )
            if _issue_branch_matches(pr.head_branch, issue_number) or _pr_references_issue(pr, issue_number):
                matches.append(pr)
        matches.sort(key=lambda p: (p.number, p.url))
        return matches

    def create_draft_pr(
        self,
        *,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
    ) -> str:
        """Create a draft PR on `fork_repo`. Never merges automatically."""
        output = self._run_gh(
            [
                "pr",
                "create",
                "--repo",
                self.fork_repo,
                "--draft",
                # `--flag=value`: each value is bound to its flag, so text that came from a model (title, body)
                # can never be read as a separate option, whatever it starts with (SonarQube Cloud S8705).
                f"--base={base_branch}",
                f"--head={head_branch}",
                f"--title={title}",
                f"--body={body}",
            ]
        )
        return output.strip().splitlines()[-1] if output.strip() else ""


def _repo_full_name(repo: object) -> str:
    """`owner/name` of a REST `head.repo`/`base.repo` object ("" when absent, e.g. deleted fork)."""
    if not isinstance(repo, dict):
        return ""
    name = repo.get("full_name")
    return str(name) if isinstance(name, str) and _REPO_SLUG_RE.match(name) else ""
