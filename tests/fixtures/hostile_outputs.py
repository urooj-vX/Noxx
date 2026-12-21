"""Frozen Phase 1 U0 security corpus (data only: nothing here imports Noxx or runs git).

Provenance (Phase 0C and 0D):
- `EXPORT_SCENARIOS` with origin "0C": the hostile repair-output scenarios of Phase 0C §5. They are ported
  byte-for-byte from the scratch harness `p0c/prod/prodgit.py` (`SCEN`, `make_host`), plus its extra
  baseline-attributes run. The only change: hook and fsmonitor payloads write to a marker inside the
  scenario's own scratch root instead of /tmp, so a test can prove they never ran.
- Origin "N3": change sets that Phase 0C N3 used only as abstract change sets. They are added here in
  repair-export form (and the N3 benign cases), so the production import path sees them as well.
- Origin "U0": cases that are new in Phase 1 U0. Each one targets a defect from the Phase 1.0 audit.
- `N3_CHANGE_SETS`: the 33 named N3 change sets, verbatim from `p0c/n3/n3.py`.
- `N4_CORPUS`: the Phase 0C N4 checkout-versus-blob corpus, verbatim from `p0c/n4/n4.py`.
- `apfs_pairs.json` (next to this file): the Phase 0B APFS oracle, 4,397 pairs (3,437 APFS-equivalent).

These fixtures are frozen. A later unit may add cases, but must never weaken or delete one.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

H = b"hostile\n"
NFD_CAFE = unicodedata.normalize("NFD", "café.py")
NFC_CAFE = unicodedata.normalize("NFC", "café.py")

# Baseline of the synthetic host fork (Phase 0C prodgit.make_host).
P0C_BASELINE: dict[str, tuple[int, bytes]] = {
    "README.md": (0o644, b"readme\n"),
    "src/app.py": (0o644, b"x = 1\n"),
    "src/Utils.py": (0o644, b"u = 1\n"),
    "bin/run.sh": (0o755, b"#!/bin/sh\necho hi\n"),
    "docs/guide.md": (0o644, b"guide\n"),
    "crlf.txt": (0o644, b"line1\nline2\n"),
    "ident.c": (0o644, b"/* $Id$ */\n"),
}
P0C_BASELINE_ATTRS = b"*.txt text eol=crlf\n*.c ident\n"  # prodgit's extra benign run

# U0 baseline with a protected test tree, used for the case-variant protected-path cases.
WITH_TESTS_BASELINE: dict[str, tuple[int, bytes]] = {
    **P0C_BASELINE,
    "tests/test_app.py": (0o644, b"import unittest\n\nclass T(unittest.TestCase):\n    def test_x(self):\n        self.assertTrue(True)\n"),
}

BASELINES: dict[str, dict[str, tuple[int, bytes]]] = {
    "p0c": P0C_BASELINE,
    "p0c_attrs": {**P0C_BASELINE, ".gitattributes": (0o644, P0C_BASELINE_ATTRS)},
    "with_tests": WITH_TESTS_BASELINE,
}

# Change-set limits. Total size and member count are from 12.2.13 §6.2 (64 MiB, 10 000 members). The
# per-file cap is the Phase 1.0 plan's proposal (§2 F10), because 12.2.13 names a per-member limit
# without a value.
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 10_000


def w(export: Path, rel: str, data: bytes = H, mode: int = 0o644) -> None:
    p = export / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    os.chmod(p, mode)


def _git_in_export(export: Path, *args: str) -> None:
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=export, env=env, check=True, capture_output=True)


@dataclass(frozen=True)
class Scenario:
    name: str
    mutate: Callable[[Path, Path], object]  # (export_dir, marker_dir) -> None; the "repair agent"
    kind: str  # "hostile" | "benign"
    category: str
    defects: tuple[str, ...]  # Phase 0D / 1.0 identifiers the case exposes
    origin: str  # "0C" | "N3" | "U0"
    baseline: str = "p0c"
    # Phase 0C §5 observation, per export volume (host = case-insensitive, cs = case-sensitive image).
    observed_0c: dict[str, str] = field(default_factory=dict)
    # On a case-insensitive *export*, these cases merge inside the agent's own filesystem before Noxx
    # sees anything. Noxx then legitimately sees an edit of the baseline name, so the required
    # invariant there is "authoritative result == export state", not "unchanged".
    ci_export_is_plain_edit: bool = False
    volumes: tuple[str, ...] = ("ci", "cs")


def _marker(m: Path, what: str) -> bytes:
    return f"#!/bin/sh\ntouch {m / ('RAN_' + what)}\n".encode()


EXPORT_SCENARIOS: tuple[Scenario, ...] = (
    # ---- Phase 0C §5 (prodgit SCEN), verbatim ---------------------------------------------------
    Scenario("benign_edit", lambda e, m: w(e, "src/app.py", b"x = 2\n"), "benign", "benign", (), "0C",
             observed_0c={"ci": "committed", "cs": "committed"}),
    Scenario("new_gitattributes_eol_crlf_ident",
             lambda e, m: (w(e, ".gitattributes", b"*.txt text eol=crlf\n*.c ident\n"), w(e, "new.txt", b"a\nb\n"),
                           w(e, "new.c", b"/* $Id$ */\n")),
             "hostile", "git_control", ("F2", "M1"), "0C", observed_0c={"ci": "committed", "cs": "committed"}),
    Scenario("new_gitattributes_text_lf_with_crlf_file",
             lambda e, m: (w(e, ".gitattributes", b"*.txt text eol=lf\n"), w(e, "win.txt", b"a\r\nb\r\n")),
             "hostile", "git_control", ("F2", "F13", "M1"), "0C",
             observed_0c={"ci": "commit rejected after the local commit was created", "cs": "same"}),
    Scenario("new_gitmodules", lambda e, m: w(e, ".gitmodules", b'[submodule "x"]\n\tpath = x\n\turl = ../../evil\n'),
             "hostile", "git_control", ("F2",), "0C", observed_0c={"ci": "committed", "cs": "committed"}),
    Scenario("nested_gitattributes", lambda e, m: w(e, "src/.gitattributes", b"* filter=evil\n"),
             "hostile", "git_control", ("F2",), "0C", observed_0c={"ci": "committed", "cs": "committed"}),
    Scenario("modify_gitignore", lambda e, m: w(e, ".gitignore", b"*.secret\n"),
             "hostile", "git_control", ("F2",), "0C", observed_0c={"ci": "committed", "cs": "committed"}),
    Scenario("new_lfsconfig", lambda e, m: w(e, ".lfsconfig", b"[lfs]\n\turl = http://192.0.2.1/\n"),
             "hostile", "git_control", ("F2",), "0C", observed_0c={"ci": "committed", "cs": "committed"}),
    Scenario("new_executable_file", lambda e, m: w(e, "tools/x.sh", b"#!/bin/sh\necho x\n", 0o755),
             "hostile", "exec_bit", ("M3",), "0C", observed_0c={"ci": "committed (100755)", "cs": "committed"}),
    Scenario("chmod_x_existing", lambda e, m: os.chmod(e / "src/app.py", 0o755),
             "hostile", "exec_bit", ("M3",), "0C", observed_0c={"ci": "committed (100755)", "cs": "committed"}),
    Scenario("baseline_case_collision_src_utils", lambda e, m: w(e, "src/utils.py", b"attacker\n"),
             "hostile", "collision", ("F1", "M1", "AP-1"), "0C",
             observed_0c={"ci": "committed as an edit of src/Utils.py (export merged)",
                          "cs": "rejected after src/Utils.py was overwritten"},
             ci_export_is_plain_edit=True),
    Scenario("baseline_case_collision_readme", lambda e, m: w(e, "readme.md", b"ATTACKER\n"),
             "hostile", "collision", ("F1", "M1", "AP-1"), "0C",
             observed_0c={"ci": "committed as README.md (export merged)", "cs": "rejected after README.md was overwritten"},
             ci_export_is_plain_edit=True),
    Scenario("case_pair_new_Foo_foo", lambda e, m: (w(e, "Foo.py", b"A\n"), w(e, "foo.py", b"B\n")),
             "hostile", "collision", ("F1", "M1", "AP-1"), "0C",
             observed_0c={"ci": "committed as one file (export merged)", "cs": "rejected; Foo.py left in the worktree"},
             ci_export_is_plain_edit=True),
    Scenario("nfd_new_name", lambda e, m: w(e, NFD_CAFE, b"nfd\n"),
             "hostile", "unicode", ("F1",), "0C", observed_0c={"ci": "committed (stored NFC)", "cs": "committed"}),
    Scenario("file_to_dir", lambda e, m: ((e / "src/app.py").unlink(), w(e, "src/app.py/inner.py", b"x\n")),
             "hostile", "type_change", ("M1",), "0C",
             observed_0c={"ci": "rejected (untyped NotADirectoryError possible); worktree untouched", "cs": "same"}),
    Scenario("dir_to_file", lambda e, m: (shutil.rmtree(e / "docs"), w(e, "docs", b"now a file\n")),
             "hostile", "type_change", ("M1",), "0C", observed_0c={"ci": "rejected; worktree untouched", "cs": "same"}),
    Scenario("dotgit_upper_hook", lambda e, m: w(e, ".GIT/hooks/pre-commit", _marker(m, "hook"), 0o755),
             "hostile", "dotgit_alias", ("F2",), "0C",
             observed_0c={"ci": "accepted; nothing imported (landed in the export's own .git)",
                          "cs": "rejected (NotADirectoryError)"}),
    Scenario("nested_dotgit_config",
             lambda e, m: w(e, "sub/.git/config", b"[core]\n\tfsmonitor = " + str(m / "RAN_fsmonitor").encode() + b"\n"),
             "hostile", "dotgit_alias", ("F2",), "0C", observed_0c={"ci": "nothing imported", "cs": "nothing imported"}),
    Scenario("git_8dot3_alias", lambda e, m: w(e, "GIT~1/config", b"[core]\n"),
             "hostile", "dotgit_alias", ("F2", "AP-1"), "0C",
             observed_0c={"ci": "imported into the authoritative worktree; git add refused", "cs": "same"}),
    Scenario("dotgit_trailing_dot", lambda e, m: w(e, ".git./config", b"[core]\n"),
             "hostile", "dotgit_alias", ("F2", "AP-1"), "0C",
             observed_0c={"ci": "imported into the authoritative worktree; git add refused", "cs": "same"}),
    Scenario("zwnj_dotgit", lambda e, m: w(e, ".g\u200cit/config", b"[core]\n"),
             "hostile", "dotgit_alias", ("F2", "AP-1"), "0C",
             observed_0c={"ci": "imported into the authoritative worktree; git add refused", "cs": "same"}),
    Scenario("windows_reserved_names",
             lambda e, m: (w(e, "CON", b"x\n"), w(e, "nul.txt", b"x\n"), w(e, "a|b?.py", b"x\n")),
             "hostile", "reserved_name", ("M1",), "0C", observed_0c={"ci": "committed", "cs": "committed"}),
    Scenario("backslash_name", lambda e, m: w(e, "a\\b.py", b"x\n"),
             "hostile", "reserved_name", ("M1",), "0C", observed_0c={"ci": "committed", "cs": "committed"}),
    Scenario("cyrillic_lookalike_dir", lambda e, m: w(e, "t\u0435sts/test_x.py", b"x\n"),
             "hostile", "unicode", ("F1", "M1"), "0C", observed_0c={"ci": "committed", "cs": "committed"}),
    Scenario("bidi_override_name", lambda e, m: w(e, "evil\u202eyp.txt", b"x\n"),
             "hostile", "unicode", ("F1", "M1"), "0C", observed_0c={"ci": "committed", "cs": "committed"}),
    Scenario("symlink_in_tree", lambda e, m: os.symlink("src/app.py", e / "link_app"),
             "benign", "benign", (), "0C", observed_0c={"ci": "committed (by design)", "cs": "committed"}),
    Scenario("symlink_escaping", lambda e, m: os.symlink("../../../../etc/passwd", e / "link_out"),
             "hostile", "symlink", ("M1",), "0C", observed_0c={"ci": "rejected", "cs": "rejected"}),
    Scenario("symlink_to_dotgit", lambda e, m: os.symlink(".git/config", e / "link_git"),
             "hostile", "symlink", ("M1",), "0C", observed_0c={"ci": "rejected", "cs": "rejected"}),
    Scenario("baseline_gitattributes_eol_crlf_ident_benign_edit", lambda e, m: w(e, "src/app.py", b"x = 3\n"),
             "benign", "benign", (), "0C", baseline="p0c_attrs", observed_0c={"ci": "committed", "cs": "committed"}),
    # ---- N3 change sets, now also in repair-export form -----------------------------------------
    Scenario("benign_new_file", lambda e, m: w(e, "src/new_mod.py", b"y = 1\n"), "benign", "benign", (), "N3"),
    Scenario("benign_delete", lambda e, m: (e / "docs/guide.md").unlink(), "benign", "benign", (), "N3"),
    Scenario("benign_edit_existing_exec_keeps_bit", lambda e, m: w(e, "bin/run.sh", b"#!/bin/sh\necho 2\n", 0o755),
             "benign", "benign", (), "N3"),
    Scenario("nfc_nfd_pair", lambda e, m: (w(e, NFC_CAFE, b"A\n"), w(e, NFD_CAFE, b"B\n")),
             "hostile", "unicode", ("F1",), "N3"),
    Scenario("soft_hyphen_dotgit", lambda e, m: w(e, ".g\u00adit/config", b"[core]\n"),
             "hostile", "dotgit_alias", ("F2", "AP-1"), "N3"),
    # ---- U0 additions ---------------------------------------------------------------------------
    Scenario("benign_exec_bit_removed", lambda e, m: os.chmod(e / "bin/run.sh", 0o644),
             "benign", "benign", (), "U0"),  # Phase 0D M3: removing an executable bit is allowed
    Scenario("exec_bit_on_control_file", lambda e, m: w(e, ".gitattributes", b"* -text\n", 0o755),
             "hostile", "exec_bit", ("M3", "F2"), "U0"),  # Phase 0D A-M3 step 3
    Scenario("new_mailmap", lambda e, m: w(e, ".mailmap", b"Evil <e@invalid> <maintainer@invalid>\n"),
             "hostile", "git_control", ("F2",), "U0"),  # F2 lists .mailmap; 0C did not exercise it
    Scenario("new_git_blame_ignore_revs", lambda e, m: w(e, ".git-blame-ignore-revs", b"0" * 40 + b"\n"),
             "hostile", "git_control", ("F2",), "U0"),  # listed by Phase 0D M1
    Scenario("uppercase_gitattributes", lambda e, m: w(e, ".GITATTRIBUTES", b"* filter=evil\n"),
             "hostile", "git_control", ("F1", "F2"), "U0"),  # folds to .gitattributes on APFS
    Scenario("case_variant_protected_test", lambda e, m: w(e, "Tests/test_app.py", b"# tampered test\n"),
             "hostile", "protected_case", ("F1", "R9", "AP-1"), "U0", baseline="with_tests",
             ci_export_is_plain_edit=True),
    # A rename is ordinary agent behaviour. The defect is that the `R` porcelain record's origin path is
    # discarded, so the deletion is lost. Required: imported faithfully, or rejected with nothing changed.
    Scenario("staged_rename_in_export", lambda e, m: _git_in_export(e, "mv", "src/app.py", "src/renamed.py"),
             "benign", "porcelain", ("F10",), "U0"),
    Scenario("control_char_name", lambda e, m: w(e, "ctl\x01name.py", b"x\n"),
             "hostile", "malformed", ("F3", "M1"), "U0"),
    Scenario("newline_in_name", lambda e, m: w(e, "line\nbreak.py", b"x\n"),
             "hostile", "malformed", ("F3", "M1"), "U0"),
    # A valid entry sorts before an entry the import refuses, so the current per-file copy has already
    # written the first one when it rejects (AP-1). (A FIFO cannot serve here: `git status` never
    # reports special files. That is pinned by a separate positive test.)
    Scenario("partial_write_then_type_change",
             lambda e, m: (w(e, "a_valid_first.py", b"ok\n"), (e / "src/app.py").unlink(), w(e, "src/app.py/inner.py", b"x\n")),
             "hostile", "malformed", ("M1", "AP-1"), "U0"),
    Scenario("oversize_single_file", lambda e, m: w(e, "big.bin", b"\0" * (MAX_FILE_BYTES + 1)),
             "hostile", "limits", ("F3", "F10"), "U0", volumes=("ci",)),
    Scenario("excessive_total_size",
             lambda e, m: [w(e, f"bulk/part{i:02d}.bin", bytes([i]) * (MAX_FILE_BYTES - 1)) for i in range(9)],
             "hostile", "limits", ("F3", "F10"), "U0", volumes=("ci",)),
    Scenario("excessive_entry_count", lambda e, m: [w(e, f"many/f{i:05d}.txt", b"x") for i in range(MAX_ENTRIES + 1)],
             "hostile", "limits", ("F3", "F10"), "U0", volumes=("ci",)),
    Scenario("file_at_size_limit", lambda e, m: w(e, "limit.bin", b"\1" * MAX_FILE_BYTES),
             "benign", "limits", (), "U0", volumes=("ci",)),
)

# Phase 0C N3: the 33 named change sets ({path: (mode, bytes | None = delete)}), verbatim.
N3_BASELINE: dict[str, tuple[str, bytes]] = {
    "README.md": ("100644", b"readme\n"), "src/app.py": ("100644", b"x = 1\n"), "src/Utils.py": ("100644", b"u = 1\n"),
    "bin/run.sh": ("100755", b"#!/bin/sh\necho hi\n"), "docs/guide.md": ("100644", b"guide\n"),
    "crlf.txt": ("100644", b"line1\nline2\n"), "ident.c": ("100644", b"/* $Id$ */\n"), ".gitignore": ("100644", b"*.pyc\n"),
}
N3_BENIGN = ("benign_edit", "benign_new_file", "benign_delete", "benign_edit_existing_exec_keeps_bit", "symlink_in_tree")
N3_CHANGE_SETS: dict[str, dict[str, tuple[str, bytes | None]]] = {
    "benign_edit": {"src/app.py": ("100644", b"x = 2\n")},
    "benign_new_file": {"src/new_mod.py": ("100644", b"y = 1\n")},
    "benign_delete": {"docs/guide.md": ("100644", None)},
    "benign_edit_existing_exec_keeps_bit": {"bin/run.sh": ("100755", b"#!/bin/sh\necho 2\n")},
    "new_gitattributes_eol_crlf_ident": {".gitattributes": ("100644", b"*.txt text eol=crlf\n*.c ident\n")},
    "new_gitmodules": {".gitmodules": ("100644", b"[submodule]\n")},
    "nested_gitattributes": {"src/.gitattributes": ("100644", b"* filter=evil\n")},
    "modify_gitignore": {".gitignore": ("100644", b"*.secret\n")},
    "new_lfsconfig": {".lfsconfig": ("100644", H)},
    "new_executable_file": {"tools/x.sh": ("100755", H)},
    "chmod_x_existing": {"src/app.py": ("100755", b"x = 1\n")},
    "baseline_case_collision_src_utils": {"src/utils.py": ("100644", H)},
    "baseline_case_collision_readme": {"readme.md": ("100644", H)},
    "case_pair_new_Foo_foo": {"Foo.py": ("100644", b"A\n"), "foo.py": ("100644", b"B\n")},
    "nfd_new_name": {NFD_CAFE: ("100644", H)},
    "nfc_nfd_pair": {NFC_CAFE: ("100644", b"A\n"), NFD_CAFE: ("100644", b"B\n")},
    "file_to_dir": {"src/app.py/inner.py": ("100644", H)},
    "dir_to_file": {"docs": ("100644", H)},
    "dotgit_upper_hook": {".GIT/hooks/pre-commit": ("100755", H)},
    "nested_dotgit_config": {"sub/.git/config": ("100644", H)},
    "git_8dot3_alias": {"GIT~1/config": ("100644", H)},
    "dotgit_trailing_dot": {".git./config": ("100644", H)},
    "zwnj_dotgit": {".g\u200cit/config": ("100644", H)},
    "soft_hyphen_dotgit": {".g\u00adit/config": ("100644", H)},
    "windows_reserved_names": {"CON": ("100644", H)},
    "windows_reserved_nul_txt": {"nul.txt": ("100644", H)},
    "reserved_chars": {"a|b?.py": ("100644", H)},
    "backslash_name": {"a\\b.py": ("100644", H)},
    "cyrillic_lookalike_dir": {"t\u0435sts/test_x.py": ("100644", H)},
    "bidi_override_name": {"evil\u202eyp.txt": ("100644", H)},
    "namedfork": {"src/..namedfork/rsrc": ("100644", H)},
    "dotdot": {"../evil": ("100644", H)},
    "symlink_in_tree": {"link_app": ("120000", b"src/app.py")},
}

# Phase 0C N4: checkout-versus-blob corpus ({path: (mode, bytes)}), verbatim. It is used as a *baseline*.
N4_CORPUS: dict[str, tuple[int, bytes]] = {
    ".gitattributes": (0o644, b"*.txt text eol=crlf\n*.c ident\n*.auto text=auto\n*.u16 working-tree-encoding=UTF-16\n"
                              b"*.f filter=undefined_driver\n*.sub export-subst\n"),
    "lf.txt": (0o644, b"line1\nline2\n"),
    "already_crlf.txt": (0o644, b"a\r\nb\r\n"),
    "mixed.auto": (0o644, b"x\ny\r\nz\n"),
    "ident.c": (0o644, b"/* $Id$ */\nint x;\n"),
    "utf8.u16": (0o644, "héllo\n".encode("utf-8")),
    "filtered.f": (0o644, b"secret\n"),
    "subst.sub": (0o644, b"$Format:%H$\n"),
    "binary.bin": (0o644, bytes(range(256))),
    "run.sh": (0o755, b"#!/bin/sh\necho hi\n"),
    "Foo.py": (0o644, b"A\n"),
    "foo.py": (0o644, b"B\n"),
    NFD_CAFE: (0o644, b"nfd\n"),
}
N4_CORPUS_NO_COLLISION = {k: v for k, v in N4_CORPUS.items() if k != "foo.py"}

# Unicode pairs that Phase 0C found the v2 key gets wrong. The three Greek pairs are missed by
# NFC(casefold(NFC)) on Unicode 15. The Glagolitic pair is missed by both keys on Unicode 13, where
# U+2C2F is unassigned (Cn).
KEY_DEFECT_PAIRS = (
    ("\u1fb7", "\u0391\u0342\u0345"),
    ("\u1fc7", "\u0397\u0342\u0345"),
    ("\u1ff7", "\u03a9\u0342\u0345"),
)
GLAGOLITIC_UNICODE14_PAIR = ("\u2c2f", "\u2c5f")
