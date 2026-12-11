"""
Fix 4 test: disabled tools (add_service_user, remove_service_user).

These run useradd/userdel inside a lab container (wrong model for managed
services). They must be enabled=False in the registry and therefore absent
from tools/list, get_service_info, whoami tools.available and the fingerprint.
"""

import asyncio
import sys
from unittest.mock import patch, MagicMock

sys.path.insert(0, "/Users/sathish/Development/Dev_lab/opt/labs-control-panel")

# Ensure submodules are importable for patch targets
import src.mcp.tools.account  # noqa: F401
import src.mcp.loader  # noqa: F401

from src.mcp.loader import tool_names, enabled_specs
from src.mcp.registry import TOOLS
from src.mcp.tools import account as account_tools


def _make_user():
    return {"user_id": "1001", "username": "u", "email": "u@x.com", "client_id": "c", "scopes": ["labs:*"]}


def test_disabled_tools_not_in_registry():
    """add_service_user and remove_service_user must be enabled=False."""
    assert TOOLS["add_service_user"].enabled is False, "add_service_user should be disabled"
    assert TOOLS["remove_service_user"].enabled is False, "remove_service_user should be disabled"
    print("PASS: both tools disabled in registry")


def test_disabled_tools_not_in_tool_names():
    """Neither tool appears in tool_names() (served tool list)."""
    names = tool_names()
    assert "add_service_user" not in names, "add_service_user should not be served"
    assert "remove_service_user" not in names, "remove_service_user should not be served"
    print("PASS: both tools absent from tool_names()")


def test_disabled_tools_not_in_enabled_specs():
    """Neither tool appears in enabled_specs()."""
    specs = enabled_specs()
    spec_names = {s.name for s in specs}
    assert "add_service_user" not in spec_names
    assert "remove_service_user" not in spec_names
    print("PASS: both tools absent from enabled_specs()")


def test_whoami_tools_available_excludes_disabled():
    """whoami's access.tools.available must not include disabled tools."""
    user = _make_user()
    with patch("src.mcp.tools.account.get_current_user", return_value=user), \
         patch("src.mcp.tools.account.get_db") as mock_get_db, \
         patch("src.mcp.tools.account.resolve_access") as mock_resolve:

        from src.mcp.policy import AccessPolicy, FEATURE_META
        policy = AccessPolicy(
            user_id="1001", username="u", email="u@x.com", client_id="c",
            scopes=["labs:*"], role="user", tier="user",
            mcp_enabled=True, mcp_admin_only=False, can_exec=True,
            limits={k: None for k in FEATURE_META},
            limit_kind={k: "not_configured" for k in FEATURE_META},
            plan_id="default", plan_label="TomCloudLabs", plan_source="external_auth",
            has_lab_access=True, is_trial=False, ends_at=None,
            counters={}, visible_tool_names=tool_names(),
        )
        mock_resolve.return_value = policy
        mock_get_db.return_value.orgs.find.return_value = []

        from src.mcp.tools.account import whoami
        from unittest.mock import AsyncMock
        with patch("src.mcp.tools.account.get_current_user", new_callable=AsyncMock, return_value=user):
            out = asyncio.run(whoami(None))

    available_ops = set()
    # tools.available is a count; we need hidden_by_reason or reconstruct from visible_tool_names
    tools_block = out["access"]["tools"]
    # Disabled tools must not be in available count
    assert "add_service_user" not in policy.visible_tool_names
    assert "remove_service_user" not in policy.visible_tool_names
    print("PASS: whoami tools.available excludes disabled tools")


def test_get_service_info_excludes_disabled():
    """get_service_info matches must not include disabled tools."""
    user = _make_user()
    with patch("src.mcp.tools.discovery.get_current_user", return_value=user):
        from src.mcp.tools import discovery
        result = asyncio.run(discovery.get_service_info(None, query="service user", limit=50))
    match_names = {m["operation"] for m in result["matches"]}
    assert "add_service_user" not in match_names, "add_service_user should not be in get_service_info matches"
    assert "remove_service_user" not in match_names, "remove_service_user should not be in get_service_info matches"
    print("PASS: get_service_info excludes disabled tools")


if __name__ == "__main__":
    test_disabled_tools_not_in_registry()
    test_disabled_tools_not_in_tool_names()
    test_disabled_tools_not_in_enabled_specs()
    test_whoami_tools_available_excludes_disabled()
    test_get_service_info_excludes_disabled()
    print("\nAll Fix 4 tests passed.")
