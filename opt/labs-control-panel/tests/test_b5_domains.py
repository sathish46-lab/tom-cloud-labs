"""
B5: domains P0 — zone validation, global uniqueness, subdomain takeover,
delete unassignment, and custom-domain DNS acceptance/refusal.

Runs against a throwaway local mongod (like the B2 tests). The access-control
checks (zone validation, unique index, takeover, limit) run for real against
the throwaway DB. Only `get_current_user` is patched (auth extraction, the
same pattern as the other fix tests), plus `_server_ip`/`_resolve_a` for the
DNS acceptance/refusal tests (external DNS is not deterministic in a test
container; those are infrastructure stubs, not access-control mocks).

Run inside the Dev_lab container:
  docker exec -w /opt/labs-control-panel Dev_lab \
    python3 tests/test_b5_domains.py
"""

import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, "/opt/labs-control-panel")

from pymongo import MongoClient

import src.mcp.tools.domains as domains
from src.mcp.tools.domain_validator import validate_add_domain, RESERVED_NAMES
from tests.mongo_guard import assert_local_mongo, mongo_host

LABSCTL_MONGO_URI_ENV = "MCP_MONGO_URI"
HOST = "127.0.0.1"
ZONE = "example.one"
SERVER_IP = "1.2.3.4"


def _free_port():
    s = socket.socket()
    s.bind((HOST, 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _make_user(user_id, username, email, role="user"):
    return {
        "user_id": user_id,
        "username": username,
        "email": email,
        "client_id": "c",
        "scopes": ["labs:*"],
        "role": role,
    }


class DomainsB5Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="domains_b5_")
        cls.dbpath = cls.dir + "/db"
        os.makedirs(cls.dbpath)
        cls.port = _free_port()
        cls.uri = f"mongodb://{HOST}:{cls.port}"
        print(f"DB host: {mongo_host(cls.uri)}")
        assert_local_mongo(cls.uri)
        subprocess.run(
            [
                "mongod", "--dbpath", cls.dbpath, "--port", str(cls.port),
                "--bind_ip", "127.0.0.1", "--nounixsocket", "--fork",
                "--logpath", cls.dir + "/mongod.log",
            ],
            check=True, capture_output=True, text=True,
        )
        cls.client = MongoClient(cls.uri, serverSelectionTimeoutMS=6000)
        for _ in range(50):
            try:
                cls.client.admin.command("ping")
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("mongod did not start")
        # Route get_db() (Config.mongo_uri reads MCP_MONGO_URI) to the throwaway.
        os.environ[LABSCTL_MONGO_URI_ENV] = cls.uri
        cls.db = cls.client["tom_labs_db"]
        cls._reset()

    @classmethod
    def _reset(cls):
        cls.db.users.delete_many({})
        cls.db.domains.delete_many({})
        cls.db.platform_zones.delete_many({})
        cls.db.machine_labs.delete_many({})
        cls.db.orgs.delete_many({})
        # Active platform zone.
        cls.db.platform_zones.insert_one({
            "name": ZONE, "install_active": True,
        })
        # Users.
        cls.db.users.insert_many([
            {"user_id": "u1", "username": "alice", "email": "alice@example.com", "role": "user"},
            {"user_id": "u2", "username": "bob", "email": "bob@example.com", "role": "user"},
            {"user_id": "uv", "username": "victim", "email": "victim@example.com", "role": "user"},
        ])
        # Global unique index (enforced by operator via the migration script).
        cls.db.domains.create_index(
            [("domain", 1)], unique=True, name="domains.domain_unique",
        )

    def setUp(self):
        self._reset()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.close()
        except Exception:
            pass
        try:
            subprocess.run(
                ["mongod", "--dbpath", cls.dbpath, "--shutdown"],
                capture_output=True, text=True, timeout=30,
            )
        except Exception:
            pass
        import shutil
        shutil.rmtree(cls.dir, ignore_errors=True)

    # ---- helpers ----

    def _ctx(self, user):
        return _make_user(user, user, f"{user}@example.com")

    def _add_raw(self, domain, zone=None):
        """Caller must already have patched get_current_user."""
        return asyncio.run(domains.add_domain(domain, None, zone=zone))

    def _add(self, user, domain, zone=None):
        with patch(
            "src.mcp.tools.domains.get_current_user",
            return_value=self._ctx(user),
        ):
            return self._add_raw(domain, zone=zone)

    def _delete(self, user, domain):
        with patch(
            "src.mcp.tools.domains.get_current_user",
            return_value=self._ctx(user),
        ):
            return asyncio.run(domains.delete_domain(domain, None))

    # ---- item 1: zone validation ----

    def test_fake_zone_refused(self):
        res = self._add("u1", f"myapp.{ZONE}", zone="nope.zone")
        self.assertFalse(res.get("success"), res)
        self.assertEqual(res.get("reason"), f"Zone 'nope.zone' is not operated by this install", res)

    def test_zone_must_be_single_label_subdomain(self):
        res = self._add("u1", f"a.b.{ZONE}", zone=ZONE)
        self.assertFalse(res.get("success"), res)
        self.assertIn("single DNS label", res.get("reason", ""), res)

        # bare zone name (empty prefix) is refused too
        res = self._add("u1", ZONE, zone=ZONE)
        self.assertFalse(res.get("success"), res)

    def test_valid_zone_accepted(self):
        res = self._add("u1", f"myapp.{ZONE}", zone=ZONE)
        self.assertTrue(res.get("registered"), res)
        self.assertEqual(res.get("zone"), ZONE)
        self.assertTrue(res.get("verified"))
        # re-adding the same domain → already registered (unique index)
        res2 = self._add("u1", f"myapp.{ZONE}", zone=ZONE)
        self.assertFalse(res2.get("success"), res2)
        self.assertIn("already registered", res2.get("reason", ""), res2)

    # ---- item 2: global uniqueness + identical refusal ----

    def test_other_user_domain_identical_refusal(self):
        # alice registers a zone domain; bob tries the same domain.
        self._add("u1", f"shared.{ZONE}", zone=ZONE)
        res = self._add("u2", f"shared.{ZONE}", zone=ZONE)
        self.assertFalse(res.get("success"), res)
        # identical message, no hint about the other owner
        self.assertEqual(res.get("reason"), f"Domain 'shared.{ZONE}' is already registered", res)

    def test_unique_index_concurrent_adds(self):
        fresh = f"race.{ZONE}"
        results = {}

        def adder():
            try:
                r = self._add_raw(fresh, zone=ZONE)
                # add_domain success has no "success" key (registered=True);
                # refusal has success=False.
                ok = r.get("registered") is True or r.get("success") is True
                results[threading.current_thread().name] = "ok" if ok else "refused"
            except Exception as e:  # pragma: no cover - defensive
                results[threading.current_thread().name] = f"EXC {e!r}"

        # Same user for both threads; the unique index (global, not per-user)
        # guarantees exactly one insert wins. Patch once outside the threads.
        user = self._ctx("u1")
        with patch(
            "src.mcp.tools.domains.get_current_user", return_value=user,
        ):
            t1 = threading.Thread(target=adder, name="t1")
            t2 = threading.Thread(target=adder, name="t2")
            t1.start(); t2.start()
            t1.join(); t2.join()

        oks = [v for v in results.values() if v == "ok"]
        refused = [v for v in results.values() if v == "refused"]
        self.assertEqual(len(oks), 1, f"exactly one should win: {results}")
        self.assertEqual(len(refused), 1, f"the other must be refused: {results}")

    # ---- item 3: subdomain takeover ----

    def test_subdomain_of_others_custom_domain_refused(self):
        # victim owns custom domain victim.com (zone=None), seeded directly.
        self.db.domains.insert_one({
            "domain": "victim.com", "user_id": "uv", "email": "victim@example.com",
            "zone": None, "org": None, "verified": True, "in_use": False,
        })
        with patch("src.mcp.tools.domains._server_ip", return_value=SERVER_IP), \
             patch("src.mcp.tools.domains._resolve_a", return_value=SERVER_IP):
            res = self._add("u1", "sub.victim.com")
        self.assertFalse(res.get("success"), res)
        self.assertIn("take over", res.get("reason", ""), res)

    def test_parent_of_others_custom_domain_refused(self):
        # victim owns custom domain sub.victim.com; alice tries victim.com.
        self.db.domains.insert_one({
            "domain": "sub.victim.com", "user_id": "uv", "email": "victim@example.com",
            "zone": None, "org": None, "verified": True, "in_use": False,
        })
        with patch("src.mcp.tools.domains._server_ip", return_value=SERVER_IP), \
             patch("src.mcp.tools.domains._resolve_a", return_value=SERVER_IP):
            res = self._add("u1", "victim.com")
        self.assertFalse(res.get("success"), res)
        self.assertIn("take over", res.get("reason", ""), res)

    def test_owner_can_register_subdomain_of_own_custom_domain(self):
        # alice owns victim.com; registering sub.victim.com is allowed.
        self.db.domains.insert_one({
            "domain": "victim.com", "user_id": "u1", "email": "alice@example.com",
            "zone": None, "org": None, "verified": True, "in_use": False,
        })
        with patch("src.mcp.tools.domains._server_ip", return_value=SERVER_IP), \
             patch("src.mcp.tools.domains._resolve_a", return_value=SERVER_IP):
            res = self._add("u1", "sub.victim.com")
        self.assertTrue(res.get("registered"), res)

    # ---- item 4: custom-domain DNS acceptance/refusal ----

    def test_custom_domain_pointing_at_platform_ip_accepted(self):
        with patch("src.mcp.tools.domains._server_ip", return_value=SERVER_IP), \
             patch("src.mcp.tools.domains._resolve_a", return_value=SERVER_IP):
            res = self._add("u1", "good.example.com")
        self.assertTrue(res.get("registered"), res)
        self.assertFalse(res.get("verified"))
        self.assertIsNone(res.get("zone"))

    def test_custom_domain_not_pointing_at_platform_ip_refused(self):
        with patch("src.mcp.tools.domains._server_ip", return_value=SERVER_IP), \
             patch("src.mcp.tools.domains._resolve_a", return_value="5.6.7.8"):
            res = self._add("u1", "bad.example.com")
        self.assertFalse(res.get("success"), res)
        self.assertIn("does not point at platform IP", res.get("reason", ""), res)

    # ---- item 5: delete clears both lab fields ----

    def test_delete_clears_domains_and_routing_saved(self):
        # alice registers a zone domain and attaches it to two labs.
        self._add("u1", f"attach.{ZONE}", zone=ZONE)
        self.db.machine_labs.insert_many([
            {
                "instance_hash": "h1", "user_id": "u1", "username": "alice",
                "lab_name": "lab-one", "status": "running",
                "domains": [f"attach.{ZONE}"], "routing_saved": [f"attach.{ZONE}"],
            },
            {
                "instance_hash": "h2", "user_id": "u1", "username": "alice",
                "lab_name": "lab-two", "status": "running",
                "domains": [f"attach.{ZONE}"], "routing_saved": [f"attach.{ZONE}"],
            },
        ])
        res = self._delete("u1", f"attach.{ZONE}")
        self.assertTrue(res.get("deleted"), res)
        self.assertEqual(res.get("in_saved_routing"), ["lab-one", "lab-two"])

        # domain gone from inventory
        self.assertIsNone(self.db.domains.find_one({"domain": f"attach.{ZONE}"}))
        # both labs unassigned in BOTH fields
        for h in ("h1", "h2"):
            lab = self.db.machine_labs.find_one({"instance_hash": h})
            self.assertNotIn(f"attach.{ZONE}", lab.get("domains", []), lab)
            self.assertNotIn(f"attach.{ZONE}", lab.get("routing_saved", []), lab)

    # ---- connect_info ----

    def test_connect_info_returns_platform_ip_and_zones(self):
        with patch("src.mcp.tools.domains._server_ip", return_value=SERVER_IP):
            res = asyncio.run(domains.connect_info(None))
        self.assertEqual(res.get("ingress", {}).get("ipv4"), [SERVER_IP])
        self.assertIn(ZONE, res.get("platform_zones", []))

    # ---- item 4a: custom-path refusals (platform zones, lab zone, code domain,
    # ---- lab-hostname pattern, reserved names) ----

    def test_reserved_name_refused(self):
        for reserved in ("admin", "mail", "api"):
            with self.subTest(reserved=reserved):
                res = self._add("u1", f"{reserved}.example.com")
                self.assertFalse(res.get("success"), res)
                self.assertIn("reserved", res.get("reason", ""), res)

    def test_platform_zone_as_custom_domain_refused(self):
        # same name under the active platform zone, but WITHOUT zone= → custom,
        # which is refused because it sits under a platform zone.
        res = self._add("u1", f"anything.{ZONE}")
        self.assertFalse(res.get("success"), res)
        self.assertIn("under platform zone", res.get("reason", ""), res)

    def test_lab_hostname_pattern_refused(self):
        # not under any platform zone, so the lab-hostname check is reached
        fake_hash = "a" * 32
        with patch("src.mcp.tools.domains._server_ip", return_value=SERVER_IP), \
             patch("src.mcp.tools.domains._resolve_a", return_value=SERVER_IP):
            res = self._add("u1", f"{fake_hash}.notaplatform.com")
        self.assertFalse(res.get("success"), res)
        self.assertIn("reserved lab hostname", res.get("reason", ""), res)

    def test_wildcard_refused(self):
        res = self._add("u1", "*.example.com")
        self.assertFalse(res.get("success"), res)
        self.assertIn("wildcard", res.get("reason", ""), res)

    def test_ip_literal_refused(self):
        res = self._add("u1", "1.2.3.4")
        self.assertFalse(res.get("success"), res)
        self.assertIn("IP literals", res.get("reason", ""), res)

    def test_normalization_lowercase_and_trailing_dot(self):
        with patch("src.mcp.tools.domains._server_ip", return_value=SERVER_IP), \
             patch("src.mcp.tools.domains._resolve_a", return_value=SERVER_IP):
            res = self._add("u1", "MySite.Example.COM.")
        self.assertTrue(res.get("registered"), res)
        self.assertEqual(res.get("domain"), "mysite.example.com")

    def test_normalization_before_uniqueness(self):
        with patch("src.mcp.tools.domains._server_ip", return_value=SERVER_IP), \
             patch("src.mcp.tools.domains._resolve_a", return_value=SERVER_IP):
            r1 = self._add("u1", "Foo.Bar.COM")
            self.assertTrue(r1.get("registered"), r1)
            r2 = self._add("u1", "foo.bar.com")
        self.assertFalse(r2.get("success"), r2)
        self.assertIn("already registered", r2.get("reason", ""), r2)

    # ---- item 4c/d: validate_add_domain unit rules (direct, stubbed db) ----

    def _validate_direct(self, domain, zone=None, lab_zone=None, code_domain=None,
                         resolved=SERVER_IP):
        from unittest.mock import MagicMock
        db = MagicMock()
        db.platform_zones.find_one.return_value = None
        db.domains.find.return_value = []

        async def _ra(d):
            return resolved

        return asyncio.run(domains.validate_add_domain(
            domain, zone, db, "u1", SERVER_IP,
            ["example.one"], lab_zone, code_domain, RESERVED_NAMES, resolve_a=_ra,
        ))

    def test_unit_lab_zone_refused(self):
        _, err = self._validate_direct("foo.labzone.shop", lab_zone="labzone.shop")
        self.assertIsNotNone(err)
        self.assertIn("lab zone", err)

    def test_unit_code_domain_refused(self):
        _, err = self._validate_direct("foo.codedomain.shop", code_domain="codedomain.shop")
        self.assertIsNotNone(err)
        self.assertIn("code domain", err)

    def test_unit_zone_valid_accepted(self):
        from unittest.mock import MagicMock
        db = MagicMock()
        db.platform_zones.find_one.return_value = {"name": ZONE, "install_active": True}
        db.domains.find.return_value = []
        async def _ra(d):
            return None
        dom, err = asyncio.run(domains.validate_add_domain(
            f"myapp.{ZONE}", ZONE, db, "u1", SERVER_IP,
            ["example.one"], None, None, RESERVED_NAMES, resolve_a=_ra,
        ))
        self.assertIsNone(err, err)
        self.assertEqual(dom, f"myapp.{ZONE}")

    def test_unit_reserved_first_label_refused(self):
        from unittest.mock import MagicMock
        db = MagicMock()
        db.platform_zones.find_one.return_value = None
        db.domains.find.return_value = []
        async def _ra(d):
            return SERVER_IP
        _, err = asyncio.run(domains.validate_add_domain(
            "admin.example.com", None, db, "u1", SERVER_IP,
            [], None, None, RESERVED_NAMES, resolve_a=_ra,
        ))
        self.assertIsNotNone(err)
        self.assertIn("reserved", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
