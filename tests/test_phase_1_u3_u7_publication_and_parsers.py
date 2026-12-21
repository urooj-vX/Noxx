"""Phase 1 U3-U7: candidate builder, candidate refs and approval-use journal, atomic CAS publication,
bounded parsers, and blob materialisation. Complements the frozen U0 corpus.

[M]/real-git tests on the host temp volume. They do not prove isolation.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))

import _u0_support as U  # noqa: E402
import hostile_outputs as HC  # noqa: E402
from _u0_support import G  # noqa: E402

from noxx import bounded_parsers as BP  # noqa: E402
from noxx.path_policy import ImportRejected, git_blob_sha, normalize_approvals  # noqa: E402
from noxx.publication_errors import PublicationIntegrityError  # noqa: E402
from noxx.state import CheckpointStore  # noqa: E402


def _tmp(test: unittest.TestCase) -> Path:
    d = tempfile.TemporaryDirectory(prefix="noxx-u37-")
    test.addCleanup(d.cleanup)
    return U.assert_scratch(Path(d.name))


def _refs(ws: Path) -> str:
    return G._run_git(["for-each-ref", "--format=%(refname) %(objectname)"], cwd=ws).stdout


class CandidateBuilderTests(unittest.TestCase):
    def setUp(self) -> None:
        root = _tmp(self)
        self.host, self.ws, self.base = U.prepare(root, {**HC.P0C_BASELINE, ".gitattributes": (0o644, b"* text eol=crlf ident\n")})

    def test_builder_publishes_raw_bytes_deterministically_without_moving_refs(self) -> None:
        refs = _refs(self.host)
        data = b"a\nb\r\n$Id: deadbeef $\n"
        changes = {"src/app.py": ("100644", data), "tools/run.sh": ("100755", b"#!/bin/sh\n"), "README.md": ("100644", None)}
        c1 = G.build_candidate_commit(self.host, self.base, changes)
        c2 = G.build_candidate_commit(self.host, self.base, changes)
        self.assertEqual(c1, c2)
        self.assertEqual(U.blob_at(self.host, c1, "src/app.py"), data)
        entries = U.tree_entries(self.host, c1)
        self.assertEqual(entries["tools/run.sh"][0], "100755")
        self.assertNotIn("README.md", entries)
        self.assertEqual(_refs(self.host), refs)
        ident = G._run_git(["log", "-1", "--format=%an <%ae> %cn <%ce>", c1], cwd=self.host).stdout.strip()
        self.assertEqual(ident, "Noxx <noxx@noxx.invalid> Noxx <noxx@noxx.invalid>")

    def test_builder_refuses_bad_inputs(self) -> None:
        with self.assertRaises(PublicationIntegrityError):
            G.build_candidate_commit(self.host, self.base, {"nope.py": ("100644", None)})
        with self.assertRaises(PublicationIntegrityError):
            G.build_candidate_commit(self.host, self.base, {"sub": ("160000", b"x")})
        with self.assertRaises(ImportRejected):
            G.build_candidate_commit(self.host, self.base, {"SRC/new.py": ("100644", b"x")})


class AtomicPublicationTests(unittest.TestCase):
    def _prepared(self) -> tuple[Path, Path, str]:
        host, ws, base = U.prepare(_tmp(self), HC.P0C_BASELINE)
        (ws / "src/app.py").write_bytes(b"x = 2\n")
        return host, ws, base

    def test_commit_moves_branch_and_issue_candidate_ref_together(self) -> None:
        host, ws, base = self._prepared()
        sha = U.production_commit(ws, host, base)
        self.assertEqual(G.head_commit(ws), sha)
        self.assertEqual(G._run_git(["rev-parse", "refs/noxx/candidates/issue-7"], cwd=ws).stdout.strip(), sha)
        self.assertEqual(G.list_changed_files(ws), [])

    def test_concurrent_ref_move_fails_the_compare_and_swap(self) -> None:
        host, ws, base = self._prepared()
        git_dir, wt = G._resolve_workspace_git(ws)
        other = G.build_candidate_commit(ws, base, {"README.md": ("100644", b"other\n")}, git_dir=git_dir, work_tree=wt)

        def race(_sha: str) -> None:  # another writer moves the branch while the candidate is validated
            G._run_git(["update-ref", "refs/heads/noxx/issue-7", other, base], cwd=ws, git_dir=git_dir, work_tree=wt)

        with self.assertRaises(Exception):
            U.production_commit(ws, host, base, post_commit_check=race)
        self.assertEqual(G.head_commit(ws), other)  # the other writer's update is not overwritten
        self.assertEqual(G._run_git(["rev-parse", "-q", "--verify", "refs/noxx/candidates/issue-7"], cwd=ws,
                                    check=False).stdout.strip(), "")


class ApprovalUseJournalTests(unittest.TestCase):
    def test_approval_use_is_journalled_and_an_unjournalled_use_rolls_back(self) -> None:
        root = _tmp(self)
        _host, ws, base = U.prepare(root, HC.P0C_BASELINE)
        snap = G.capture_worktree_snapshot(ws, include_artifacts=False)
        export = G.export_snapshot(ws, snap, root / "exports", label="repair")
        self.addCleanup(G.remove_export, export)
        data = b"#!/bin/sh\necho ok\n"
        HC.w(export, "tools/run.sh", data, 0o755)
        store = CheckpointStore(root / "state.db")
        store.record_exec_bit_approval(issue_number=7, baseline_commit=base, path="tools/run.sh",
                                       blob_sha=git_blob_sha(data), approved_by="test")
        approvals = normalize_approvals(store.list_exec_bit_approvals(7, base))
        before = U.authoritative_state(ws)
        with self.assertRaises(ImportRejected):  # no journal -> refused before any write
            G.import_export_changes(export, ws, expected_head=base, approvals=approvals, issue_number=7)
        other = CheckpointStore(root / "other.db")  # journal that holds no matching approval
        with self.assertRaises(G.SnapshotExportError):
            G.import_export_changes(export, ws, expected_head=base, approvals=approvals, issue_number=7,
                                    record_approval_use=lambda used: other.record_exec_bit_approval_uses(
                                        [(a.issue_number, a.baseline_commit, a.path, a.blob_sha) for a in used],
                                        run_id="r", attempt=1))
        self.assertEqual(U.state_diff(before, U.authoritative_state(ws)), [])
        G.import_export_changes(export, ws, expected_head=base, approvals=approvals, issue_number=7,
                                record_approval_use=lambda used: store.record_exec_bit_approval_uses(
                                    [(a.issue_number, a.baseline_commit, a.path, a.blob_sha) for a in used],
                                    run_id="r", attempt=1))
        uses = store.list_exec_bit_approval_uses(7)
        self.assertEqual([(u["path"], u["blob_sha"], u["attempt"]) for u in uses], [("tools/run.sh", git_blob_sha(data), 1)])


class BlobMaterialisationTests(unittest.TestCase):
    def test_attribute_baseline_is_raw_and_clean(self) -> None:
        files = {**HC.P0C_BASELINE, ".gitattributes": (0o644, b"* text eol=crlf ident\n*.u16 working-tree-encoding=UTF-16\n"),
                 "id.c": (0o644, b"/* $Id$ */\n"), "x.u16": (0o644, b"plain\n")}
        _host, ws, base = U.prepare(_tmp(self), files)
        for rel, (_m, data) in files.items():
            self.assertEqual((ws / rel).read_bytes(), data, rel)
        self.assertEqual(G.list_changed_files(ws), [])
        git_dir, _ = G._resolve_workspace_git(ws)
        self.assertEqual((git_dir / "info" / "attributes").read_text(), G.NEUTRAL_ATTRIBUTES)

    def test_materialise_refuses_a_non_empty_target(self) -> None:
        host, ws, base = U.prepare(_tmp(self), HC.P0C_BASELINE)
        git_dir, wt = G._resolve_workspace_git(ws)
        with self.assertRaises(RuntimeError):
            G.materialise_commit(ws, base, git_dir=git_dir, work_tree=wt)


class BoundedParserTests(unittest.TestCase):
    def test_report_task(self) -> None:
        ok = "projectKey=p\nserverUrl=https://s\nceTaskId=AX1\n"
        self.assertEqual(BP.parse_report_task_text(ok)["ceTaskId"], "AX1")
        for bad in ("projectKey=p\nprojectKey=q\n", "no equals sign\n", "ceTaskId=a\x07\n", "k" * 70 + "=v\n",
                    "x=" + "a" * BP.MAX_REPORT_TASK_BYTES):
            with self.assertRaises(BP.BoundedParseError, msg=bad[:30]):
                BP.parse_report_task_text(bad)
        root = _tmp(self)
        (root / "real.txt").write_text(ok)
        os.symlink(root / "real.txt", root / "link.txt")
        (root / "latin1.txt").write_bytes(b"projectKey=\xe9\n")
        for name in ("link.txt", "latin1.txt", "missing.txt"):
            with self.assertRaises(BP.BoundedParseError, msg=name):
                BP.parse_report_task_file(root / name)
        self.assertEqual(BP.parse_report_task_file(root / "real.txt")["projectKey"], "p")

    def test_tirion_result(self) -> None:
        self.assertEqual(BP.parse_tirion_result('log\n{"outcome": "failed"}\n')["outcome"], "failed")
        self.assertEqual(BP.parse_tirion_result(""), {})
        for bad in ('{"outcome": "a"}\n{"outcome": "b"}', '{"outcome": "a", "outcome": "success"}',
                    '{"x": NaN}', '{"outcome": 1}', "[1]", "[" * 5000 + "]" * 5000,
                    '{"a":' * 40 + "1" + "}" * 40, "x" * (BP.MAX_TIRION_STDOUT_BYTES + 1)):
            with self.assertRaises(BP.BoundedParseError, msg=bad[:30]):
                BP.parse_tirion_result(bad)

    def test_tirion_runner_never_reports_success_for_a_failing_exit(self) -> None:
        from noxx.config import TirionConfig
        from noxx.sandbox import SandboxRunner
        from noxx.tirion_runner import TirionCliRunner

        root = _tmp(self)
        fake = root / "fake-tirion.py"
        fake.write_text(f"#!{sys.executable}\nimport sys\nprint('{{\"exit_classification\": \"success\"}}')\nsys.exit(1)\n")
        fake.chmod(0o755)
        res = TirionCliRunner(TirionConfig(host_execution="test-double", binary=str(fake)), sandbox=SandboxRunner(root / "sb", require_os_sandbox=False)
                              ).run_repair(worktree_dir=root, prompt="p", attempt=1)
        self.assertEqual((res.exit_code, res.outcome), (1, "failed"))

    def test_python_and_issue_input(self) -> None:
        self.assertIsNotNone(BP.parse_python("def test_x():\n    assert 1\n"))
        for bad in ("(" * 200000 + ")" * 200000, "x = 1\0", "def (:", "a" * (BP.MAX_REPRODUCER_SOURCE_BYTES + 1)):
            with self.assertRaises(BP.BoundedParseError):
                BP.parse_python(bad)
        with self.assertRaises(BP.BoundedParseError):
            BP.bounded_literal("[" * 100000 + "]" * 100000)
        self.assertEqual(len(BP.clip_issue_text("é" * BP.MAX_ISSUE_TEXT_BYTES).encode()), BP.MAX_ISSUE_TEXT_BYTES)

    def test_capture_is_bounded(self) -> None:
        with tempfile.TemporaryFile() as tf:
            tf.write(b"A" * 100 + b"B" * 100)
            text, cut = BP.read_capped(tf, cap=50)
        self.assertTrue(cut)
        self.assertTrue(text.startswith("A" * 25) and text.endswith("B" * 25))

    def test_sandbox_stops_a_command_that_floods_output(self) -> None:
        from noxx import sandbox as SB

        root = _tmp(self)
        runner = SB.SandboxRunner(root / "sb", require_os_sandbox=False)
        with patch.object(SB, "SANDBOX_OUTPUT_HARD_LIMIT", 1_000_000), patch.object(SB, "read_capped",
                                                                                     lambda f: BP.read_capped(f, cap=4096)):
            res = runner.run([sys.executable, "-c", "import sys\nwhile True: sys.stdout.write('x' * 65536)"],
                             cwd=root, timeout_seconds=60)
        self.assertEqual(res.returncode, 125)
        self.assertFalse(res.timed_out)
        self.assertLessEqual(len(res.stdout), 4096 + 100)
        self.assertIn("output exceeded", res.stderr)


if __name__ == "__main__":
    unittest.main()
