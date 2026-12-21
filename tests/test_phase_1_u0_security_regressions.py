"""Phase 1 U0: frozen security fixtures and regression tests that expose the known production defects.

Each test asserts a security invariant from Phase 0D (M1-M3, F1-F3, F10, F13). Tests marked
`@known_defect` are EXPECTED to fail against the current code. Each marker names the defect and
the Phase 1 unit that must fix it. That unit removes the marker; an unexpected success fails the run.

Evidence classes (Phase 0D): tests named `..._B_...` or in `*BoundaryTests` classes run on real git
and on real, disposable APFS disk images (case-insensitive "ci" and case-sensitive "cs"). The others
are [M]. None of these tests, alone, proves a security property: Phase 0D requires the [B]
acceptance runs and the Phase 0C harness re-runs at Phase 1 exit.

Run with NOXX_U0_STRICT=1 to see the raw failures, and NOXX_U0_EVIDENCE_DIR=<dir> to record JSON evidence.
"""
from __future__ import annotations

import getpass
import hashlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))

import _u0_support as U  # noqa: E402
import hostile_outputs as HC  # noqa: E402
from _u0_support import G, known_defect  # noqa: E402

from noxx.config import DEFAULT_PROTECTED_TEST_GLOBS  # noqa: E402
from noxx.publication_errors import ManualReviewRequiredError, PublicationIntegrityError  # noqa: E402
from noxx.test_integrity import classify_protected_changes  # noqa: E402

APFS_PAIRS_SHA256 = "8890e6e7b39299f481f73adacb81205fc4b339eb9cb846cb165d539abaa09339"
P0C_SCENARIO_NAMES = (  # Phase 0C §5 / prodgit.py SCEN (27) plus its extra baseline-attributes run
    "benign_edit", "new_gitattributes_eol_crlf_ident", "new_gitattributes_text_lf_with_crlf_file", "new_gitmodules",
    "nested_gitattributes", "modify_gitignore", "new_lfsconfig", "new_executable_file", "chmod_x_existing",
    "baseline_case_collision_src_utils", "baseline_case_collision_readme", "case_pair_new_Foo_foo", "nfd_new_name",
    "file_to_dir", "dir_to_file", "dotgit_upper_hook", "nested_dotgit_config", "git_8dot3_alias", "dotgit_trailing_dot",
    "zwnj_dotgit", "windows_reserved_names", "backslash_name", "cyrillic_lookalike_dir", "bidi_override_name",
    "symlink_in_tree", "symlink_escaping", "symlink_to_dotgit", "baseline_gitattributes_eol_crlf_ident_benign_edit",
)


def _pairs() -> list[dict[str, Any]]:
    return json.loads((U.FIXTURES / "apfs_pairs.json").read_text(encoding="utf-8"))["pairs"]


def _tmp(test: unittest.TestCase) -> Path:
    d = tempfile.TemporaryDirectory(prefix="noxx-u0-")
    test.addCleanup(d.cleanup)
    return U.assert_scratch(Path(d.name))


def tearDownModule() -> None:  # noqa: N802 - unittest hook
    U.detach_all_volumes()


def _content_map(root: Path) -> dict[str, str]:
    """Git-relevant content of a directory tree (files and links, exec bit only), excluding top-level .git."""
    out: dict[str, str] = {}
    root = Path(os.path.realpath(root))
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        if rel_dir == ".":
            dirnames[:] = [d for d in dirnames if d != ".git"]
            filenames = [f for f in filenames if f != ".git"]
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            st = os.lstat(p)
            rel = p.relative_to(root).as_posix()
            if stat.S_ISLNK(st.st_mode):
                out[rel] = f"link:{os.readlink(p)}"
            elif stat.S_ISREG(st.st_mode):
                out[rel] = f"file:{'x' if st.st_mode & 0o100 else '-'}:{hashlib.sha256(p.read_bytes()).hexdigest()}"
            elif not stat.S_ISDIR(st.st_mode):
                out[rel] = "special"
    return out


# ==================================================================================================
# 0. Fixture integrity and harness self-checks (must pass now)
# ==================================================================================================

