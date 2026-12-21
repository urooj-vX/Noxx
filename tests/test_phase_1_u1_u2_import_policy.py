"""Phase 1 U1-U2: focused regression tests for the path policy, bounded change sets, the transactional
import and the strict ustar reader. Complements the frozen U0 corpus (test_phase_1_u0_security_regressions).

[M] unit tests of pure policy, and [M]/real-git tests of the import transaction on the host temp volume.
These do not prove isolation; the [B] corpus runs and Phase 1 exit acceptance runs remain required.
"""
from __future__ import annotations

import hashlib
import io
import os
import random
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import _u0_support as U  # noqa: E402
import hostile_outputs as HC  # noqa: E402
from _u0_support import G  # noqa: E402

from noxx import cli  # noqa: E402
from noxx.artifact_reader import read_ustar  # noqa: E402
from noxx.config import DEFAULT_PROTECTED_TEST_GLOBS  # noqa: E402
from noxx.path_policy import (  # noqa: E402
    ExecBitApproval,
    ImportRejected,
    MAX_COMPONENT_BYTES,
    MAX_PATH_BYTES,
    check_change_set,
    check_path,
    check_tree,
    git_blob_sha,
)
from noxx.publication_errors import PublicationIntegrityError  # noqa: E402
from noxx.state import CheckpointStore  # noqa: E402

BASE = {"README.md": ("100644", b""), "src/app.py": ("100644", b""), "bin/run.sh": ("100755", b"")}
C40 = "c" * 40


def _tmp(test: unittest.TestCase) -> Path:
    d = tempfile.TemporaryDirectory(prefix="noxx-u12-")
    test.addCleanup(d.cleanup)
    return U.assert_scratch(Path(d.name))


def _rejected(fn, *a, **kw) -> ImportRejected | None:  # noqa: ANN001
    try:
        fn(*a, **kw)
    except ImportRejected as exc:
        return exc
    return None


