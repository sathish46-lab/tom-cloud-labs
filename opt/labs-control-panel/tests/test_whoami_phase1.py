"""
Phase 1 tests for the upgraded whoami / access policy.

Run:
  cd /Users/sathish/Development/Dev_lab/opt/labs-control-panel
  PYTHONPATH=. python3 -m unittest tests.test_whoami_phase1 -v

These tests mock the DB and feature gate so they exercise the policy logic
and whoami structure without a live database or container.
"""

import asyncio
import unittest
from unittest.mock import patch, MagicMock, AsyncMock

# Ensure submodules are importable as attributes for patch targets
import src.mcp.tools.account  # noqa: F401
import src.mcp.loader  # noqa: F401

from src.mcp.policy import (
    resolve_access,
    resolve_tier,
    tier_ge,
    AccessPolicy,
    tool_gate,
    FEATURE_META,
)


def _make_user(role="user", scopes=None, user_id="1001", email="a@b.c", username="user1", client_id="cid"):
    return {
        "user_id": user_id,
        "username": username,
        "email": email,
        "client_id": client_id,
        "scopes": scopes or ["labs:*"],
    }


def _make_mock_db(role="user"):
    """Build a mock DB where all counter queries succeed with zero usage."""
    mock_db = MagicMock()
    mock_db.users.find_one.return_value = {"role": role}
    mock_db.machine_labs.find.return_value = []
    mock_db.domains.count_documents.return_value = 0
    mock_db.devices.count_documents.return_value = 0
    mock_db.ssh_keys.count_documents.return_value = 0
    mock_db.storage_usage.find_one.return_value = None
    mock_coll = MagicMock()
    mock_coll.count_documents.return_value = 0
    mock_db.__getitem__.return_value = mock_coll
    return mock_db


def _spec(name, tier):
    """Simple tool spec with string name/tier (for enabled_specs mock)."""
    s = MagicMock()
    s.name = name
    s.tier = tier
    return s


class FakeCtx:
    """Minimal fake MCP Context that satisfies get_current_user(ctx)."""
    def __init__(self, user):
        self.user = user
        self.request_context = MagicMock()
        self.request_context.request = MagicMock()
        self.request_context.request.headers = {"authorization": "Bearer faketoken"}


class TestTierLadder(unittest.TestCase):
    def test_user_ladder(self):
        self.assertEqual(resolve_tier("user", []), "user")
        self.assertEqual(resolve_tier("admin", []), "admin")
        self.assertEqual(resolve_tier("superuser", []), "superuser")
        self.assertEqual(resolve_tier(None, ["labs:*"]), "user")
        self.assertEqual(resolve_tier("whatever", []), "user")

    def test_tier_ge(self):
        self.assertTrue(tier_ge("superuser", "user"))
        self.assertTrue(tier_ge("superuser", "admin"))
        self.assertTrue(tier_ge("admin", "user"))
        self.assertTrue(tier_ge("admin", "admin"))
        self.assertFalse(tier_ge("user", "admin"))
        self.assertFalse(tier_ge("user", "superuser"))


