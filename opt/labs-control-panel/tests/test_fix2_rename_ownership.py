"""
Fix 2 test: rename_lab ownership.

A lab that belongs to someone else must answer exactly like one that does
not exist (no existence leak via resolve_lab).
"""

import asyncio
import sys
from unittest.mock import patch, MagicMock

sys.path.insert(0, "/Users/sathish/Development/Dev_lab/opt/labs-control-panel")

from src.mcp.tools import lifecycle
from src.mcp.ownership import OwnershipError


def _make_user(user_id, username, email):
    return {"user_id": user_id, "username": username, "email": email, "scopes": ["labs:*"]}


def test_user_a_rename_user_b_hash_same_as_random():
    """User A renaming user B's hash → same as random hash (no existence leak)."""
    user_a = _make_user("user_a", "a", "a@example.com")
    user_b_hash = "b" * 32  # user B's lab hash
    random_hash = "c" * 32  # random non-existent hash

    def resolve_side_effect(user, instance_hash=None, lab_name=None):
        # Only user A's own hash resolves; everything else raises OwnershipError
        if instance_hash == "a" * 32:
            return "a" * 32
        raise OwnershipError(f"Lab '{instance_hash}' not found for your account.")

    with patch("src.mcp.tools.lifecycle.get_current_user", return_value=user_a), \
         patch("src.mcp.tools.lifecycle.get_db") as mock_get_db, \
         patch("src.mcp.tools.lifecycle.get_ownership") as mock_ownership:

        mock_ownership.return_value.resolve_lab.side_effect = resolve_side_effect
        mock_db = mock_get_db.return_value
        mock_db.machine_labs.find_one.return_value = None

        # User B's hash
        r1 = asyncio.run(lifecycle.rename_lab("b" * 32, "newname", None))
        # Random hash
        r2 = asyncio.run(lifecycle.rename_lab("c" * 32, "newname", None))

    assert r1.get("error") == "Unknown instance_id or a lab that is not yours.", r1
    assert r2.get("error") == "Unknown instance_id or a lab that is not yours.", r2
    # find_one must NOT be called for unresolved hashes (ownership failed first)
    assert mock_db.machine_labs.find_one.call_count == 0, (
        f"find_one should not be called when resolve_lab fails, called {mock_db.machine_labs.find_one.call_count} times"
    )
    print("PASS: user_a renaming user_b hash == random hash (no existence leak)")


def test_user_a_rename_own_hash_proceeds():
    """User A renaming own hash → update called."""
    user_a = _make_user("user_a", "a", "a@example.com")

    with patch("src.mcp.tools.lifecycle.get_current_user", return_value=user_a), \
         patch("src.mcp.tools.lifecycle.get_db") as mock_get_db, \
         patch("src.mcp.tools.lifecycle.get_ownership") as mock_ownership:

        mock_ownership.return_value.resolve_lab.return_value = "a" * 32
        mock_db = mock_get_db.return_value
        mock_db.machine_labs.find_one.return_value = {
            "_id": "doc_a", "instance_hash": "a" * 32, "user_id": "user_a",
        }

        result = asyncio.run(lifecycle.rename_lab("a" * 32, "newname", None))

    assert result.get("renamed") is True, result
    mock_db.machine_labs.update_one.assert_called_once()
    print("PASS: user_a renaming own hash proceeds")


if __name__ == "__main__":
    test_user_a_rename_user_b_hash_same_as_random()
    test_user_a_rename_own_hash_proceeds()
    print("\nAll Fix 2 tests passed.")