class PathPolicyTests(unittest.TestCase):
    def test_import_rejected_is_a_terminal_integrity_error(self) -> None:
        self.assertTrue(issubclass(ImportRejected, PublicationIntegrityError))

    def test_length_limits(self) -> None:
        self.assertIsNotNone(_rejected(check_path, "a/" * (MAX_PATH_BYTES // 2) + "x.py"))
        self.assertIsNotNone(_rejected(check_path, "d/" + "a" * (MAX_COMPONENT_BYTES + 1)))
        self.assertIsNone(_rejected(check_path, "d/" + "a" * MAX_COMPONENT_BYTES))

    def test_git_metadata_aliases_and_control_files_need_review(self) -> None:
        for p in (".git/config", "sub/.GIT/hooks/x", "GIT~1/config", ".git~2", ".git./x", ".gitattributes",
                  "deep/er/.GITIGNORE", "a/.gitmodules", ".lfsconfig", ".mailmap", ".git-blame-ignore-revs"):
            exc = _rejected(check_path, p)
            self.assertIsNotNone(exc, p)
            self.assertTrue(exc.manual_review, p)  # type: ignore[union-attr]
        for p in ("src/gitattributes.py", "docs/git.md", "src/.gitkeep", "docs/.github-notes.md"):
            self.assertIsNone(_rejected(check_path, p), p)
        # Phase 1 C10 tightened the policy: anything under .github/ (any case) needs review.
        for p in (".github/workflows/ci.yml", ".GitHub/actions/x/action.yml", ".github/CODEOWNERS"):
            exc = _rejected(check_path, p)
            self.assertTrue(exc is not None and exc.manual_review and exc.kind == "ci_config", p)

    def test_existing_baseline_spelling_is_allowed_but_new_unsafe_names_are_not(self) -> None:
        self.assertIsNone(_rejected(check_path, "docs/caf\u00e9.md", {"docs/caf\u00e9.md": "100644"}))
        self.assertIsNotNone(_rejected(check_path, "docs/caf\u00e9.md"))

    def test_directory_spellings_must_agree(self) -> None:
        self.assertIsNotNone(_rejected(check_tree, {"Src/a.py": "100644", "src/b.py": "100644"}))
        self.assertIsNotNone(_rejected(check_tree, {"src/b.py": "100644"}, {"SRC/a.py": "100644"}))
        self.assertIsNone(_rejected(check_tree, {"src/a.py": "100644", "src/b.py": "100644"}))
        self.assertIsNotNone(_rejected(check_tree, {"vendor/lib": "160000"}))  # gitlinks are refused

    def test_exec_bit_rules(self) -> None:
        data = b"#!/bin/sh\n"
        sha = git_blob_sha(data)
        ch = {"tools/x.sh": ("100755", data)}
        self.assertEqual(_rejected(check_change_set, ch, BASE).kind, "exec_bit_unapproved")  # type: ignore[union-attr]
        ok = ExecBitApproval(7, C40, "tools/x.sh", sha)
        for bad in (ExecBitApproval(8, C40, "tools/x.sh", sha), ExecBitApproval(7, "d" * 40, "tools/x.sh", sha),
                    ExecBitApproval(7, C40, "tools/y.sh", sha), ExecBitApproval(7, C40, "tools/x.sh", "0" * 40)):
            self.assertIsNotNone(_rejected(check_change_set, ch, BASE, approvals=[bad], issue_number=7, baseline_commit=C40))
        self.assertIsNone(_rejected(check_change_set, ch, BASE, approvals=[ok], issue_number=7, baseline_commit=C40))
        # Approvals are never inferred without an issue/baseline binding.
        self.assertIsNotNone(_rejected(check_change_set, ch, BASE, approvals=[ok]))
        # Removing an executable bit and keeping an existing one are allowed.
        self.assertIsNone(_rejected(check_change_set, {"bin/run.sh": ("100644", data)}, BASE))
        self.assertIsNone(_rejected(check_change_set, {"bin/run.sh": ("100755", data)}, BASE))

    def test_symlink_targets_and_unknown_deletions(self) -> None:
        for target in (b"/etc/passwd", b"../../x", b".git/config", b".GIT/hooks", b""):
            self.assertIsNotNone(_rejected(check_change_set, {"link": ("120000", target)}, BASE), target)
        self.assertIsNone(_rejected(check_change_set, {"link": ("120000", b"src/app.py")}, BASE))
        self.assertIsNotNone(_rejected(check_change_set, {"nope.py": ("100644", None)}, BASE))

    def test_protected_globs_include_git_control_files(self) -> None:
        for n in (".gitattributes", ".gitmodules", ".gitignore", ".lfsconfig", ".mailmap", ".git-blame-ignore-revs"):
            self.assertTrue(G.path_matches_any(n, DEFAULT_PROTECTED_TEST_GLOBS), n)
            self.assertTrue(G.path_matches_any(f"sub/{n.upper()}", DEFAULT_PROTECTED_TEST_GLOBS), n)


class ImportTransactionTests(unittest.TestCase):
    def _setup(self) -> tuple[Path, Path, str, Path]:
        root = _tmp(self)
        host, ws, base = U.prepare(root, HC.P0C_BASELINE)
        snap = G.capture_worktree_snapshot(ws, include_artifacts=False)
        export = G.export_snapshot(ws, snap, root / "exports", label="repair")
        self.addCleanup(G.remove_export, export)
        return host, ws, base, export

    def _index_state(self, ws: Path) -> tuple[str, str]:
        staged = G._run_git(["ls-files", "-s", "-z"], cwd=ws).stdout
        git_dir, _ = G._resolve_workspace_git(ws)
        index = (git_dir / "index") if git_dir else (ws / ".git" / "index")
        return hashlib.sha256(staged.encode()).hexdigest(), hashlib.sha256(index.read_bytes()).hexdigest()

    def test_rejection_leaves_worktree_and_index_unchanged(self) -> None:
        _host, ws, base, export = self._setup()
        HC.w(export, "a_ok.py", b"ok\n")
        HC.w(export, ".gitattributes", b"* filter=x\n")
        before, idx = U.authoritative_state(ws), self._index_state(ws)
        with self.assertRaises(ImportRejected) as cm:
            U.production_import(export, ws, expected_head=base)
        self.assertEqual(cm.exception.kind, "git_control")
        self.assertEqual(U.state_diff(before, U.authoritative_state(ws)), [])
        self.assertEqual(self._index_state(ws), idx)

    def test_failed_reproduction_check_is_rolled_back_including_deletions(self) -> None:
        _host, ws, base, export = self._setup()
        HC.w(export, "src/app.py", b"x = 9\n")
        (export / "docs/guide.md").unlink()
        HC.w(export, "newdir/sub/new.py", b"n\n")
        before = U.authoritative_state(ws)
        real = G.describe_snapshot_difference
        calls = {"n": 0}
        real_capture = G.capture_worktree_snapshot

        def capture(path, **kw):  # noqa: ANN001, ANN003 - corrupt only the post-import export view
            snap = real_capture(path, **kw)
            calls["n"] += 1
            if calls["n"] == 3:
                from dataclasses import replace
                return replace(snap, entry_records=snap.entry_records + ("ENTRY:ghost:100644:00\n",))
            return snap

        with patch.object(G, "capture_worktree_snapshot", capture), patch.object(G, "describe_snapshot_difference", real):
            with self.assertRaises(G.SnapshotExportError):
                U.production_import(export, ws, expected_head=base)
        self.assertEqual(U.state_diff(before, U.authoritative_state(ws)), [])

    def test_success_leaves_no_backups_and_reconciles_previous_attempts(self) -> None:
        _host, ws, base, export = self._setup()
        HC.w(export, "src/app.py", b"x = 2\n")
        HC.w(export, "src/extra.py", b"e\n")
        U.production_import(export, ws, expected_head=base)
        self.assertEqual([p for p in ws.rglob(".noxx-import-*")], [])
        # Attempt 2: the agent reverted the edit and dropped the extra file.
        snap = G.capture_worktree_snapshot(ws, include_artifacts=False)
        export2 = G.export_snapshot(ws, snap, ws.parent.parent.parent / "exports2", label="repair")
        self.addCleanup(G.remove_export, export2)
        HC.w(export2, "src/app.py", b"x = 1\n")
        (export2 / "src/extra.py").unlink()
        U.production_import(export2, ws, expected_head=base)
        self.assertEqual(G.list_changed_files(ws), [])
        self.assertEqual((ws / "src/app.py").read_bytes(), b"x = 1\n")

    def test_approved_exec_bit_is_imported_with_its_mode(self) -> None:
        _host, ws, base, export = self._setup()
        data = b"#!/bin/sh\necho ok\n"
        HC.w(export, "tools/run.sh", data, 0o755)
        U.production_import(export, ws, expected_head=base,
                            approvals=[{"issue": 7, "baseline_commit": base, "path": "tools/run.sh", "blob_sha": git_blob_sha(data)}])
        self.assertTrue(os.lstat(ws / "tools/run.sh").st_mode & 0o100)


class ApprovalRecordTests(unittest.TestCase):
    def test_cli_records_an_exact_approval_and_repair_reads_it(self) -> None:
        root = _tmp(self)
        cfg_path = root / "noxx.toml"
        cfg_path.write_text(
            '[github]\nfork_repo = "o/r"\nissue_repo = "o/r"\nbase_branch = "main"\n'
            f'[paths]\ntarget_repo_dir = "{root / "repo"}"\nruntime_dir = "{root / "rt"}"\n',
            encoding="utf-8",
        )
        blob = git_blob_sha(b"x")
        rc = cli.main(["approve-exec", "--config", str(cfg_path), "--issue", "5", "--baseline", C40,
                       "--path", "tools/x.sh", "--blob", blob])
        self.assertEqual(rc, 0)
        from noxx.config import load_config
        from noxx.roles.repair import RepairRole

        cfg = load_config(cfg_path)
        rows = CheckpointStore(cfg.state_db_path).list_exec_bit_approvals(5, C40)
        self.assertEqual([(r["path"], r["blob_sha"]) for r in rows], [("tools/x.sh", blob)])
        role = RepairRole.__new__(RepairRole)
        role.config = cfg
        self.assertEqual(role._exec_bit_approvals(5, C40), (ExecBitApproval(5, C40, "tools/x.sh", blob),))
        self.assertEqual(role._exec_bit_approvals(6, C40), ())
        self.assertEqual(role._exec_bit_approvals(None, C40), ())
        with self.assertRaises(ValueError):
            CheckpointStore(cfg.state_db_path).record_exec_bit_approval(
                issue_number=5, baseline_commit="HEAD", path="x", blob_sha=blob, approved_by="t")


def _tar(members, fmt=tarfile.USTAR_FORMAT) -> bytes:  # noqa: ANN001
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=fmt) as tf:  # writer only
        for name, data, kind in members:
            ti = tarfile.TarInfo(name)
            ti.mtime, ti.mode = 0, 0o644
            if kind == "file":
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            elif kind == "symlink":
                ti.type, ti.linkname = tarfile.SYMTYPE, "src/app.py"
                tf.addfile(ti)
            elif kind == "dir":
                ti.type = tarfile.DIRTYPE
                tf.addfile(ti)
    return buf.getvalue()


class ArchiveReaderTests(unittest.TestCase):
    def test_accepts_a_clean_archive(self) -> None:
        got = read_ustar(io.BytesIO(_tar([("src/app.py", b"x = 2\n", "file")])), BASE)
        self.assertEqual(got, {"src/app.py": ("100644", b"x = 2\n")})

    def test_refuses_structural_tricks(self) -> None:
        good = _tar([("src/app.py", b"x = 2\n", "file")])
        bad_sum = bytearray(good)
        bad_sum[0] ^= 1
        cases = {
            "gnu_longname": _tar([("d/" + "a" * 120, b"x", "file")], fmt=tarfile.GNU_FORMAT),
            "symlink": _tar([("link", b"", "symlink")]),
            "directory": _tar([("newdir", b"", "dir")]),
            "duplicate_case": _tar([("src/new.py", b"a", "file"), ("src/NEW.py", b"b", "file")]),
            "bad_checksum": bytes(bad_sum),
            "trailing_data": good + b"junk" + b"\0" * 508,
            "truncated": good[:700],
            "empty": b"",
        }
        accepted = [n for n, data in cases.items() if _rejected(read_ustar, io.BytesIO(data), BASE) is None]
        self.assertEqual(accepted, [])
        # A pax extended header (type 'x') must be refused:
        pax = io.BytesIO()
        with tarfile.open(fileobj=pax, mode="w", format=tarfile.PAX_FORMAT) as tf:
            ti = tarfile.TarInfo("src/app.py")
            ti.size, ti.pax_headers = 1, {"comment": "x"}
            tf.addfile(ti, io.BytesIO(b"x"))
        self.assertIsNotNone(_rejected(read_ustar, io.BytesIO(pax.getvalue()), BASE))

    def test_in_suite_mutation_fuzz(self) -> None:
        import fuzz_artifact_reader as F

        rng = random.Random(20261221)
        unexpected = []
        for _ in range(5000):
            data = F.mutate(rng, rng.choice(F.SEEDS))
            try:
                changes = read_ustar(io.BytesIO(data), F.BASELINE)
            except ImportRejected:
                continue
            except Exception as exc:  # noqa: BLE001 - the property under test
                unexpected.append(repr(exc)[:200])
                continue
            check_change_set(changes, F.BASELINE)
        self.assertEqual(unexpected, [])


if __name__ == "__main__":
    unittest.main()
