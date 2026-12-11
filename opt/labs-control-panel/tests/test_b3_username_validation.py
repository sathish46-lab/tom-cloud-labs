"""
Tests for B3 registration hardening: a username must never be purely numeric,
because it could be confused with another account's numeric `user_id`.

Covers the Python validator (src/config.py) and, by mirror, the PHP rule
(`ctype_digit` rejection in signup.php / finish-signup.php).

Run inside the Dev_lab container:
  docker exec -e PYTHONPATH=/opt/labs-control-panel \
    -w /opt/labs-control-panel Dev_lab \
    python3 tests/test_b3_username_validation.py
"""

import sys
import unittest

sys.path.insert(0, "/opt/labs-control-panel")

from src.config import validate_username


class UsernameValidationTest(unittest.TestCase):
    def test_purely_numeric_rejected(self):
        for value in ("1001", "0", "990001", "1234567890"):
            with self.assertRaises(ValueError, msg=value):
                validate_username(value)

    def test_letters_allowed(self):
        self.assertEqual(validate_username("user1001"), "user1001")
        self.assertEqual(validate_username("user_1001"), "user_1001")

    def test_mixed_token_allowed(self):
        # Not purely numeric, so it cannot alias a numeric user_id.
        self.assertEqual(validate_username("100_1"), "100_1")
        self.assertEqual(validate_username("123abc"), "123abc")
        self.assertEqual(validate_username("1001_"), "1001_")

    def test_invalid_tokens_rejected(self):
        for value in ("", " 1001 ", "10 01", "1001/", "١٠٠١"):
            with self.assertRaises(ValueError, msg=value):
                validate_username(value)


if __name__ == "__main__":
    unittest.main(verbosity=2)
