"""
Tests for B3: numeric usernames must not alias another account.

A user whose *username* is "1001" must NOT see the resources of the real
user whose *user_id* is 1001. Ownership identifiers are derived by
OwnershipResolver.user_identifiers, which uses identity keys only
(user_id, email, and legacy 24-hex _id) and never folds `username` in.

Run inside the Dev_lab container:
  docker exec -e PYTHONPATH=/opt/labs-control-panel \
    -w /opt/labs-control-panel Dev_lab \
    python3 tests/test_b3_numeric_username_isolation.py
"""

import sys
import unittest

sys.path.insert(0, "/opt/labs-control-panel")
sys.path.insert(0, "/opt/labs-control-panel/scripts")

from src.mcp.ownership import OwnershipResolver, OwnershipError
from src.mcp.policy import get_ownership_ids


# ── Minimal in-memory Mongo (only the operators these queries use) ──

class FakeCollection:
    def __init__(self, docs):
        self.docs = list(docs)

    @staticmethod
    def _field(val, cond):
        if isinstance(cond, dict):
            for op, arg in cond.items():
                if op == "$in":
                    if not any(val == a for a in arg):
                        return False
                elif op == "$ne":
                    if val == arg:
                        return False
                else:
                    raise NotImplementedError(op)
            return True
        return val == cond

    def _match(self, doc, query):
        if not query:
            return True
        for key, cond in query.items():
            if key == "$and":
                if not all(self._match(doc, q) for q in cond):
                    return False
            elif key == "$or":
                if not any(self._match(doc, q) for q in cond):
                    return False
            elif not self._field(doc.get(key), cond):
                return False
        return True

    def find(self, query=None, projection=None):
        return [d for d in self.docs if self._match(d, query)]

    def find_one(self, query=None, projection=None):
        for d in self.docs:
            if self._match(d, query):
                return d
        return None


class FakeDB:
    def __init__(self, data):
        for name, docs in data.items():
            setattr(self, name, FakeCollection(docs))


class FakeClient:
    def __init__(self, db):
        self._db = db

    def __getitem__(self, name):
        return self._db


VICTIM = {"user_id": 1001, "email": "victim@example.com", "username": "victim",
          "_id": "111111111111111111111111"}
ATTACKER = {"user_id": 1002, "email": "attacker@example.com", "username": "1001",
            "_id": "222222222222222222222222"}

VICTIM_HASH = "a" * 32
ATTACKER_HASH = "b" * 32
VICTIM_LEGACY_HASH = "c" * 32


class NumericUsernameIsolationTest(unittest.TestCase):
    def setUp(self):
        data = {
            "machine_labs": [
                {"instance_hash": VICTIM_HASH, "user_id": 1001, "lab_name": "essentials"},
                {"instance_hash": ATTACKER_HASH, "user_id": 1002, "lab_name": "essentials"},
                # legacy doc keyed by the user's 24-hex _id
                {"instance_hash": VICTIM_LEGACY_HASH, "user_id": VICTIM["_id"], "lab_name": "old"},
            ],
            "domains": [
                {"domain": "victim.com", "user_id": 1001},
                {"domain": "attacker.com", "user_id": 1002},
                {"domain": "legacy-victim.com", "user_id": VICTIM["_id"]},
            ],
            "devices": [
                {"device_id": "v-dev", "user_id": 1001, "email": "victim@example.com", "status": "active"},
                {"device_id": "a-dev", "user_id": 1002, "email": "attacker@example.com", "status": "active"},
                {"device_id": "v-legacy", "user_id": VICTIM["_id"], "status": "active"},
            ],
            "users": [VICTIM, ATTACKER],
        }
        self.db = FakeDB(data)
        self.resolver = OwnershipResolver(mongo_client=FakeClient(self.db))

    # ── identifiers ──
    def test_identifiers_exclude_numeric_username(self):
        ids = self.resolver.user_identifiers(ATTACKER)
        self.assertIn(1002, ids)
        self.assertIn("attacker@example.com", ids)
        self.assertIn(ATTACKER["_id"], ids)
        self.assertNotIn(1001, ids)
        self.assertNotIn("1001", ids)                 # the dangerous coercion
        self.assertNotIn("victim@example.com", ids)
        self.assertNotIn(VICTIM["_id"], ids)

    def test_old_fold_would_have_leaked(self):
        # Documents the vulnerability the fix closes: folding username via
        # int() turned "1001" into the victim's numeric user_id.
        old = []
        for v in (ATTACKER["user_id"], str(ATTACKER["user_id"]), ATTACKER["email"],
                  ATTACKER["_id"], ATTACKER["username"]):
            old.append(v)
            try:
                old.append(int(v))
            except (TypeError, ValueError):
                pass
        self.assertIn(1001, old)                                   # old behaviour leaks
        self.assertNotIn(1001, self.resolver.user_identifiers(ATTACKER))

    def test_policy_mirror_matches_resolver(self):
        self.assertEqual(
            set(get_ownership_ids(ATTACKER)),
            set(self.resolver.user_identifiers(ATTACKER)),
        )

    # ── labs ──
    def test_labs_isolated(self):
        hashes = {l["instance_hash"] for l in self.resolver.list_user_labs(ATTACKER)}
        self.assertEqual(hashes, {ATTACKER_HASH})
        self.assertIsNone(self.resolver.get_lab_info(ATTACKER, VICTIM_HASH))
        self.assertIsNone(self.resolver.get_lab_info(ATTACKER, VICTIM_LEGACY_HASH))
        with self.assertRaises(OwnershipError):
            self.resolver.resolve_lab(ATTACKER, instance_hash=VICTIM_HASH)

    def test_victim_still_sees_own_and_legacy_labs(self):
        hashes = {l["instance_hash"] for l in self.resolver.list_user_labs(VICTIM)}
        self.assertIn(VICTIM_HASH, hashes)
        self.assertIn(VICTIM_LEGACY_HASH, hashes)
        self.assertIsNotNone(self.resolver.get_lab_info(VICTIM, VICTIM_HASH))

    # ── domains ──
    def test_domains_isolated(self):
        ids = self.resolver.user_identifiers(ATTACKER)
        rows = self.db.domains.find({"user_id": {"$in": ids}})
        self.assertEqual({r["domain"] for r in rows}, {"attacker.com"})

    def test_victim_sees_own_and_legacy_domains(self):
        ids = self.resolver.user_identifiers(VICTIM)
        rows = self.db.domains.find({"user_id": {"$in": ids}})
        self.assertEqual({r["domain"] for r in rows}, {"victim.com", "legacy-victim.com"})

    # ── devices (same query shape as networks._my_devices) ──
    def _my_devices(self, user):
        ids = self.resolver.user_identifiers(user)
        return self.db.devices.find({"$and": [
            {"$or": [{"email": user.get("email")}, {"user_id": {"$in": ids}}]},
            {"status": {"$ne": "deleted"}},
        ]})

    def test_devices_isolated(self):
        self.assertEqual({d["device_id"] for d in self._my_devices(ATTACKER)}, {"a-dev"})

    def test_victim_sees_own_and_legacy_devices(self):
        self.assertEqual(
            {d["device_id"] for d in self._my_devices(VICTIM)},
            {"v-dev", "v-legacy"},
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