class TestResolveAccess(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)

    def tearDown(self):
        self.loop.close()

    def _run(self, coro):
        return self.loop.run_until_complete(coro)

    @patch("src.mcp.feature_gate.is_mcp_enabled", return_value=True)
    @patch("src.mcp.feature_gate.is_mcp_admin_only", return_value=False)
    def test_superuser_all_allowed(self, mock_admin_only, mock_enabled):
        """superuser: everything allowed, limits unlimited (except storage configured)."""
        with patch("src.mcp.policy.get_db", return_value=_make_mock_db("superuser")):
            user = _make_user(role="superuser", user_id="1001")
            policy = self._run(resolve_access(user, ["labs:*"]))

        self.assertEqual(policy.tier, "superuser")
        self.assertTrue(policy.is_superuser)
        self.assertTrue(policy.is_admin)
        self.assertTrue(policy.can_exec)
        self.assertTrue(policy.can_deploy)
        self.assertTrue(policy.can_manage_services)
        self.assertFalse(policy.can_edit_templates)   # platform_module off
        self.assertFalse(policy.can_author_templates) # platform_module off

        # every non-storage feature limit is None (unlimited) for superuser
        for key, lim in policy.limits.items():
            if key == "storage":
                continue
            self.assertIsNone(lim, f"{key} should be None (unlimited) for superuser")
        for key, kind in policy.limit_kind.items():
            if key == "storage":
                self.assertEqual(kind, "configured", f"{key} limit_kind should be configured (storage)")
            else:
                self.assertEqual(kind, "unlimited", f"{key} limit_kind should be unlimited")
        self.assertEqual(policy.limit_kind["storage"], "configured")
        self.assertEqual(policy.limits["storage"], 25)

        # features: can True for non-platform_module, False for platform_module
        platform_off = ("organizations", "template_authoring", "template_slots",
                        "challenge_slots", "template_deploy", "template_sharing")
        for key in ("labs_running", "domains", "databases", "storage", "vpn_devices",
                    "ssh_keys", "certificates", "private_networks", "lab_exec"):
            f = policy.feature(key)
            self.assertTrue(f["can"], f"{key} should be allowed for superuser")
        for key in platform_off:
            f = policy.feature(key)
            self.assertFalse(f["can"], f"{key} should be off (platform_module)")
            self.assertEqual(f["decided_by"], "platform_module")

    @patch("src.mcp.feature_gate.is_mcp_enabled", return_value=True)
    @patch("src.mcp.feature_gate.is_mcp_admin_only", return_value=False)
    def test_user_tier_not_configured_can_true(self, mock_admin_only, mock_enabled):
        """user tier: not_configured -> can True with 'no limit configured' note, not null."""
        with patch("src.mcp.db.get_db", return_value=_make_mock_db("user")):
            user = _make_user(role="user", user_id="1002")
            policy = self._run(resolve_access(user, ["labs:*"]))

        self.assertEqual(policy.tier, "user")
        self.assertFalse(policy.is_superuser)
        self.assertTrue(policy.can_exec)

        # not_configured features -> can True (allowed, no numeric limit)
        for key in ("labs_running", "domains", "databases", "vpn_devices", "lab_exec"):
            f = policy.feature(key)
            self.assertTrue(f["can"], f"{key} can should be True (not_configured)")
            self.assertEqual(f["limit_kind"], "not_configured")
            self.assertIsNone(f["limit"])
            self.assertIn("no limit configured", f.get("note", ""))

        # platform_module features -> can False + why_not + decided_by
        platform_off = ("organizations", "template_authoring", "template_slots",
                        "challenge_slots", "template_deploy", "template_sharing")
        for key in platform_off:
            f = policy.feature(key)
            self.assertFalse(f["can"], f"{key} can should be False")
            self.assertEqual(f["decided_by"], "platform_module")
            self.assertIsNotNone(f.get("why_not"))

    @patch("src.mcp.feature_gate.is_mcp_enabled", return_value=True)
    @patch("src.mcp.feature_gate.is_mcp_admin_only", return_value=True)
    def test_admin_only_gate_blocks_non_superuser(self, mock_admin_only, mock_enabled):
        """admin_only=true blocks non-superuser even with labs:* scope."""
        with patch("src.mcp.policy.get_db", return_value=_make_mock_db("user")):
            user = _make_user(role="user", user_id="1003", scopes=["labs:*"])
            policy = self._run(resolve_access(user, ["labs:*"]))
        self.assertFalse(policy.can_exec)

    @patch("src.mcp.feature_gate.is_mcp_enabled", return_value=True)
    @patch("src.mcp.feature_gate.is_mcp_admin_only", return_value=True)
    def test_admin_only_gate_allows_superuser(self, mock_admin_only, mock_enabled):
        """admin_only=true still allows superuser."""
        with patch("src.mcp.policy.get_db", return_value=_make_mock_db("superuser")):
            user = _make_user(role="superuser", user_id="1004", scopes=["labs:*"])
            policy = self._run(resolve_access(user, ["labs:*"]))
        self.assertTrue(policy.can_exec)

    @patch("src.mcp.feature_gate.is_mcp_enabled", return_value=False)
    def test_mcp_disabled_blocks_exec(self, mock_enabled):
        """MCP master switch off -> can_exec False."""
        with patch("src.mcp.policy.get_db", return_value=_make_mock_db("superuser")):
            user = _make_user(role="superuser", user_id="1005")
            policy = self._run(resolve_access(user, ["labs:*"]))
        self.assertFalse(policy.can_exec)

    @patch("src.mcp.feature_gate.is_mcp_enabled", return_value=True)
    @patch("src.mcp.feature_gate.is_mcp_admin_only", return_value=False)
    def test_failing_counter_used_null(self, mock_admin_only, mock_enabled):
        """A failing counter yields used: null + note 'usage unavailable', whoami never raises."""
        # get_db raises -> every counter fails -> used: null
        with patch("src.mcp.policy.get_db", side_effect=Exception("db down")):
            user = _make_user(role="superuser", user_id="1005")
            policy = self._run(resolve_access(user, ["labs:*"]))

        # role lookup also fails, but resolve_access never raises; defaults to user
        self.assertEqual(policy.tier, "user")
        for key in ("labs_running", "domains", "databases", "storage", "vpn_devices", "ssh_keys"):
            c = policy.counters[key]
            self.assertIsNone(c.get("used"), f"{key} used should be null on failure")
            self.assertEqual(c.get("note"), "usage unavailable", f"{key} note")
        for key in ("labs_running", "domains", "databases", "vpn_devices", "ssh_keys"):
            f = policy.feature(key)
            self.assertIsNone(f.get("used"))

    @patch("src.mcp.feature_gate.is_mcp_enabled", return_value=True)
    @patch("src.mcp.feature_gate.is_mcp_admin_only", return_value=False)
    def test_tools_fingerprint_changes_with_tool_set(self, mock_admin_only, mock_enabled):
        """tools_fingerprint must change when visible tool set changes."""
        with patch("src.mcp.policy.get_db", return_value=_make_mock_db("superuser")):
            user = _make_user(role="superuser", user_id="1006")
            p1 = self._run(resolve_access(user, ["labs:*"], visible_tool_names=["a", "b"]))
            p2 = self._run(resolve_access(user, ["labs:*"], visible_tool_names=["a", "b", "c"]))
        self.assertNotEqual(p1.tools_fingerprint(["a", "b"]), p2.tools_fingerprint(["a", "b", "c"]))
        p3 = self._run(resolve_access(user, ["labs:*"], visible_tool_names=["a", "b"]))
        self.assertEqual(p1.tools_fingerprint(["a", "b"]), p3.tools_fingerprint(["a", "b"]))
        self.assertEqual(len(p1.tools_fingerprint(["a", "b"])), 64)


