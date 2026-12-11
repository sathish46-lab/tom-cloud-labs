"""
Tests for the read-only identity audit (scripts/audit_usernames.py).

Only the pure functions are exercised (no DB, no credentials):
  * find_suspects  — numeric usernames and username/id/email confusions
  * find_duplicates — duplicate user_id, case-folded email, duplicate username
  * unique_index_field — detects a unique index on a field

Run inside the Dev_lab container:
  docker exec -e PYTHONPATH=/opt/labs-control-panel \
    -w /opt/labs-control-panel Dev_lab \
    python3 tests/test_b3_audit_usernames.py
"""

import sys
import unittest

sys.path.insert(0, "/opt/labs-control-panel")
sys.path.insert(0, "/opt/labs-control-panel/scripts")

import audit_usernames


class FindSuspectsTest(unittest.TestCase):
    def test_flags_numeric_and_collision(self):
        users = [
            {"user_id": 1001, "email": "victim@example.com", "username": "victim"},
            {"user_id": 1002, "email": "attacker@example.com", "username": "1001"},
            {"user_id": 1003, "email": "other@example.com", "username": "other"},
        ]
        flagged = {s[0] for s in audit_usernames.find_suspects(users)}
        self.assertEqual(flagged, {"1001"})

    def test_flags_email_collision(self):
        users = [
            {"user_id": 1, "email": "x@example.com", "username": "a@example.com"},
            {"user_id": 2, "email": "a@example.com", "username": "b"},
        ]
        flagged = {s[0] for s in audit_usernames.find_suspects(users)}
        self.assertEqual(flagged, {"a@example.com"})

    def test_clean(self):
        users = [
            {"user_id": 1, "email": "a@example.com", "username": "alice"},
            {"user_id": 2, "email": "b@example.com", "username": "bob"},
        ]
        self.assertEqual(audit_usernames.find_suspects(users), [])


class FindDuplicatesTest(unittest.TestCase):
    def test_duplicate_user_id(self):
        users = [
            {"user_id": 990001, "email": "d1@example.com", "username": "d1"},
            {"user_id": 990001, "email": "d2@example.com", "username": "d2"},
            {"user_id": 1, "email": "a@example.com", "username": "a"},
        ]
        dups = audit_usernames.find_duplicates(users)
        self.assertEqual(list(dups["user_id"]), ["990001"])
        self.assertEqual(len(dups["user_id"]["990001"]), 2)

    def test_duplicate_email_is_case_folded(self):
        users = [
            {"user_id": 1, "email": "Same@Example.com", "username": "one"},
            {"user_id": 2, "email": "same@example.COM", "username": "two"},
        ]
        dups = audit_usernames.find_duplicates(users)
        self.assertEqual(list(dups["email"]), ["same@example.com"])
        self.assertEqual(len(dups["email"]["same@example.com"]), 2)

    def test_duplicate_username(self):
        users = [
            {"user_id": 1, "email": "a@example.com", "username": "fixtest"},
            {"user_id": 2, "email": "b@example.com", "username": "fixtest"},
        ]
        dups = audit_usernames.find_duplicates(users)
        self.assertEqual(list(dups["username"]), ["fixtest"])
        self.assertEqual(len(dups["username"]["fixtest"]), 2)

    def test_no_duplicates(self):
        users = [
            {"user_id": 1, "email": "a@example.com", "username": "a"},
            {"user_id": 2, "email": "b@example.com", "username": "b"},
        ]
        dups = audit_usernames.find_duplicates(users)
        self.assertEqual(dups, {"user_id": {}, "email": {}, "username": {}})


class UniqueIndexFieldTest(unittest.TestCase):
    def test_detects_unique_single_field_index(self):
        info = {
            "_id_": {"key": [("_id", 1)], "unique": True},
            "email_1": {"key": [("email", 1)], "unique": True},
            "user_id_1": {"key": [("user_id", 1)]},  # not unique
        }
        self.assertEqual(audit_usernames.unique_index_field(info, "email"), "email_1")
        self.assertIsNone(audit_usernames.unique_index_field(info, "user_id"))

    def test_detects_unique_compound_index(self):
        info = {"email_unique": {"key": [("email", 1), ("state", 1)], "unique": True}}
        self.assertEqual(audit_usernames.unique_index_field(info, "email"), "email_unique")

    def test_none_when_no_index(self):
        self.assertIsNone(audit_usernames.unique_index_field({}, "user_id"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