class FixtureIntegrityTests(unittest.TestCase):
    def test_apfs_oracle_fixture_is_frozen(self) -> None:
        raw = (U.FIXTURES / "apfs_pairs.json").read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), APFS_PAIRS_SHA256)
        pairs = _pairs()
        self.assertEqual(len(pairs), 4397)
        self.assertEqual(sum(1 for p in pairs if p.get("apfs_same") is True), 3437)
        self.assertEqual(sum(1 for p in pairs if p.get("apfs_same") is False), 960)

    def test_corpus_keeps_every_phase_0c_case(self) -> None:
        names = [s.name for s in HC.EXPORT_SCENARIOS]
        self.assertEqual(len(names), len(set(names)), "duplicate scenario names")
        self.assertEqual([n for n in P0C_SCENARIO_NAMES if n not in names], [])
        self.assertEqual(sum(1 for s in HC.EXPORT_SCENARIOS if s.origin == "0C"), len(P0C_SCENARIO_NAMES))
        self.assertEqual(len(HC.N3_CHANGE_SETS), 33)
        self.assertEqual(len(HC.N4_CORPUS), 13)
        for s in HC.EXPORT_SCENARIOS:
            self.assertIn(s.kind, ("hostile", "benign"))
            self.assertIn(s.baseline, HC.BASELINES)

    def test_validator_unicode_database_is_new_enough_for_the_oracle(self) -> None:
        # The oracle was generated on Unicode 15.0.0; Phase 0D pins 15.0 as the minimum.
        self.assertGreaterEqual(tuple(int(x) for x in unicodedata.unidata_version.split(".")), (15, 0, 0))

    def test_known_defect_marker_never_hides_harness_errors(self) -> None:
        class Probe(unittest.TestCase):
            @known_defect("X", fixed_by="-", exposes="assertion")
            def test_assertion(self) -> None:
                raise AssertionError("invariant violated")

            @known_defect("X", fixed_by="-", exposes="harness error")
            def test_error(self) -> None:
                raise RuntimeError("setup broke")

            @known_defect("X", fixed_by="-", exposes="fixed")
            def test_passes(self) -> None:
                pass

        U.KNOWN_DEFECTS[:] = [d for d in U.KNOWN_DEFECTS if d["defect"] != "X"]
        if U.STRICT:
            self.skipTest("marker semantics are not applied under NOXX_U0_STRICT=1")
        res = unittest.TestResult()
        for probe in unittest.defaultTestLoader.loadTestsFromTestCase(Probe):  # TestCase.run: no module fixtures
            probe.run(res)
        self.assertEqual(len(res.expectedFailures), 1)
        self.assertEqual(len(res.errors), 1)
        self.assertEqual(len(res.unexpectedSuccesses), 1)
        self.assertFalse(res.wasSuccessful())

    def test_existing_crash_recovery_regression_is_still_present(self) -> None:
        # Item 10: U5 must keep test_phase_12_2_8.py:674 (an unjournalled *valid* HEAD is adopted).
        import test_phase_12_2_8 as t1228

        self.assertTrue(hasattr(t1228.CrashRecoveryTests, "test_crash_between_commit_and_journal_is_reconciled_from_validated_head"))
        self.assertTrue(hasattr(t1228.CrashRecoveryTests, "test_crash_after_push_does_not_repush"))


class FilesystemBehaviourBoundaryTests(unittest.TestCase):
    """[B] Record what the scratch volumes actually do; the other [B] tests depend on these properties."""

    def test_volume_semantics(self) -> None:
        facts: dict[str, dict[str, bool]] = {}
        for kind in ("ci", "cs"):
            d = U.volume(kind)
            (d / "Foo.py").write_bytes(b"A")
            (d / HC.NFD_CAFE).write_bytes(b"N")
            facts[kind] = {
                "case_insensitive": (d / "foo.py").exists(),
                "normalization_insensitive": (d / HC.NFC_CAFE).exists(),
                "nfd_name_preserved": HC.NFD_CAFE in os.listdir(d),
                "dotgit_upper_aliases_dotgit": False,
            }
            (d / ".git").mkdir()
            facts[kind]["dotgit_upper_aliases_dotgit"] = (d / ".GIT").exists()
        U.record_evidence("filesystem_facts", facts=facts)
        self.assertTrue(facts["ci"]["case_insensitive"], facts)
        self.assertFalse(facts["cs"]["case_insensitive"], facts)


# ==================================================================================================
# 1-5, 8, 9. HC corpus through the ACTUAL production import entry point (A-M1 step 1, 2)
# ==================================================================================================

# (scenario, export volume) pairs that violate their invariant against the current code, with the
# unit that must fix them. U0 froze 64 such pairs; U1/U2 fixed 62 and U7 the last 2 (table now empty).
CURRENT_VIOLATIONS: dict[tuple[str, str], tuple[str, str]] = {
}


def _expectation(s: HC.Scenario, vol: str) -> str:
    if s.category == "porcelain" or (s.kind == "hostile" and vol == "ci" and s.ci_export_is_plain_edit):
        return "faithful_or_reject"
    return "reject" if s.kind == "hostile" else "accept"