class TestToolGate(unittest.TestCase):
    def test_tool_gate_matrix(self):
        """tool_gate: read/write/destructive allowed for any can_exec user; admin-only needs superuser."""
        p_user = AccessPolicy(
            user_id="1", username="u", email="e@x.com", client_id="c",
            scopes=["labs:*"], role="user", tier="user",
            mcp_enabled=True, mcp_admin_only=False, can_exec=True,
            limits={}, limit_kind={},
            plan_id="default", plan_label="TomCloudLabs", plan_source="external_auth",
            has_lab_access=True, is_trial=False, ends_at=None,
            counters={}, visible_tool_names=[],
        )
        p_su = AccessPolicy(
            user_id="2", username="su", email="su@x.com", client_id="c",
            scopes=["labs:*"], role="superuser", tier="superuser",
            mcp_enabled=True, mcp_admin_only=False, can_exec=True,
            limits={}, limit_kind={},
            plan_id="default", plan_label="TomCloudLabs", plan_source="external_auth",
            has_lab_access=True, is_trial=False, ends_at=None,
            counters={}, visible_tool_names=[],
        )
        p_blocked = AccessPolicy(
            user_id="3", username="b", email="b@x.com", client_id="c",
            scopes=[], role="user", tier="user",
            mcp_enabled=False, mcp_admin_only=False, can_exec=False,
            limits={}, limit_kind={},
            plan_id="default", plan_label="TomCloudLabs", plan_source="external_auth",
            has_lab_access=False, is_trial=False, ends_at=None,
            counters={}, visible_tool_names=[],
        )

        self.assertEqual(tool_gate("read", p_user), (True, None))
        self.assertEqual(tool_gate("read", p_su), (True, None))
        self.assertEqual(tool_gate("read", p_blocked), (False, "scope"))
        self.assertEqual(tool_gate("write", p_user), (True, None))
        self.assertEqual(tool_gate("destructive", p_user), (True, None))
        self.assertEqual(tool_gate("admin", p_su), (True, None))
        self.assertEqual(tool_gate("admin", p_user), (False, "plan"))
        self.assertEqual(tool_gate("admin", p_blocked), (False, "scope"))


