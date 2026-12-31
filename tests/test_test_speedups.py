"""The cheap password hashing of the test suite must never hide a weak production setting."""

from __future__ import annotations

import unittest

from conftest import REAL_HASH_DEFAULTS

from db import hash_password, verify_password


class RealPasswordHashingTests(unittest.TestCase):
    def test_production_default_is_200_000_iterations(self) -> None:
        self.assertEqual(REAL_HASH_DEFAULTS, (None, 200_000))

    def test_hash_with_the_production_setting_verifies(self) -> None:
        stored = hash_password("correct horse", iterations=REAL_HASH_DEFAULTS[1])
        self.assertTrue(stored.startswith("pbkdf2_sha256$200000$"))
        self.assertTrue(verify_password("correct horse", stored))
        self.assertFalse(verify_password("wrong horse", stored))