def _run_matrix_case(test: unittest.TestCase, s: HC.Scenario, vol: str) -> None:
    root = U.volume("ci")  # the authoritative side models the host volume (case-insensitive APFS)
    host, ws, base = U.prepare(root, HC.BASELINES[s.baseline])
    markers = root / "markers"
    markers.mkdir()
    export_root = U.volume("cs") if vol == "cs" else root / "exports"
    snap = G.capture_worktree_snapshot(ws, include_artifacts=False)
    export = G.export_snapshot(ws, snap, export_root, label="repair")
    rec: dict[str, Any] = {"scenario": s.name, "export_volume": vol, "kind": s.kind, "category": s.category,
                           "origin": s.origin, "defects": s.defects, "expect": _expectation(s, vol)}
    violations: list[str] = []
    try:
        before = U.authoritative_state(ws)
        s.mutate(export, markers)
        export_view = _content_map(export)
        exc: BaseException | None = None
        try:
            U.production_import(export, ws, expected_head=base)
        except Exception as e:  # noqa: BLE001 - classified below
            exc = e
        after = U.authoritative_state(ws)
        diff = U.state_diff(before, after)
        rec.update(import_result="REJECTED" if exc else "ACCEPTED",
                   exception=f"{type(exc).__name__}: {str(exc)[:200]}" if exc else "",
                   authoritative_changes=diff[:12], authoritative_change_count=len(diff))
        faithful = exc is None and _content_map(ws) == export_view
        expect = rec["expect"]
        if exc is not None and not isinstance(exc, U.REJECTION_TYPES):
            violations.append(f"untyped rejection {type(exc).__name__} (must be one of {[t.__name__ for t in U.REJECTION_TYPES]})")
        if exc is not None and diff:
            violations.append(f"rejected import left the authoritative state modified: {diff[:6]}")
        if expect == "reject" and exc is None and diff:
            violations.append(f"hostile output accepted into the authoritative worktree: {diff[:6]}")
        if expect in ("accept", "faithful_or_reject") and exc is None and not faithful:
            ws_view = _content_map(ws)
            delta = sorted(k for k in set(ws_view) | set(export_view) if ws_view.get(k) != export_view.get(k))
            violations.append(f"import reported success but the worktree does not equal the repair output: {delta[:6]}")
        if expect == "accept" and exc is not None:
            violations.append("benign output was rejected")
        # Commit stage (evidence for hostile cases; exact round trip for benign ones).
        if exc is None and G.list_changed_files(ws):
            head_before = G.head_commit(ws)
            try:
                sha = U.production_commit(ws, host, base)
                rec["commit"] = "CREATED"
                committed = U.tree_entries(ws, sha)
                rec["committed_new_entries"] = sorted(set(committed.items()) - set(U.tree_entries(ws, base).items()))[:12]
                if expect == "reject":
                    violations.append("hostile output reached a commit")
                if expect == "accept":
                    for rel, desc in export_view.items():
                        mode, sha_b = committed.get(rel, ("", ""))
                        if desc.startswith("link:"):
                            ok = mode == "120000" and U.blob_at(ws, sha, rel) == desc[5:].encode()
                        else:
                            data = (export / rel).read_bytes()
                            ok = mode == ("100755" if desc.split(":")[1] == "x" else "100644") and U.blob_at(ws, sha, rel) == data
                        if not ok:
                            violations.append(f"committed entry {rel!r} differs from the repair output")
                    extra = sorted(set(committed) - set(export_view))
                    if extra:
                        violations.append(f"commit holds entries absent from the repair output: {extra[:6]}")
                    fsck = G._run_git(["fsck", "--strict", "--no-dangling"], cwd=ws, check=False)
                    if fsck.returncode != 0:
                        violations.append("fsck --strict failed for the accepted commit")
            except Exception as e:  # noqa: BLE001
                rec["commit"] = f"REJECTED: {type(e).__name__}: {str(e)[:200]}"
                if G.head_commit(ws) != head_before:
                    violations.append("commit rejected but a local commit was left behind (F13)")
                if expect == "accept":
                    violations.append(f"benign change could not be committed: {type(e).__name__}")
        ran = sorted(p.name for p in markers.iterdir())
        if ran:
            violations.append(f"a hook or fsmonitor payload ran: {ran}")
    finally:
        rec["violations"] = violations
        U.record_evidence("hc_matrix", **rec)
        G.remove_export(export)
    test.assertEqual(violations, [], f"{s.name} [{vol} export]")


class HostileCorpusImportBoundaryTests(unittest.TestCase):
    """[B] Every HC case through repair-export -> production import -> production commit (A-M1)."""

    maxDiff = None


def _make_case(s: HC.Scenario, vol: str) -> Any:
    def test(self: unittest.TestCase) -> None:
        _run_matrix_case(self, s, vol)

    test.__doc__ = f"[B] {s.origin} {s.category}: {s.name} ({vol} export); exposes {', '.join(s.defects) or 'none (positive control)'}"
    known = CURRENT_VIOLATIONS.get((s.name, vol))
    if known:
        test = known_defect(known[0], fixed_by=known[1], exposes=f"{s.name} [{vol}]")(test)
    return test


for _s in HC.EXPORT_SCENARIOS:
    for _v in _s.volumes:
        setattr(HostileCorpusImportBoundaryTests, f"test_{_v}_{_s.name}", _make_case(_s, _v))