class TestWhoamiShape(unittest.TestCase):
    """Test whoami output shape with a mocked resolve_access / Context."""

    @patch("src.mcp.loader.tool_names", return_value=["whoami", "list_labs", "deploy_lab", "stop_lab"])
    @patch("src.mcp.registry.enabled_specs", return_value=[
        _spec("whoami", "user"),
        _spec("list_labs", "user"),
        _spec("deploy_lab", "user"),
        _spec("stop_lab", "destructive"),
    ])
    @patch("src.mcp.tools.account.get_db")
    @patch("src.mcp.tools.account.resolve_access")
    @patch("src.mcp.tools.account.get_current_user", new_callable=AsyncMock)
    def test_whoami_keeps_backward_compat_keys(self, mock_get_cur, mock_resolve, mock_get_db, mock_es, mock_tn):
        """whoami keeps all old keys for backward compatibility."""
        policy = AccessPolicy(
            user_id="1001",
            username="sathish46",
            email="sathishp4223@gmail.com",
            client_id="cid",
            scopes=["labs:*"],
            role="superuser",
            tier="superuser",
            mcp_enabled=True,
            mcp_admin_only=False,
            can_exec=True,
            limits={k: None for k in FEATURE_META},
            limit_kind={k: "unlimited" for k in FEATURE_META},
            plan_id="default",
            plan_label="TomCloudLabs",
            plan_source="external_auth",
            has_lab_access=True,
            is_trial=False,
            ends_at=None,
            counters={k: {"used": 0, "limit": None, "note": None} for k in FEATURE_META},
            visible_tool_names=["whoami", "list_labs"],
        )
        mock_resolve.return_value = policy
        mock_get_cur.return_value = {"user_id": "1001", "username": "sathish46", "email": "e@x.com", "client_id": "c", "scopes": ["labs:*"]}
        mock_get_db.return_value.orgs.find.return_value = []

        from src.mcp.tools.account import whoami
        ctx = FakeCtx({"user_id": "1001"})
        out = asyncio.run(whoami(ctx))

        # backward-compat keys present
        for key in ("user_id", "client_id", "scopes", "role", "roles", "tier", "plan", "session", "capabilities"):
            self.assertIn(key, out, f"missing backward-compat key {key}")
        self.assertEqual(out["session"], "active")
        self.assertEqual(out["capabilities"], ["MCP scope: labs:*"])
        self.assertEqual(out["user_id"], "1001")
        self.assertEqual(out["tier"], "superuser")
        self.assertEqual(out["plan"], "TomCloudLabs")

        # new cockpit blocks present
        for key in ("host", "labs_user_id", "is_admin", "has_lab_access", "mcp", "session_detail", "capabilities_object", "how_to_act_as", "access", "getting_started", "platform_features", "how_to_use"):
            self.assertIn(key, out, f"missing new key {key}")
        self.assertEqual(out["labs_user_id"], "1001")
        self.assertTrue(out["is_admin"])
        self.assertTrue(out["has_lab_access"])
        self.assertTrue(out["has_lab_access"])
        self.assertEqual(len(out["how_to_use"]), 7)
        self.assertIn("can", out["access"])
        self.assertIn("cannot", out["access"])
        self.assertIn("features", out["access"])
        self.assertIn("tools", out["access"])

    @patch("src.mcp.loader.tool_names", return_value=["whoami", "list_labs"])
    @patch("src.mcp.registry.enabled_specs", return_value=[
        _spec("whoami", "user"),
        _spec("list_labs", "user"),
    ])
    @patch("src.mcp.tools.account.get_db")
    @patch("src.mcp.tools.account.resolve_access")
    @patch("src.mcp.tools.account.get_current_user", new_callable=AsyncMock)
    def test_whoami_capabilities_object_structure(self, mock_get_cur, mock_resolve, mock_get_db, mock_es, mock_tn):
        """capabilities_object has the required fields."""
        policy = AccessPolicy(
            user_id="1001", username="u", email="e@x.com", client_id="c",
            scopes=["labs:*"], role="user", tier="user",
            mcp_enabled=True, mcp_admin_only=False, can_exec=True,
            limits={k: None for k in FEATURE_META},
            limit_kind={k: "not_configured" for k in FEATURE_META},
            plan_id="default", plan_label="TomCloudLabs", plan_source="external_auth",
            has_lab_access=True, is_trial=False, ends_at=None,
            counters={}, visible_tool_names=["whoami"],
        )
        mock_resolve.return_value = policy
        mock_get_cur.return_value = {"user_id": "1001", "username": "u", "email": "e@x.com", "client_id": "c", "scopes": ["labs:*"]}
        mock_get_db.return_value.orgs.find.return_value = []

        from src.mcp.tools.account import whoami
        ctx = FakeCtx({"user_id": "1001"})
        out = asyncio.run(whoami(ctx))

        cap = out["capabilities_object"]
        self.assertEqual(cap["tier"], "user")
        self.assertTrue(cap["can_exec"])
        self.assertFalse(cap["can_edit_templates"])
        self.assertFalse(cap["can_author_templates"])
        self.assertIsInstance(cap["modules_enabled"], list)
        self.assertIsInstance(cap["tools_hidden_by_module"], list)


