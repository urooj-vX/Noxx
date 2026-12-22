"""Noxx reproducer for rbarrois/python-semanticversion#161 (operator-written, pinned and immutable).

https://github.com/rbarrois/python-semanticversion/issues/161
`Version()` and `validate()` accept non-ASCII digits such as '1.2.\u0663'. SemVer 2.0.0 numeric identifiers
are ASCII digits only.
"""
import unittest

from semantic_version import Version, validate


class Issue161NonAsciiDigits(unittest.TestCase):
    SAMPLES = ("1.2.\u0663", "\uff11.2.3", "1.2.3\u0663", "\u0661.\u0662.\u0663")

    def test_version_rejects_non_ascii_digits(self):
        for s in self.SAMPLES:
            with self.subTest(version=s):
                with self.assertRaises(ValueError):
                    Version(s)

    def test_validate_rejects_non_ascii_digits(self):
        for s in self.SAMPLES:
            with self.subTest(version=s):
                self.assertFalse(validate(s))

    def test_ascii_versions_still_accepted(self):
        self.assertEqual(str(Version("1.2.3-rc.1+build.5")), "1.2.3-rc.1+build.5")
        self.assertTrue(validate("10.20.30"))


if __name__ == "__main__":
    unittest.main()