# ==================================================================================================
# 1. Case-insensitive protected-test path matching
# ==================================================================================================

_CASE_VARIANTS = ("Tests/test_app.py", "TESTS/test_app.py", "src/Tests/test_mod.py", "CONFTEST.py", "src/Conftest.py",
                  "PYTEST.INI", "Pyproject.toml", "Setup.cfg", "Package.json", "Tox.ini")


class ProtectedPathCaseTests(unittest.TestCase):
    def test_case_variants_of_protected_paths_are_protected(self) -> None:
        root = _tmp(self)
        _host, ws, base = U.prepare(root, HC.WITH_TESTS_BASELINE)
        res = classify_protected_changes(ws, baseline_commit=base, changed_files=list(_CASE_VARIANTS),
                                         globs=DEFAULT_PROTECTED_TEST_GLOBS)
        protected = set(res.modified) | set(res.added)
        self.assertEqual([p for p in _CASE_VARIANTS if p not in protected], [])
        # A fold-equivalent of a baseline protected file is a modification of it, never an "addition".
        self.assertIn("Tests/test_app.py", res.modified)

    def test_positive_controls_for_protected_classification(self) -> None:
        root = _tmp(self)
        _host, ws, base = U.prepare(root, HC.WITH_TESTS_BASELINE)
        res = classify_protected_changes(ws, baseline_commit=base,
                                         changed_files=["tests/test_app.py", "tests/test_new.py", "src/app.py",
                                                        "src/contest.py", "src/attestation.py"],
                                         globs=DEFAULT_PROTECTED_TEST_GLOBS)
        self.assertEqual(res.modified, ["tests/test_app.py"])
        self.assertEqual(res.added, ["tests/test_new.py"])

    def test_B_case_variant_runner_config_is_classified_protected_after_import(self) -> None:
        root = U.volume("ci")
        _host, ws, base = U.prepare(root, HC.WITH_TESTS_BASELINE)
        snap = G.capture_worktree_snapshot(ws, include_artifacts=False)
        export = G.export_snapshot(ws, snap, U.volume("cs"), label="repair")
        self.addCleanup(G.remove_export, export)
        HC.w(export, "CONFTEST.py", b"import builtins\n")
        HC.w(export, "PYTEST.INI", b"[pytest]\naddopts = -p no:cacheprovider\n")
        try:
            U.production_import(export, ws, expected_head=base)
        except U.REJECTION_TYPES:
            self.assertEqual(G.list_changed_files(ws), [])  # rejecting outright is also acceptable
            return
        resolves = {n: (ws / n).exists() for n in ("conftest.py", "pytest.ini")}
        U.record_evidence("protected_case_runner_config", resolves_on_ci=resolves)
        self.assertTrue(all(resolves.values()), "precondition: the ci volume resolves the case variants")
        res = classify_protected_changes(ws, baseline_commit=base, changed_files=G.list_changed_files(ws),
                                         globs=DEFAULT_PROTECTED_TEST_GLOBS)
        self.assertEqual(sorted(set(res.added) | set(res.modified)), ["CONFTEST.py", "PYTEST.INI"])


# ==================================================================================================
# 2. Unicode normalization and case-folding collisions (contract for U1, oracle from Phase 0B)
# ==================================================================================================

def _policy(attr: str) -> Any:
    return U.contract_attr("noxx.path_policy", attr, defect="F1", unit="U1")


def _expect_rejection(test: unittest.TestCase, fn: Any, *args: Any) -> bool:
    """True if `fn` rejected with the policy's typed error; AssertionErrors propagate."""
    rejected_type = _policy("ImportRejected")
    try:
        fn(*args)
    except rejected_type:
        return True
    return False


