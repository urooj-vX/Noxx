"""Phase 8.2: the Tirion download verifier (scripts/vm_fetch_tirion.py), offline.

[U] Runs the real verification chain over a synthetic, test-key-signed release (tests/data/tirion_release;
the `tirion` member is a non-executable ELF stub) with the module pins pointed at it: two-origin release
key, pinned key hash, OpenPGP signatures (stdlib verifier AND GnuPG), signed manifest, pinned archive hash
and size, exact archive members, static AArch64 ELF, pinned executable hash. No network: `--from` mode only.
The GnuPG half needs `gpg`; without it the verifier must refuse, and that is tested too.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import vm_fetch_tirion as vft  # noqa: E402

DATA = Path(__file__).resolve().parent / "data"
REL, PGP = DATA / "tirion_release", DATA / "openpgp"
FPR = (PGP / "fingerprint.txt").read_text().strip()
HAVE_GPG = shutil.which("gpg") is not None or Path("/opt/homebrew/bin/gpg").exists()


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


class FetchTirionTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory(prefix="p82ft-")
        self.addCleanup(self.d.cleanup)
        self.tmp = Path(self.d.name)
        exe_sha, exe_size = (REL / "exe.sha256").read_text().split()
        subkey = __import__("openpgp_verify").verify(str(PGP / "key.gpg"), str(PGP / "data.txt.sig"),
                                                     str(PGP / "data.txt"), FPR)["subkey"]
        self.pins = {"release": "v0.0.0-test", "archive": "test-archive.tar.gz",
                     "archive_size": (REL / "test-archive.tar.gz").stat().st_size,
                     "archive_sha256": sha(REL / "test-archive.tar.gz"),
                     "manifest_sha256": sha(REL / "test-archive.manifest.json"),
                     "release_key_sha256": sha(PGP / "key.gpg"), "primary_fingerprint": FPR, "signing_subkey": subkey,
                     "executable_sha256": exe_sha, "executable_size": int(exe_size),
                     "members": ["LICENSE", "LICENSE_THIRD_PARTY.txt", "tirion"],
                     "base_url": "https://invalid.example/", "key_mirror": "https://invalid.example/k"}
        p = mock.patch.dict(vft.PINS, self.pins, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def src(self, variant: str = "test-archive", mirror: bytes | None = None, **override) -> Path:
        s = self.tmp / f"src-{variant}-{len(list(self.tmp.iterdir()))}"
        s.mkdir()
        shutil.copy(REL / f"{variant}.tar.gz", s / "test-archive.tar.gz")
        shutil.copy(REL / f"{variant}.tar.gz.asc", s / "test-archive.tar.gz.asc")
        shutil.copy(REL / f"{variant}.manifest.json", s / "tirion-release-manifest.json")
        shutil.copy(REL / f"{variant}.manifest.json.asc", s / "tirion-release-manifest.json.asc")
        shutil.copy(PGP / "key.gpg", s / "tirion-release-key.pgp")
        (s / "sonarsource-public.key").write_bytes(mirror if mirror is not None else (PGP / "key.gpg").read_bytes())
        for name, data in override.items():
            (s / name.replace("__", ".").replace("_dash_", "-")).write_bytes(data)
        return s

    def run_main(self, src: Path, out: Path | None = None) -> tuple[int | str, str]:
        out = out or self.tmp / "out"
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                return vft.main(out, src), buf.getvalue()
        except SystemExit as e:
            return str(e.code), buf.getvalue()

    @unittest.skipUnless(HAVE_GPG, "gpg not installed (the second, independent verifier)")
    def test_U_correct_release_is_installed_with_provenance(self):
        rc, stdout = self.run_main(self.src())
        self.assertEqual(rc, 0, rc)
        self.assertTrue(json.loads(stdout)["verified"])
        out = self.tmp / "out"
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["LICENSE", "LICENSE_THIRD_PARTY.txt", "provenance.json", "tirion"])
        self.assertEqual(sha(out / "tirion"), self.pins["executable_sha256"])
        self.assertEqual(oct((out / "tirion").stat().st_mode & 0o777), "0o700")
        prov = json.loads((out / "provenance.json").read_text())
        self.assertEqual((prov["gpg"], prov["static_aarch64_elf"]), ("VALIDSIG ok", True))
        self.assertEqual(prov["signatures"]["test-archive.tar.gz"]["subkey"], self.pins["signing_subkey"])

    def test_U_release_key_must_match_the_second_origin_and_its_pin(self):
        rc, _ = self.run_main(self.src(mirror=(PGP / "short.gpg").read_bytes()))
        self.assertIn("release key differs", rc)
        vft.PINS["release_key_sha256"] = "0" * 64
        rc, _ = self.run_main(self.src())
        self.assertIn("release key differs", rc)

    def test_U_tampered_archive_fails_the_signature(self):
        s = self.src()
        b = bytearray((s / "test-archive.tar.gz").read_bytes())
        b[-5] ^= 1
        (s / "test-archive.tar.gz").write_bytes(bytes(b))
        with self.assertRaises(ValueError):
            vft.main(self.tmp / "out", s)
        self.assertFalse((self.tmp / "out").exists())

    def test_U_unexpected_signing_subkey_is_refused(self):
        vft.PINS["signing_subkey"] = "F" * 40
        rc, _ = self.run_main(self.src())
        self.assertIn("unexpected signing subkey", rc)

    @unittest.skipUnless(HAVE_GPG, "gpg not installed")
    def test_U_archive_or_manifest_differing_from_the_pins_is_refused(self):
        for key, val in (("archive_sha256", "0" * 64), ("manifest_sha256", "0" * 64), ("archive_size", 1),
                         ("release", "v9.9.9")):
            with self.subTest(key):
                with mock.patch.dict(vft.PINS, {key: val}):
                    rc, _ = self.run_main(self.src())
                self.assertIn("does not match the pinned value", rc)

    @unittest.skipUnless(HAVE_GPG, "gpg not installed")
    def test_U_signed_but_wrong_archives_are_refused(self):
        for variant, msg in (("test-archive-extra", "unexpected archive members"),
                             ("test-archive-dynamic", "dynamically linked")):
            with self.subTest(variant):
                a = REL / f"{variant}.tar.gz"
                with mock.patch.dict(vft.PINS, {"archive_sha256": sha(a), "archive_size": a.stat().st_size,
                                                "manifest_sha256": sha(REL / f"{variant}.manifest.json")}):
                    # the variant's manifest names the variant archive: point the pins at that name
                    name = json.loads((REL / f"{variant}.manifest.json").read_text())["archives"][0]["name"]
                    with mock.patch.dict(vft.PINS, {"archive": name}):
                        s = self.src(variant)
                        (s / "test-archive.tar.gz").rename(s / name)
                        (s / "test-archive.tar.gz.asc").rename(s / (name + ".asc"))
                        rc, _ = self.run_main(s)
                self.assertIn(msg, rc)
                self.assertFalse((self.tmp / "out").exists())

    @unittest.skipUnless(HAVE_GPG, "gpg not installed")
    def test_U_executable_hash_must_match_its_pin(self):
        vft.PINS["executable_sha256"] = "0" * 64
        rc, _ = self.run_main(self.src())
        self.assertIn("executable hash differs", rc)
        self.assertFalse((self.tmp / "out").exists())

    def test_U_missing_gpg_refuses_instead_of_skipping_the_second_verifier(self):
        with mock.patch.object(vft.shutil, "which", return_value=None), \
                mock.patch.object(vft.os.path, "exists", return_value=False):
            with self.assertRaises(SystemExit) as c:
                vft.gpg_verify(PGP / "key.gpg", PGP / "data.txt.sig", PGP / "data.txt")
        self.assertIn("both verifiers are required", str(c.exception.code))

    @unittest.skipUnless(HAVE_GPG, "gpg not installed")
    def test_U_gpg_rejects_a_signature_by_an_unpinned_key(self):
        with self.assertRaises(SystemExit):
            vft.gpg_verify(PGP / "short.gpg", PGP / "short.sig", PGP / "data.txt")

    def test_U_only_https_is_fetched(self):
        with self.assertRaises(SystemExit) as c:
            vft.fetch("http://example.invalid/x", self.tmp / "x")
        self.assertIn("non-HTTPS", str(c.exception.code))


if __name__ == "__main__":
    unittest.main()
