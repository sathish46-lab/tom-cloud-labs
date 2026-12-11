"""
Fix 6 test: renew_lab cap.

- The new expiry may not exceed now + MAX_LAB_LIFETIME_DAYS (default 30 days).
- Renewal beyond the cap → structured refusal.
- Renewal within the cap → expiry extended.
"""

import asyncio
import sys
from datetime import datetime, timedelta
from unittest.mock import patch, MagicMock, AsyncMock

sys.path.insert(0, "/Users/sathish/Development/Dev_lab/opt/labs-control-panel")

from src.mcp.tools import lifecycle


def _make_user(user_id, username, email):
    return {"user_id": user_id, "username": username, "email": email, "client_id": "c", "scopes": ["labs:*"]}


def test_renewal_beyond_cap_refused():
    """Renewal that would push expiry beyond MAX_LAB_LIFETIME_DAYS → refusal."""
    user = _make_user("u1", "u1", "u1@x.com")

    mock_db = MagicMock()
    mock_ownership = MagicMock()
    mock_ownership.resolve_lab.return_value = "a" * 32

    mock_db.machine_labs.find_one.return_value = {
        "instance_hash": "a" * 32,
        "user_id": "u1",
    }

    # periods=31 > MAX_LAB_LIFETIME_DAYS(30) → new_expiry would exceed cap
    with patch("src.mcp.tools.lifecycle.get_current_user", return_value=user), \
         patch("src.mcp.tools.lifecycle.get_ownership", return_value=mock_ownership), \
         patch("src.mcp.db.get_db", return_value=mock_db):

        result = asyncio.run(lifecycle.renew_lab("a" * 32, 31, None))

    assert result.get("success") is False, result
    assert result.get("error") == "limit_reached", result
    assert result.get("feature") == "lab_lifetime", result
    assert result.get("limit") == 30, result
    mock_db.machine_labs.update_one.assert_not_called()
    print("PASS: renewal beyond cap → structured refusal")


def test_renewal_at_cap_allowed():
    """Renewal exactly at MAX_LAB_LIFETIME_DAYS → allowed (not greater)."""
    user = _make_user("u1", "u1", "u1@x.com")

    mock_db = MagicMock()
    mock_ownership = MagicMock()
    mock_ownership.resolve_lab.return_value = "a" * 32

    mock_db.machine_labs.find_one.return_value = {
        "instance_hash": "a" * 32,
        "user_id": "u1",
    }

    # periods=30 == MAX_LAB_LIFETIME_DAYS(30) → new_expiry == cap → allowed
    with patch("src.mcp.tools.lifecycle.get_current_user", return_value=user), \
         patch("src.mcp.tools.lifecycle.get_ownership", return_value=mock_ownership), \
         patch("src.mcp.db.get_db", return_value=mock_db):

        result = asyncio.run(lifecycle.renew_lab("a" * 32, 30, None))

    assert result.get("renewed") is True, result
    mock_db.machine_labs.update_one.assert_called_once()
    print("PASS: renewal at cap → allowed")


def test_renewal_within_cap_succeeds():
    """Renewal well within the cap → expiry extended."""
    user = _make_user("u1", "u1", "u1@x.com")

    mock_db = MagicMock()
    mock_ownership = MagicMock()
    mock_ownership.resolve_lab.return_value = "a" * 32

    mock_db.machine_labs.find_one.return_value = {
        "instance_hash": "a" * 32,
        "user_id": "u1",
    }

    with patch("src.mcp.tools.lifecycle.get_current_user", return_value=user), \
         patch("src.mcp.tools.lifecycle.get_ownership", return_value=mock_ownership), \
         patch("src.mcp.db.get_db", return_value=mock_db):

        result = asyncio.run(lifecycle.renew_lab("a" * 32, 10, None))

    assert result.get("renewed") is True, result
    mock_db.machine_labs.update_one.assert_called_once()
    print("PASS: renewal within cap → expiry extended")


if __name__ == "__main__":
    test_renewal_beyond_cap_refused()
    test_renewal_at_cap_allowed()
    test_renewal_within_cap_succeeds()
    print("\nAll Fix 6 tests passed.")