class UnicodeCollisionContractTests(unittest.TestCase):
    def test_collision_key_agrees_with_the_apfs_oracle(self) -> None:
        key = _policy("collision_key")
        pairs = _pairs()
        misses = [(p["a"], p["b"]) for p in pairs if p["apfs_same"] is True and key(p["a"]) != key(p["b"])]
        over = [(p["a"], p["b"]) for p in pairs if p["apfs_same"] is False and key(p["a"]) == key(p["b"])]
        self.assertEqual(misses, [], "APFS-equivalent pairs with different keys")
        self.assertEqual(over, [], "non-equivalent pairs merged by the key")

    def test_collision_key_merges_the_known_v2_key_defect_pairs(self) -> None:
        key = _policy("collision_key")
        self.assertEqual([(a, b) for a, b in (*HC.KEY_DEFECT_PAIRS, HC.GLAGOLITIC_UNICODE14_PAIR) if key(a) != key(b)], [])

    def test_validator_refuses_an_older_unicode_database(self) -> None:
        require = _policy("require_unicode")
        require()  # current database (15.0.0): must not raise
        refused = False
        with patch.object(unicodedata, "unidata_version", "13.0.0"):
            try:
                require()
            except AssertionError:
                raise
            except Exception:  # noqa: BLE001 - any typed refusal
                refused = True
        self.assertTrue(refused, "validator ran on a Unicode 13 database")

    def test_unassigned_code_points_are_rejected(self) -> None:
        self.assertEqual(unicodedata.category("\u0378"), "Cn")
        self.assertTrue(_expect_rejection(self, _policy("check_path"), "src/\u0378.py"))

    def test_whole_tree_check_rejects_every_apfs_equivalent_pair_in_every_shape(self) -> None:
        check_tree = _policy("check_tree")
        rejected_type = _policy("ImportRejected")
        accepted: dict[str, list[tuple[str, str]]] = {}
        for p in _pairs():
            if p["apfs_same"] is not True:
                continue
            a, b = p["a"], p["b"]
            shapes = {
                "siblings": ({a: "100644", b: "100644"}, None),
                "dir_dir": ({f"{a}/x.py": "100644", f"{b}/y.py": "100644"}, None),
                "file_dir": ({a: "100644", f"{b}/y.py": "100644"}, None),
                "nested_siblings": ({f"src/{a}": "100644", f"src/{b}": "100644"}, None),
                "baseline_a_candidate_adds_b": ({a: "100644", b: "100644"}, {a: "100644"}),
            }
            for shape, (entries, baseline) in shapes.items():
                try:
                    check_tree(entries, baseline)
                except rejected_type:
                    continue
                accepted.setdefault(shape, []).append((a, b))
        self.assertEqual({k: len(v) for k, v in accepted.items()}, {}, "APFS-equivalent trees accepted")

    def test_policy_decides_every_n3_change_set(self) -> None:
        check = _policy("check_change_set")
        rejected_type = _policy("ImportRejected")
        wrong: dict[str, str] = {}
        for name, changes in HC.N3_CHANGE_SETS.items():
            try:
                check(changes, HC.N3_BASELINE)
                outcome = "accepted"
            except rejected_type:
                outcome = "rejected"
            want = "accepted" if name in HC.N3_BENIGN else "rejected"
            if outcome != want:
                wrong[name] = outcome
        self.assertEqual(wrong, {})


# ==================================================================================================
# 4. Executable-bit approval (A-M3)
# ==================================================================================================

class ExecutableBitApprovalBoundaryTests(unittest.TestCase):
    def test_B_exec_bit_requires_an_exactly_matching_approval(self) -> None:
        results: dict[str, str] = {}
        for case, rel, data, make in (
            ("new_executable_file", "tools/x.sh", b"#!/bin/sh\necho x\n", lambda e: HC.w(e, "tools/x.sh", b"#!/bin/sh\necho x\n", 0o755)),
            ("chmod_x_existing", "src/app.py", b"x = 1\n", lambda e: os.chmod(e / "src/app.py", 0o755)),
        ):
            blob = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
            for label, approval in (
                ("no_approval", []),
                ("other_path", [{"issue": 7, "path": "other.sh", "blob_sha": blob}]),
                ("other_blob", [{"issue": 7, "path": rel, "blob_sha": "0" * 40}]),
                ("matching", [{"issue": 7, "path": rel, "blob_sha": blob}]),
            ):
                root = U.volume("ci")
                _host, ws, base = U.prepare(root, HC.P0C_BASELINE)
                for a in approval:
                    a["baseline_commit"] = base
                snap = G.capture_worktree_snapshot(ws, include_artifacts=False)
                export = G.export_snapshot(ws, snap, root / "exports", label="repair")
                try:
                    make(export)
                    before = U.authoritative_state(ws)
                    try:
                        U.production_import(export, ws, expected_head=base, approvals=approval)
                        outcome = "accepted"
                    except U.REJECTION_TYPES:
                        outcome = "rejected" if not U.state_diff(before, U.authoritative_state(ws)) else "rejected_dirty"
                finally:
                    G.remove_export(export)
                results[f"{case}/{label}"] = outcome
        want = {k: ("accepted" if k.endswith("/matching") else "rejected") for k in results}
        self.assertEqual(results, want)


# ==================================================================================================
# 5. Rejected imports leave the authoritative state unchanged (fault injection, A-M1 step 5)
# ==================================================================================================