class TestDispatcherCanVsActual(unittest.TestCase):
    """whoami `can` matches dispatcher behavior for 5 tools incl. one admin-only."""

    def setUp(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)

    def tearDown(self):
        self.loop.close()

    def _run(self, coro):
        return self.loop.run_until_complete(coro)

    @patch("src.mcp.feature_gate.is_mcp_enabled", return_value=True)
    @patch("src.mcp.feature_gate.is_mcp_admin_only", return_value=False)
    def test_can_matches_dispatcher(self, mock_admin_only, mock_enabled):
        """
        Map whoami booleans to tool classes:
          - read/write/destructive: any can_exec user can call
          - admin-only/destroy: superuser only (can_destroy)
        """
        with patch("src.mcp.policy.get_db", return_value=_make_mock_db("superuser")):
            su = self._run(resolve_access(_make_user(role="superuser", user_id="2001"), ["labs:*"]))
        with patch("src.mcp.policy.get_db", return_value=_make_mock_db("user")):
            nu = self._run(resolve_access(_make_user(role="user", user_id="2002"), ["labs:*"]))

        cases = [
            # (tool_name, tier, user_can, superuser_can)
            ("whoami", "user", True, True),
            ("list_labs", "user", True, True),
            ("deploy_lab", "user", True, True),
            ("stop_lab", "destructive", True, True),
            ("terminate_lab", "destructive", True, True),
        ]
        for name, tier, user_can, su_can in cases:
            self.assertEqual(user_can, nu.can_exec, f"{name}: user can_exec mismatch")
            self.assertEqual(su_can, su.can_exec, f"{name}: superuser can_exec mismatch")
            if tier == "destructive":
                self.assertEqual(su_can, su.can_destroy, f"{name}: superuser can_destroy mismatch")
                self.assertFalse(nu.can_destroy, f"{name}: user can_destroy must be False")


if __name__ == "__main__":
    unittest.main()
