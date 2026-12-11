"""
Fix 5 test: deploy_lab quota (max_running_labs).

- At limit → refused with structured error {success:false, error:'limit_reached', ...}
- Below limit → allowed (deploy proceeds)
- Two concurrent calls at limit-1 → exactly one passes (lock serializes)
- Admin/superuser → unlimited (no refusal)
"""

import asyncio
import sys
from unittest.mock import patch, MagicMock, AsyncMock

sys.path.insert(0, "/Users/sathish/Development/Dev_lab/opt/labs-control-panel")

from src.mcp.tools import lifecycle


def _make_user(user_id, username, email, role="user"):
    return {
        "user_id": user_id, "username": username, "email": email,
        "client_id": "c", "scopes": ["labs:*"], "role": role,
    }


def _make_policy(limit, used, tier="user"):
    """Build an AccessPolicy-like object with labs_running limit/used."""
    p = MagicMock()
    p.tier = tier
    p.limits = {"labs_running": limit}
    return p


def test_at_limit_refused():
    """used >= limit → structured refusal, deploy not called."""
    user = _make_user("u1", "u1", "u1@x.com")
    policy = _make_policy(limit=2, used=2)

    mock_db = MagicMock()
    # Two labs already running → used == limit
    mock_db.machine_labs.find.return_value = [
        {"status": "running"},
        {"status": "deployed"},
    ]
    mock_run = AsyncMock(return_value={"success": True, "stdout": ""})
    mock_ownership = MagicMock()
    mock_ownership.resolve_lab.return_value = "hash_u1"

    with patch("src.mcp.tools.lifecycle.get_current_user", return_value=user), \
         patch("src.mcp.tools.lifecycle.resolve_access", return_value=policy), \
         patch("src.mcp.tools.lifecycle.get_db", return_value=mock_db), \
         patch("src.mcp.tools.lifecycle.get_ownership", return_value=mock_ownership), \
         patch("src.mcp.tools.lifecycle.run_labsctl", mock_run):

        result = asyncio.run(lifecycle.deploy_lab("my_lab", None))

    assert result.get("success") is False, result
    assert result.get("error") == "limit_reached", result
    assert result.get("reason") == "limit_reached", result
    assert result.get("feature") == "labs_running", result
    assert result.get("limit") == 2, result
    assert result.get("used") == 2, result
    assert result.get("check") == "whoami -> access.features.labs_running", result
    mock_run.assert_not_called()
    print("PASS: at limit → refused with structured error")


def test_below_limit_allowed():
    """used < limit → deploy proceeds."""
    user = _make_user("u1", "u1", "u1@x.com")
    policy = _make_policy(limit=2, used=1)

    mock_db = MagicMock()
    # One lab already running → used=1 < limit=2
    mock_db.machine_labs.find.return_value = [
        {"status": "running"},
    ]
    mock_run = AsyncMock(return_value={"success": True, "stdout": "queued"})
    mock_ownership = MagicMock()
    mock_ownership.resolve_lab.return_value = "hash_u1"

    with patch("src.mcp.tools.lifecycle.get_current_user", return_value=user), \
         patch("src.mcp.tools.lifecycle.resolve_access", return_value=policy), \
         patch("src.mcp.tools.lifecycle.get_db", return_value=mock_db), \
         patch("src.mcp.tools.lifecycle.get_ownership", return_value=mock_ownership), \
         patch("src.mcp.tools.lifecycle.run_labsctl", mock_run):

        result = asyncio.run(lifecycle.deploy_lab("my_lab", None))

    mock_run.assert_called_once()
    assert result.get("success") is True, result
    print("PASS: below limit → deploy proceeds")


def test_superuser_unlimited():
    """superuser → no quota check even at/above limit."""
    user = _make_user("su", "su", "su@x.com", role="superuser")
    policy = _make_policy(limit=2, used=100, tier="superuser")

    mock_db = MagicMock()
    mock_run = AsyncMock(return_value={"success": True, "stdout": "queued"})
    mock_ownership = MagicMock()
    mock_ownership.resolve_lab.return_value = "hash_su"

    with patch("src.mcp.tools.lifecycle.get_current_user", return_value=user), \
         patch("src.mcp.tools.lifecycle.resolve_access", return_value=policy), \
         patch("src.mcp.tools.lifecycle.get_db", return_value=mock_db), \
         patch("src.mcp.tools.lifecycle.get_ownership", return_value=mock_ownership), \
         patch("src.mcp.tools.lifecycle.run_labsctl", mock_run):

        result = asyncio.run(lifecycle.deploy_lab("my_lab", None))

    mock_run.assert_called_once()
    assert result.get("success") is True, result
    print("PASS: superuser → unlimited")


async def test_concurrent_at_limit_one_passes():
    """Two concurrent calls at limit-1 → exactly one passes (lock serializes)."""
    user = _make_user("u1", "u1", "u1@x.com")
    policy = _make_policy(limit=2, used=1)  # at limit-1

    call_order = []

    async def slow_deploy(*args, **kwargs):
        call_order.append("start")
        await asyncio.sleep(0.05)  # hold lock briefly
        call_order.append("end")
        return {"success": True, "stdout": "queued"}

    mock_db = MagicMock()
    # Simulate the count increasing after the first deploy (lock serializes)
    find_state = {"calls": 0}
    def find_side_effect(*args, **kwargs):
        find_state["calls"] += 1
        if find_state["calls"] == 1:
            return [{"status": "running"}]  # used=1 (limit-1)
        return [{"status": "running"}, {"status": "running"}]  # used=2 (at limit)
    mock_db.machine_labs.find.side_effect = find_side_effect
    mock_ownership = MagicMock()
    mock_ownership.resolve_lab.return_value = "hash_u1"

    with patch("src.mcp.tools.lifecycle.get_current_user", return_value=user), \
         patch("src.mcp.tools.lifecycle.resolve_access", return_value=policy), \
         patch("src.mcp.tools.lifecycle.get_db", return_value=mock_db), \
         patch("src.mcp.tools.lifecycle.get_ownership", return_value=mock_ownership), \
         patch("src.mcp.tools.lifecycle.run_labsctl", side_effect=slow_deploy):

        results = await asyncio.gather(
            lifecycle.deploy_lab("lab_a", None),
            lifecycle.deploy_lab("lab_b", None),
        )

    passed = sum(1 for r in results if r.get("success") is True)
    refused = sum(1 for r in results if r.get("error") == "limit_reached")
    assert passed == 1, f"exactly one should pass, got {passed} passed, {refused} refused"
    assert refused == 1, f"exactly one should be refused, got {refused}"
    # The lock serializes: only one call reaches run_labsctl (slow_deploy),
    # the other is refused by quota before calling it.
    assert call_order == ["start", "end"], f"lock should serialize deploy calls: {call_order}"
    print("PASS: concurrent at limit-1 → exactly one passes")


if __name__ == "__main__":
    test_at_limit_refused()
    test_below_limit_allowed()
    test_superuser_unlimited()
    asyncio.run(test_concurrent_at_limit_one_passes())
    print("\nAll Fix 5 tests passed.")