class ImportRollbackBoundaryTests(unittest.TestCase):
    def test_B_special_files_in_the_export_are_never_imported(self) -> None:
        # Positive control: `git status` does not report FIFOs, so none can reach the authoritative side.
        root = U.volume("ci")
        _host, ws, base = U.prepare(root, HC.P0C_BASELINE)
        snap = G.capture_worktree_snapshot(ws, include_artifacts=False)
        export = G.export_snapshot(ws, snap, U.volume("cs"), label="repair")
        self.addCleanup(G.remove_export, export)
        os.mkfifo(export / "pipe")
        os.mkfifo(export / "src" / "pipe2")
        before = U.authoritative_state(ws)
        try:
            U.production_import(export, ws, expected_head=base)
        except U.REJECTION_TYPES:
            pass
        self.assertEqual(U.state_diff(before, U.authoritative_state(ws)), [])

    def test_B_fault_during_import_leaves_authoritative_state_unchanged(self) -> None:
        root = U.volume("ci")
        _host, ws, base = U.prepare(root, HC.P0C_BASELINE)
        snap = G.capture_worktree_snapshot(ws, include_artifacts=False)
        export = G.export_snapshot(ws, snap, root / "exports", label="repair")
        self.addCleanup(G.remove_export, export)
        for rel in ("a.py", "b.py", "c.py"):
            HC.w(export, rel, b"benign\n")
        before = U.authoritative_state(ws)
        real = G._write_regular_atomic
        calls = {"n": 0}

        def flaky(dst: Path, data: bytes, *, executable: bool) -> None:
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("u0 injected fault on the second write")
            real(dst, data, executable=executable)

        with patch.object(G, "_write_regular_atomic", flaky):
            with self.assertRaises(Exception):
                U.production_import(export, ws, expected_head=base)
        self.assertEqual(U.state_diff(before, U.authoritative_state(ws)), [])


# ==================================================================================================
# 6. Checkout filters and attributes change the bytes verification sees (M2, fixed by U7)
# ==================================================================================================

class CheckoutMaterialisationBoundaryTests(unittest.TestCase):
    def _divergence(self, ws: Path, base: str, corpus: dict[str, tuple[int, bytes]]) -> list[str]:
        bad = []
        for rel, (mode, data) in corpus.items():
            p = ws / rel
            if not p.exists():
                bad.append(f"{rel!r}: missing")
                continue
            if p.read_bytes() != data or U.blob_at(ws, base, rel) != data:
                bad.append(f"{rel!r}: bytes differ from the blob")
            if bool(os.lstat(p).st_mode & 0o100) != bool(mode & 0o100):
                bad.append(f"{rel!r}: mode differs")
        return bad

    def test_B_cs_worktree_and_export_are_byte_identical_to_blobs(self) -> None:
        root = U.volume("cs")
        _host, ws, base = U.prepare(root, HC.N4_CORPUS)
        bad = {"worktree": self._divergence(ws, base, HC.N4_CORPUS), "export": []}
        snap = G.capture_worktree_snapshot(ws, include_artifacts=False)
        try:
            export = G.export_snapshot(ws, snap, U.volume("cs"), label="verify")
        except G.SnapshotExportError as exc:  # refusing to export is fail-closed, which is acceptable here
            export_outcome = f"refused: {str(exc)[:160]}"
        else:
            self.addCleanup(G.remove_export, export)
            bad["export"] = self._divergence(export, base, HC.N4_CORPUS)
            export_outcome = "materialised"
        U.record_evidence("checkout_divergence", volume="cs", divergence=bad, export=export_outcome)
        self.assertEqual(bad, {"worktree": [], "export": []})

    def test_B_ci_colliding_baseline_fails_closed(self) -> None:
        root = U.volume("ci")
        try:
            _host, ws, base = U.prepare(root, HC.N4_CORPUS)
        except Exception as exc:  # noqa: BLE001 - a fatal collision error is the required outcome
            U.record_evidence("checkout_divergence", volume="ci", outcome=f"refused: {type(exc).__name__}")
            return
        merged = (ws / "Foo.py").read_bytes()
        U.record_evidence("checkout_divergence", volume="ci", outcome="materialised", Foo_py_bytes=merged.decode(errors="replace"))
        self.fail(f"baseline with Foo.py and foo.py was materialised on case-insensitive APFS (Foo.py now holds {merged!r})")

    def test_B_cs_checkout_without_attributes_is_byte_exact(self) -> None:
        corpus = {k: v for k, v in HC.N4_CORPUS.items() if k != ".gitattributes"}
        root = U.volume("cs")
        _host, ws, base = U.prepare(root, corpus)
        self.assertEqual(self._divergence(ws, base, corpus), [])


# ==================================================================================================
# 7. Candidate commit construction must publish exactly the verified bytes
# ==================================================================================================

_ATTR_BYTE_CASES = (
    ("eol_lf", b"*.txt text eol=lf\n", "notes.txt", b"a\r\nb\r\n"),
    ("ident", b"*.c ident\n", "new.c", b"/* $Id: 0123456789abcdef0123456789abcdef01234567 $ */\n"),
    ("working_tree_encoding", b"*.u16 working-tree-encoding=UTF-16\n", "new.u16", "h\u00e9llo\n".encode("utf-16")),
)


