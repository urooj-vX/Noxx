"""Controlled synthetic repository for Phase 6 repair runs (no secrets, deterministic).

Defect: `inventory.stock.restock_needed` treats the threshold as exclusive (`level < threshold`), but the
documented contract (and issue #7) says items AT the threshold must be restocked too. The fix is a genuine
one-character source change. `run_tests.py` runs the existing regression tests, which pass on the baseline
and must keep passing; `tests/test_issue_7.py` is the reproducer and fails on the baseline.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from noxx.vm.mock_pipeline import Issue

FILES = {
    "README.md": "# inventory\n\nTiny stock-level helpers used by the Noxx Phase 6 repair demonstration.\n",
    "inventory/__init__.py": "",
    "inventory/stock.py": '''"""Stock-level helpers."""


def restock_needed(levels, threshold):
    """Return the names of items whose stock level is at or below `threshold`, sorted by name.

    `levels` maps item name -> current stock level (int). An item exactly at the threshold must be restocked.
    """
    if threshold < 0:
        raise ValueError("threshold must be non-negative")
    return sorted(name for name, level in levels.items() if level < threshold)


def total_units(levels):
    """Total number of units across all items."""
    return sum(levels.values())
''',
    "tests/__init__.py": "",
    "tests/test_stock.py": '''import unittest

from inventory.stock import restock_needed, total_units


class StockTests(unittest.TestCase):
    def test_below_threshold_is_reported_sorted(self):
        self.assertEqual(restock_needed({"bolt": 1, "anchor": 0, "nut": 50}, 5), ["anchor", "bolt"])

    def test_well_stocked_items_are_not_reported(self):
        self.assertEqual(restock_needed({"nut": 50, "washer": 9}, 5), [])

    def test_empty_inventory(self):
        self.assertEqual(restock_needed({}, 3), [])

    def test_negative_threshold_rejected(self):
        with self.assertRaises(ValueError):
            restock_needed({"nut": 1}, -1)

    def test_total_units(self):
        self.assertEqual(total_units({"a": 2, "b": 3}), 5)


if __name__ == "__main__":
    unittest.main()
''',
    "tests/test_issue_7.py": '''"""Reproducer for issue #7: an item exactly at the threshold is not reported for restocking."""
import sys
import unittest

sys.path.insert(0, ".")
from inventory.stock import restock_needed  # noqa: E402


class Issue7(unittest.TestCase):
    def test_item_at_threshold_needs_restock(self):
        self.assertEqual(restock_needed({"gear": 5, "spring": 7, "pin": 2}, 5), ["gear", "pin"])


if __name__ == "__main__":
    unittest.main()
''',
    "run_tests.py": '''"""Run the existing regression suite (not the issue reproducer)."""
import sys
import unittest

sys.path.insert(0, ".")
suite = unittest.defaultTestLoader.loadTestsFromName("tests.test_stock")
result = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(0 if result.wasSuccessful() else 1)
''',
}

ISSUE = Issue(7, "Items exactly at the restock threshold are not reported",
              "`restock_needed(levels, threshold)` is documented to return items whose stock is *at or below* the "
              "threshold, but an item whose level equals the threshold is missing from the result. Example: "
              "`restock_needed({'gear': 5, 'spring': 7, 'pin': 2}, 5)` returns `['pin']`; expected `['gear', 'pin']`.",
              "tests/test_issue_7.py")

GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "Noxx Fixture",
           "GIT_AUTHOR_EMAIL": "fixture@example.invalid", "GIT_COMMITTER_NAME": "Noxx Fixture",
           "GIT_COMMITTER_EMAIL": "fixture@example.invalid", "GIT_AUTHOR_DATE": "2026-12-21T00:00:00Z",
           "GIT_COMMITTER_DATE": "2026-12-21T00:00:00Z"}


def make_repo(root: Path) -> tuple[Path, str]:
    """Create the fixture repository at `root`; return (repo, baseline commit). Deterministic commit id."""
    repo = root / "inventory-fixture"
    repo.mkdir(parents=True)
    for rel, text in FILES.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(root), **GIT_ENV}
    def git(*a: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *a], env=env, check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-q", "-m", "inventory fixture baseline (issue #7 present)")
    return repo, git("rev-parse", "HEAD")


if __name__ == "__main__":  # manual use: python tests/_phase6_fixture.py <dir>
    import sys
    r, base = make_repo(Path(sys.argv[1]))
    print(r, base)
    os.sys.exit(0)
