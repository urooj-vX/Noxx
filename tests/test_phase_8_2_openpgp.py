"""Phase 8.2: the stdlib OpenPGP verifier that gates every Tirion download (scripts/openpgp_verify.py).

[U] Real signatures made by GnuPG (tests/data/openpgp, throwaway TEST-ONLY key, no private key stored), plus
byte-level tampering. The verifier must accept exactly a binary signature by a correctly bound signing subkey
of the pinned primary key, and reject everything else.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import openpgp_verify as pgp  # noqa: E402

V = Path(__file__).resolve().parent / "data" / "openpgp"
FPR = (V / "fingerprint.txt").read_text().strip()


class OpenPgpVerifyTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory(prefix="p82pgp-")
        self.addCleanup(self.d.cleanup)
        self.tmp = Path(self.d.name)

    def copy(self, name: str, data: bytes | None = None) -> str:
        p = self.tmp / name
        if data is None:
            shutil.copy(V / name, p)
        else:
            p.write_bytes(data)
        return str(p)

    def verify(self, key="key.gpg", sig="data.txt.sig", data="data.txt", fpr=FPR):
        k = key if key.startswith("/") else str(V / key)
        s = sig if sig.startswith("/") else str(V / sig)
        d = data if data.startswith("/") else str(V / data)
        return pgp.verify(k, s, d, fpr)

    def rejects(self, msg: str, **kw):
        with self.assertRaises(ValueError) as c:
            self.verify(**kw)
        self.assertIn(msg, str(c.exception))

    def test_U_valid_binary_and_armored_signatures_verify(self):
        r = self.verify()
        self.assertEqual((r["primary"], r["hash"], r["rsa_bits"]), (FPR, "sha256", 3072))
        self.assertNotEqual(r["subkey"], FPR)              # made by the signing subkey, not the primary
        r = self.verify(key="key.asc", sig="data.txt.asc")
        self.assertEqual(r["hash"], "sha512")

    def test_U_modified_data_is_rejected(self):
        data = (V / "data.txt").read_bytes()
        for name, tampered in (("flip", bytes([data[0] ^ 1]) + data[1:]), ("append", data + b"\n"),
                               ("truncate", data[:-1]), ("empty", b"")):
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.verify(data=self.copy("d-" + name, tampered))

    def test_U_unpinned_primary_key_is_rejected(self):
        self.rejects("primary fingerprint mismatch", fpr="0" * 40)
        self.rejects("primary fingerprint mismatch", fpr=FPR.lower())   # exact pinned form only

    def test_U_signature_by_another_key_is_rejected(self):
        self.rejects("issuer not a subkey", sig="short.sig")

    def test_U_text_mode_signature_is_rejected(self):
        self.rejects("binary-document signature", sig="data.txt.textmode.sig")

    def test_U_revoked_key_is_rejected(self):
        self.rejects("revocation present", key="key-revoked.gpg")

    def test_U_short_rsa_key_is_rejected(self):
        with self.assertRaises(ValueError) as c:
            pgp.verify(str(V / "short.gpg"), str(V / "short.sig"), str(V / "data.txt"), "0" * 40)
        self.assertIn("short RSA key", str(c.exception))

    def test_U_tampered_signature_value_is_rejected(self):
        sig = bytearray((V / "data.txt.sig").read_bytes())
        sig[-1] ^= 0x01                                    # last byte of the RSA signature MPI
        with self.assertRaises(ValueError) as c:
            self.verify(sig=self.copy("bad.sig", bytes(sig)))
        self.assertIn("RSA signature invalid", str(c.exception))

    def test_U_tampered_subkey_binding_is_rejected(self):
        key = (V / "key.gpg").read_bytes()
        # Corrupt the last byte of the subkey binding signature packet (tag 2, type 0x18) that follows the
        # signing subkey: the primary no longer certifies the subkey.
        out, i, done = bytearray(key), 0, False
        prev = None
        for tag, body in pgp.packets(key):
            start = key.index(body, i)
            end = start + len(body)
            if tag == 2 and prev == 14 and body[1] == 0x18 and not done:
                out[end - 1] ^= 0x01
                done = True
            i, prev = end, tag
        self.assertTrue(done)
        with self.assertRaises(ValueError):
            self.verify(key=self.copy("k.gpg", bytes(out)))

    def test_U_two_signatures_are_rejected(self):
        two = (V / "data.txt.sig").read_bytes() * 2
        self.rejects("one binary-document signature", sig=self.copy("two.sig", two))

    def test_U_malformed_packets_are_rejected(self):
        for name, blob, msg in (("no-header-bit", b"\x00\x01\x02", "bad packet header"),
                                ("truncated", b"\xc2\x10abc", "truncated packet"),
                                ("partial", b"\xc2\xe0abc", "partial lengths"),
                                ("indeterminate", b"\x8b", "indeterminate length")):
            with self.subTest(name):
                with self.assertRaises(ValueError) as c:
                    list(pgp.packets(blob))
                self.assertIn(msg, str(c.exception))
        with self.assertRaises(ValueError):
            pgp.dearmor(b"-----BEGIN PGP SIGNATURE-----\n\n!!!not base64!!!\n-----END PGP SIGNATURE-----\n")


if __name__ == "__main__":
    unittest.main()
