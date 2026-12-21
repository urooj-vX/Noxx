"""Immutable verification manifest and TOCTOU-safe publication validation."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from noxx.git_ops import (
    commit_message_text,
    compute_worktree_diff_fingerprint,
    head_commit,
    list_changed_files,
    verify_local_commit,
)
from noxx.models import utc_now_iso
from noxx.publication_errors import (
    PublicationIntegrityError,
    PublicationLockError,
    PublicationTransientError,
    RemoteStateConflictError,
)
from noxx.reproducer_guard import ReproducerGuard

__all__ = [
    "MANIFEST_SCHEMA_VERSION",
    "PublicationIntegrityError",
    "PublicationLockError",
    "PublicationTransientError",
    "RemoteStateConflictError",
    "VerificationManifest",
    "build_verification_manifest",
    "canonical_sha256",
    "cross_check_verification_against_manifest",
    "expected_commit_message",
    "load_validated_manifest",
    "revalidate_worktree_against_manifest",
    "validate_commit_against_manifest",
    "validate_manifest_integrity",
]

# 1.1: diff fingerprints are mode-aware and never follow symlinks (1.0 manifests fail closed).
MANIFEST_SCHEMA_VERSION = "1.1"
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SONAR_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{1,127}$")


def canonical_sha256(payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 digest over canonical sorted JSON."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class VerificationManifest:
    """Immutable canonical manifest binding verified code state, tests, and Sonar evidence."""

    schema_version: str
    issue_number: int
    repo: str
    baseline_commit: str
    verified_worktree_head: str
    reproducer_sha256: str
    diff_fingerprint: str
    changed_files: tuple[str, ...]
    relevant_test_fingerprint: str
    full_suite_test_fingerprint: str
    sonar_project_key: str
    sonar_server_url: str
    sonar_ce_task_id: str
    sonar_analysis_id: str
    sonar_status: str
    sonar_revision: str
    verified_at: str
    manifest_sha256: str

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        raw["changed_files"] = list(self.changed_files)
        return raw

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VerificationManifest:
        return cls(
            schema_version=str(data.get("schema_version", "")),
            issue_number=int(data.get("issue_number", 0)),
            repo=str(data.get("repo", "")),
            baseline_commit=str(data.get("baseline_commit", "")).strip().lower(),
            verified_worktree_head=str(data.get("verified_worktree_head", "")).strip().lower(),
            reproducer_sha256=str(data.get("reproducer_sha256", "")).strip().lower(),
            diff_fingerprint=str(data.get("diff_fingerprint", "")).strip().lower(),
            changed_files=tuple(sorted(str(p) for p in data.get("changed_files", []))),
            relevant_test_fingerprint=str(data.get("relevant_test_fingerprint", "")).strip().lower(),
            full_suite_test_fingerprint=str(data.get("full_suite_test_fingerprint", "")).strip().lower(),
            sonar_project_key=str(data.get("sonar_project_key", "")).strip(),
            sonar_server_url=str(data.get("sonar_server_url", "")).strip().rstrip("/"),
            sonar_ce_task_id=str(data.get("sonar_ce_task_id", "")).strip(),
            sonar_analysis_id=str(data.get("sonar_analysis_id", "")).strip(),
            sonar_status=str(data.get("sonar_status", "")).strip().upper(),
            sonar_revision=str(data.get("sonar_revision", "")).strip().lower(),
            verified_at=str(data.get("verified_at", "")).strip(),
            manifest_sha256=str(data.get("manifest_sha256", "")).strip().lower(),
        )


def _manifest_body(m: VerificationManifest) -> dict[str, Any]:
    return {
        "schema_version": m.schema_version,
        "issue_number": m.issue_number,
        "repo": m.repo,
        "baseline_commit": m.baseline_commit,
        "verified_worktree_head": m.verified_worktree_head,
        "reproducer_sha256": m.reproducer_sha256,
        "diff_fingerprint": m.diff_fingerprint,
        "changed_files": list(m.changed_files),
        "relevant_test_fingerprint": m.relevant_test_fingerprint,
        "full_suite_test_fingerprint": m.full_suite_test_fingerprint,
        "sonar_project_key": m.sonar_project_key,
        "sonar_server_url": m.sonar_server_url,
        "sonar_ce_task_id": m.sonar_ce_task_id,
        "sonar_analysis_id": m.sonar_analysis_id,
        "sonar_status": m.sonar_status,
        "sonar_revision": m.sonar_revision,
        "verified_at": m.verified_at,
    }


def build_verification_manifest(
    *,
    issue_number: int,
    repo: str,
    baseline_commit: str,
    verified_worktree_head: str,
    reproducer_sha256: str,
    diff_fingerprint: str,
    changed_files: list[str] | tuple[str, ...],
    relevant_test_fingerprint: str,
    full_suite_test_fingerprint: str,
    sonar_project_key: str,
    sonar_server_url: str,
    sonar_ce_task_id: str,
    sonar_analysis_id: str,
    sonar_status: str,
    sonar_revision: str,
    verified_at: str | None = None,
) -> VerificationManifest:
    """Create a deterministically hashed immutable VerificationManifest."""
    normalized_files = tuple(sorted(dict.fromkeys(str(p) for p in changed_files)))
    ts = (verified_at or utc_now_iso()).strip()
    body = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "issue_number": int(issue_number),
        "repo": repo.strip(),
        "baseline_commit": baseline_commit.strip().lower(),
        "verified_worktree_head": verified_worktree_head.strip().lower(),
        "reproducer_sha256": reproducer_sha256.strip().lower(),
        "diff_fingerprint": diff_fingerprint.strip().lower(),
        "changed_files": list(normalized_files),
        "relevant_test_fingerprint": relevant_test_fingerprint.strip().lower(),
        "full_suite_test_fingerprint": full_suite_test_fingerprint.strip().lower(),
        "sonar_project_key": sonar_project_key.strip(),
        "sonar_server_url": sonar_server_url.strip().rstrip("/"),
        "sonar_ce_task_id": sonar_ce_task_id.strip(),
        "sonar_analysis_id": sonar_analysis_id.strip(),
        "sonar_status": sonar_status.strip().upper(),
        "sonar_revision": sonar_revision.strip().lower(),
        "verified_at": ts,
    }
    digest = canonical_sha256(body)
    return VerificationManifest(**{**body, "changed_files": normalized_files, "manifest_sha256": digest})


def validate_manifest_integrity(
    manifest: VerificationManifest,
    *,
    expected_issue_number: int | None = None,
    expected_repo: str = "",
    expected_baseline_commit: str = "",
    expected_sonar_project: str = "",
    expected_sonar_server: str = "",
) -> tuple[bool, str]:
    """Validate schema, hash integrity, required fields, and expected identity bindings."""
    if manifest.schema_version != MANIFEST_SCHEMA_VERSION:
        return False, f"Unsupported verification manifest schema {manifest.schema_version!r}."
    expected_hash = canonical_sha256(_manifest_body(manifest))
    if not _HEX64_RE.match(manifest.manifest_sha256) or manifest.manifest_sha256 != expected_hash:
        return False, "Verification manifest hash mismatch (manifest tampered or corrupted)."
    if manifest.issue_number <= 0:
        return False, "Manifest issue_number must be a positive integer."
    if not _REPO_SLUG_RE.match(manifest.repo):
        return False, f"Manifest repo {manifest.repo!r} is not an owner/name slug."
    if expected_issue_number is not None and manifest.issue_number != expected_issue_number:
        return False, f"Manifest issue_number {manifest.issue_number} != expected {expected_issue_number}."
    if expected_repo and manifest.repo != expected_repo.strip():
        return False, f"Manifest repo {manifest.repo!r} != expected {expected_repo!r}."
    if not _HEX40_RE.match(manifest.baseline_commit):
        return False, "Manifest baseline_commit is missing or not a 40-hex SHA."
    if not _HEX40_RE.match(manifest.verified_worktree_head):
        return False, "Manifest verified_worktree_head is missing or not a 40-hex SHA."
    if manifest.verified_worktree_head != manifest.baseline_commit:
        return False, "Manifest verified_worktree_head does not match baseline_commit."
    if expected_baseline_commit and manifest.baseline_commit != expected_baseline_commit.strip().lower():
        return False, "Manifest baseline_commit does not match expected baseline commit."
    if not _HEX64_RE.match(manifest.reproducer_sha256):
        return False, "Manifest reproducer_sha256 is missing or malformed."
    if not _HEX64_RE.match(manifest.diff_fingerprint):
        return False, "Manifest diff_fingerprint is missing or malformed."
    if not manifest.changed_files:
        return False, "Manifest changed_files is empty."
    for rel in manifest.changed_files:
        pure = PurePosixPath(rel)
        if not rel or "\0" in rel or pure.is_absolute() or ".." in pure.parts or rel.startswith(".git/"):
            return False, f"Manifest changed_files contains unsafe path {rel!r}."
    if len(set(manifest.changed_files)) != len(manifest.changed_files):
        return False, "Manifest changed_files contains duplicates."
    if not _HEX64_RE.match(manifest.relevant_test_fingerprint):
        return False, "Manifest relevant_test_fingerprint is missing or malformed."
    if not _HEX64_RE.match(manifest.full_suite_test_fingerprint):
        return False, "Manifest full_suite_test_fingerprint is missing or malformed."
    if not manifest.sonar_project_key or not manifest.sonar_server_url:
        return False, "Manifest SonarQube project_key/server_url missing."
    if expected_sonar_project and manifest.sonar_project_key != expected_sonar_project.strip():
        return False, "Manifest sonar_project_key does not match configured project."
    if expected_sonar_server and manifest.sonar_server_url != expected_sonar_server.strip().rstrip("/"):
        return False, "Manifest sonar_server_url does not match configured server."
    if not _SONAR_ID_RE.match(manifest.sonar_ce_task_id) or not _SONAR_ID_RE.match(manifest.sonar_analysis_id):
        return False, "Manifest is missing or has malformed mandatory SonarQube ce_task_id / analysis_id."
    if manifest.sonar_status != "OK":
        return False, f"Manifest sonar_status is {manifest.sonar_status!r} (expected 'OK')."
    if not _HEX40_RE.match(manifest.sonar_revision):
        return False, "Manifest sonar_revision is missing, abbreviated, or malformed."
    if manifest.sonar_revision != manifest.baseline_commit:
        return False, "Manifest sonar_revision does not match verified baseline_commit."
    try:
        verified_dt = datetime.fromisoformat(manifest.verified_at.replace("Z", "+00:00"))
    except ValueError:
        return False, f"Manifest verified_at {manifest.verified_at!r} is not an ISO-8601 timestamp."
    if verified_dt.tzinfo is None:
        return False, "Manifest verified_at lacks a timezone."
    return True, ""


def revalidate_worktree_against_manifest(
    manifest: VerificationManifest,
    *,
    worktree_dir: Path,
    guard: ReproducerGuard,
    reproducer_path: Path,
    expected_issue_number: int | None = None,
    expected_repo: str = "",
    expected_baseline_commit: str = "",
    expected_sonar_project: str = "",
    expected_sonar_server: str = "",
) -> tuple[bool, str]:
    """Revalidate dirty worktree, HEAD, reproducer, and exact changed files immediately before commit."""
    ok_m, err_m = validate_manifest_integrity(
        manifest,
        expected_issue_number=expected_issue_number,
        expected_repo=expected_repo,
        expected_baseline_commit=expected_baseline_commit,
        expected_sonar_project=expected_sonar_project,
        expected_sonar_server=expected_sonar_server,
    )
    if not ok_m:
        return False, err_m

    try:
        current_head = head_commit(worktree_dir).strip().lower()
    except Exception as exc:  # noqa: BLE001
        return False, f"Unable to read worktree HEAD before commit: {exc}"
    if current_head != manifest.baseline_commit:
        return False, (
            f"Worktree HEAD changed since verification ({current_head[:12]} != {manifest.baseline_commit[:12]})."
        )

    ok_repro, msg_repro = guard.verify_integrity(
        reproducer_path, manifest.reproducer_sha256, worktree_dir=worktree_dir
    )
    if not ok_repro:
        return False, f"Reproducer integrity failed before commit: {msg_repro}"

    try:
        actual_files = tuple(sorted(list_changed_files(worktree_dir)))
    except Exception as exc:  # noqa: BLE001
        return False, f"Failed to inspect changed files in worktree: {exc}"
    if actual_files != manifest.changed_files:
        return False, (
            f"Changed files mismatch before commit (actual={list(actual_files)} != verified={list(manifest.changed_files)})."
        )

    try:
        actual_diff_fp = compute_worktree_diff_fingerprint(worktree_dir)
    except Exception as exc:  # noqa: BLE001
        return False, f"Failed to recompute worktree diff fingerprint before commit: {exc}"
    if actual_diff_fp != manifest.diff_fingerprint:
        return False, (
            f"Worktree diff fingerprint mismatch before commit ({actual_diff_fp[:12]} != {manifest.diff_fingerprint[:12]})."
        )
    return True, ""


def expected_commit_message(issue_number: int, issue_title: str) -> str:
    """The exact Noxx-authored commit message; recovered commits must carry it verbatim."""
    return f"fix: address issue #{issue_number} ({issue_title[:60]})"


def validate_commit_against_manifest(
    manifest: VerificationManifest,
    *,
    worktree_dir: Path,
    commit_sha: str,
    guard: ReproducerGuard,
    reproducer_path: Path,
    expected_message: str | None = None,
    candidate: bool = False,
) -> tuple[bool, str]:
    """Confirm HEAD == commit, sole parent == baseline, exact diff fingerprint, clean tree, intact reproducer.

    `candidate=True`: the commit is not referenced yet and HEAD must still be the baseline (U5).
    """
    try:
        verify_local_commit(
            worktree_dir,
            commit_sha=commit_sha,
            expected_baseline_commit=manifest.baseline_commit,
            expected_diff_fingerprint=manifest.diff_fingerprint,
            candidate=candidate,
        )
    except PublicationIntegrityError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001
        return False, f"Unable to validate commit {commit_sha[:12]}: {exc}"
    if expected_message is not None:
        try:
            actual_msg = commit_message_text(worktree_dir, commit_sha)
        except Exception as exc:  # noqa: BLE001
            return False, f"Unable to read commit message: {exc}"
        if actual_msg != expected_message.strip():
            return False, f"Commit message {actual_msg[:80]!r} is not the Noxx-authored message."
    ok_repro, msg_repro = guard.verify_integrity(
        reproducer_path, manifest.reproducer_sha256, worktree_dir=worktree_dir
    )
    if not ok_repro:
        return False, f"Reproducer integrity failed after commit: {msg_repro}"
    return True, ""


_CROSS_CHECK_FIELDS = (
    "diff_fingerprint",
    "sonar_analysis_id",
    "sonar_ce_task_id",
    "sonar_revision",
    "relevant_test_fingerprint",
    "full_suite_test_fingerprint",
)


def cross_check_verification_against_manifest(
    manifest: VerificationManifest,
    *,
    verification: dict[str, Any] | None,
    reproducer: dict[str, Any] | None,
    baseline_commit: str,
) -> tuple[bool, str]:
    """Ensure mutable checkpoint verification state still agrees with the immutable manifest."""
    if not verification or not verification.get("verified"):
        return False, "Checkpoint verification is missing or not verified."
    stored_hash = str(verification.get("verification_manifest_hash", "")).strip().lower()
    if not stored_hash or stored_hash != manifest.manifest_sha256:
        return False, "Checkpoint verification_manifest_hash does not match the verification manifest."
    for key in _CROSS_CHECK_FIELDS:
        v_val = str(verification.get(key, "") or "").strip()
        m_val = str(getattr(manifest, key) or "").strip()
        if key in ("diff_fingerprint", "sonar_revision", "relevant_test_fingerprint", "full_suite_test_fingerprint"):
            v_val, m_val = v_val.lower(), m_val.lower()
        if v_val != m_val:
            return False, f"Checkpoint verification {key} contradicts verification manifest."
    if sorted(str(p) for p in verification.get("changed_files", []) or []) != list(manifest.changed_files):
        return False, "Checkpoint verification changed_files contradicts verification manifest."
    repro_sha = str((reproducer or {}).get("sha256", "")).strip().lower()
    if repro_sha != manifest.reproducer_sha256:
        return False, "Checkpoint reproducer sha256 contradicts verification manifest."
    if baseline_commit.strip().lower() != manifest.baseline_commit:
        return False, "Checkpoint baseline_commit contradicts verification manifest."
    return True, ""


def load_validated_manifest(
    raw_manifest: dict[str, Any] | None,
    *,
    verification: dict[str, Any] | None,
    reproducer: dict[str, Any] | None,
    baseline_commit: str,
    expected_issue_number: int,
    expected_repo: str,
    expected_sonar_project: str,
    expected_sonar_server: str,
) -> VerificationManifest:
    """Parse, integrity-check, identity-bind, and cross-check a persisted manifest or raise."""
    if not raw_manifest:
        raise PublicationIntegrityError(
            f"Missing immutable verification manifest for issue #{expected_issue_number}; refusing publication."
        )
    try:
        manifest = VerificationManifest.from_dict(raw_manifest)
    except (TypeError, ValueError) as exc:
        raise PublicationIntegrityError(f"Malformed verification manifest: {exc}") from exc
    ok, err = validate_manifest_integrity(
        manifest,
        expected_issue_number=expected_issue_number,
        expected_repo=expected_repo,
        expected_baseline_commit=baseline_commit,
        expected_sonar_project=expected_sonar_project,
        expected_sonar_server=expected_sonar_server,
    )
    if not ok:
        raise PublicationIntegrityError(f"Verification manifest invalid for issue #{expected_issue_number}: {err}")
    ok_x, err_x = cross_check_verification_against_manifest(
        manifest, verification=verification, reproducer=reproducer, baseline_commit=baseline_commit
    )
    if not ok_x:
        raise PublicationIntegrityError(f"Verification state invalid for issue #{expected_issue_number}: {err_x}")
    return manifest
