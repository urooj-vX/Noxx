from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from noxx.reproducer_guard import ReproducerGuard, is_outside_directory


class ReproducerGuardTests(unittest.TestCase):
    def test_write_lock_and_verify_outside_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worktree = root / "worktrees" / "issue-1"
            worktree.mkdir(parents=True)
            guard = ReproducerGuard(root / "reproducers")

            repro_path, sha = guard.write_and_lock(
                1,
                "def test_repro_issue_1():\n    assert False\n",
                worktree_dir=worktree,
            )

            self.assertTrue(is_outside_directory(repro_path, worktree))
            ok, actual = guard.verify_integrity(repro_path, sha, worktree_dir=worktree)
            self.assertTrue(ok)
            self.assertEqual(actual, sha)

    def test_detects_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worktree = root / "worktree"
            worktree.mkdir()
            guard = ReproducerGuard(root / "reproducers")

            repro_path, sha = guard.write_and_lock(
                2,
                "def test_repro_issue_2():\n    assert 1 == 2\n",
                worktree_dir=worktree,
            )
            os.chmod(repro_path, stat.S_IRUSR | stat.S_IWUSR)
            repro_path.write_text("def test_repro_issue_2():\n    assert True\n", encoding="utf-8")

            ok, msg = guard.verify_integrity(repro_path, sha, worktree_dir=worktree)
            self.assertFalse(ok)
            self.assertIn("hash mismatch", msg)

    def test_rejects_reproducer_inside_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp) / "worktree"
            worktree.mkdir()
            guard = ReproducerGuard(worktree / "nested_reproducers")

            with self.assertRaises(RuntimeError):
                guard.write_and_lock(
                    3,
                    "def test_repro_issue_3():\n    assert False\n",
                    worktree_dir=worktree,
                )


if __name__ == "__main__":
    unittest.main()