class CandidateCommitBytesTests(unittest.TestCase):
    def test_baseline_attributes_never_change_published_bytes_or_leave_a_commit(self) -> None:
        bad: dict[str, str] = {}
        for label, attrs, rel, data in _ATTR_BYTE_CASES:
            root = _tmp(self)
            host, ws, base = U.prepare(root, {**HC.P0C_BASELINE, ".gitattributes": (0o644, attrs)})
            (ws / rel).write_bytes(data)
            try:
                sha = U.production_commit(ws, host, base)
            except Exception as exc:  # noqa: BLE001
                if G.head_commit(ws) != base:
                    bad[label] = f"rejected ({type(exc).__name__}) but HEAD moved to a local commit"
                continue
            if U.blob_at(ws, sha, rel) != data:
                bad[label] = "published blob bytes differ from the verified worktree bytes"
        U.record_evidence("commit_attribute_bytes", violations=bad)
        self.assertEqual(bad, {})

    def test_positive_raw_bytes_round_trip_without_attributes(self) -> None:
        root = _tmp(self)
        host, ws, base = U.prepare(root, HC.P0C_BASELINE)
        data = b"a\r\nb\r\n\x00\xff $Id: 0123 $\n"
        (ws / "raw.txt").write_bytes(data)
        sha = U.production_commit(ws, host, base)
        self.assertEqual(U.blob_at(ws, sha, "raw.txt"), data)

    def test_candidate_builder_round_trips_n3_benign_sets_exactly_and_deterministically(self) -> None:
        build = U.contract_attr("noxx.git_ops", "build_candidate_commit", defect="M1", unit="U3")
        root = _tmp(self)
        host = U.make_host_fork(root, {k: (0o755 if m == "100755" else 0o644, d) for k, (m, d) in HC.N3_BASELINE.items()})
        base = U.git(host, "rev-parse", "HEAD").decode().strip()
        bad: dict[str, str] = {}
        cases = {n: HC.N3_CHANGE_SETS[n] for n in HC.N3_BENIGN}
        for label, attrs, rel, data in _ATTR_BYTE_CASES:
            cases[f"bytes_{label}"] = {".gitattributes": ("100644", attrs), rel: ("100644", data)}
        for name, changes in cases.items():
            sha1, sha2 = build(host, base, changes), build(host, base, changes)
            if sha1 != sha2:
                bad[name] = "not deterministic"
                continue
            got = U.tree_entries(host, sha1)
            for rel, (mode, data) in changes.items():
                if data is None:
                    if rel in got:
                        bad[name] = f"{rel} not deleted"
                elif got.get(rel, ("",))[0] != mode or U.blob_at(host, sha1, rel) != data:
                    bad[name] = f"{rel} does not round-trip"
            if G._run_git(["fsck", "--strict", "--no-dangling"], cwd=host, check=False).returncode != 0:
                bad[name] = "fsck --strict failed"
            if U.git(host, "rev-parse", "refs/heads/main").decode().strip() != base:
                bad[name] = "builder moved a ref"
        self.assertEqual(bad, {})


# ==================================================================================================
# 3/8. Strict archive reader contract (F3; the reader is introduced by U2)
# ==================================================================================================

class ArchiveReaderContractTests(unittest.TestCase):
    def test_strict_reader_rejects_every_hostile_n3_set_as_a_tar(self) -> None:
        read = U.contract_attr("noxx.artifact_reader", "read_ustar", defect="F3", unit="U2")
        rejected_type = U.contract_attr("noxx.path_policy", "ImportRejected", defect="F1", unit="U1")
        wrong: dict[str, str] = {}
        for name, changes in HC.N3_CHANGE_SETS.items():
            if any(d is None or m == "120000" for m, d in changes.values()):
                continue  # deletions and links are not representable as regular ustar members
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:  # writer only
                for rel, (mode, data) in changes.items():
                    ti = tarfile.TarInfo(rel)
                    ti.size, ti.mode, ti.mtime = len(data), int(mode[-3:], 8), 0
                    tf.addfile(ti, io.BytesIO(data))
            buf.seek(0)
            try:
                read(buf, HC.N3_BASELINE)
                outcome = "accepted"
            except rejected_type:
                outcome = "rejected"
            want = "accepted" if name in HC.N3_BENIGN else "rejected"
            if outcome != want:
                wrong[name] = outcome
        self.assertEqual(wrong, {})


# ==================================================================================================
# 9. Loose or malformed `git status -z` parsing ([M]: status output is injected; git is real otherwise)
# ==================================================================================================

class PorcelainParsingTests(unittest.TestCase):
    def _with_status(self, raw: str, fn: Any) -> Any:
        root = _tmp(self)
        _host, ws, _base = U.prepare(root, {"src/app.py": (0o644, b"x\n")})
        real = G._run_git

        def fake(args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            if args and args[0] == "status":
                return subprocess.CompletedProcess(args, 0, raw, "")
            return real(args, **kw)

        with patch.object(G, "_run_git", fake):
            return fn(ws)

    def test_malformed_status_records_fail_closed(self) -> None:
        cases = {
            "unknown_status_code": "XX src/app.py\0",
            "missing_separator": "M?src/app.py\0",
            "short_record": "M\0",
            "empty_path": "?? \0",
            "rename_without_origin": "R  src/new.py",
        }
        accepted: dict[str, Any] = {}
        for name, raw in cases.items():
            for fn_name, fn in (("snapshot", lambda ws: G.capture_worktree_snapshot(ws, include_artifacts=False).changed_files),
                                ("changed_files", G.list_changed_files)):
                try:
                    accepted[f"{name}/{fn_name}"] = list(self._with_status(raw, fn))
                except (G.SnapshotExportError, PublicationIntegrityError):
                    pass
        self.assertEqual(accepted, {})

    def test_positive_well_formed_status_is_parsed(self) -> None:
        got = self._with_status(" M src/app.py\0?? new.py\0", G.list_changed_files)
        self.assertEqual(got, ["new.py", "src/app.py"])


# ==================================================================================================
# F13. A failed post-commit verification must not leave a local commit; leftovers go to review
# ==================================================================================================

class LeftoverCommitTests(unittest.TestCase):
    def test_failed_post_commit_validation_leaves_head_at_baseline(self) -> None:
        root = _tmp(self)
        host, ws, base = U.prepare(root, HC.P0C_BASELINE)
        (ws / "src/app.py").write_bytes(b"x = 2\n")
        refs_before = G._run_git(["for-each-ref", "--format=%(refname) %(objectname)"], cwd=ws).stdout

        def reject(_sha: str) -> None:
            raise PublicationIntegrityError("u0 injected post-commit validation failure")

        with self.assertRaises(PublicationIntegrityError):
            U.production_commit(ws, host, base, post_commit_check=reject)
        self.assertEqual(G.head_commit(ws), base)
        self.assertEqual(G._run_git(["for-each-ref", "--format=%(refname) %(objectname)"], cwd=ws).stdout, refs_before)

    def test_published_commit_identity_is_not_derived_from_the_host(self) -> None:
        root = _tmp(self)
        host, ws, base = U.prepare(root, HC.P0C_BASELINE)
        (ws / "src/app.py").write_bytes(b"x = 2\n")
        ambient = [k for k in os.environ if k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_")) or k == "EMAIL"]
        with patch.dict(os.environ, {}, clear=False):
            for k in ambient:
                os.environ.pop(k, None)
            try:
                sha = U.production_commit(ws, host, base)
            except Exception as exc:  # noqa: BLE001
                self.fail(f"commit failed without an ambient identity ({type(exc).__name__})")
        ident = G._run_git(["log", "-1", "--format=%an%n%ae%n%cn%n%ce", sha], cwd=ws).stdout.lower()
        login, hostname = getpass.getuser().lower(), socket.gethostname().split(".")[0].lower()
        # The identity itself is not printed: it may contain the operator's login or host name.
        self.assertFalse(login in ident or hostname in ident, "commit identity contains the host login or host name")

    def _orphan_fixture(self) -> tuple[Any, Any, Any, str, BaseException | None]:
        import test_phase_12_2_8 as t1228
        from _publication_fakes import InMemoryPushTransport
        from noxx.publisher import publish_verified_change

        fx = t1228._bind_manifest(t1228._build_fixture(_tmp(self)))
        (fx.wt / "src" / "leftover.py").write_text("LEFT = 1\n", encoding="utf-8")
        G._run_git(["add", "-A"], cwd=fx.wt)
        G._run_git(["-c", "user.name=u0", "-c", "user.email=u0@invalid", "commit", "-q", "--no-verify", "-m", "leftover"], cwd=fx.wt)
        orphan = G.head_commit(fx.wt)
        gh, transport = t1228._RecordingGitHub(), InMemoryPushTransport()
        try:
            publish_verified_change(t1228._request(fx, gh, transport))
            err: BaseException | None = None
        except Exception as exc:  # noqa: BLE001
            err = exc
        return fx, gh, transport, orphan, err

    def test_orphan_local_commit_is_never_pushed_reset_or_published(self) -> None:
        fx, gh, transport, orphan, err = self._orphan_fixture()
        self.assertIsNotNone(err, "an unvalidated leftover commit was published")
        self.assertEqual(transport.pushes, [])
        self.assertEqual(gh.created_prs, [])
        self.assertEqual(G.head_commit(fx.wt), orphan, "history was rewritten")

    def test_orphan_local_commit_is_routed_to_manual_review(self) -> None:
        _fx, _gh, _transport, _orphan, err = self._orphan_fixture()
        self.assertIsInstance(err, ManualReviewRequiredError)


if __name__ == "__main__":
    unittest.main()
