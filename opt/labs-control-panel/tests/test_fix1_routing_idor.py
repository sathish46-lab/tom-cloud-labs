"""
Fix 1 test: configure_lab_routing domain IDOR.

User A must not be able to attach User B's verified domain to User A's lab.
The domain lookup must be scoped to the caller's ownership identifiers, so a
domain owned by another user is not found and answers exactly like a
non-existent domain (no existence leak).
"""

import asyncio
import sys
from unittest.mock import patch, MagicMock

sys.path.insert(0, "/Users/sathish/Development/Dev_lab/opt/labs-control-panel")

from src.mcp.tools import lifecycle


def _make_user(user_id, username, email):
    return {"user_id": user_id, "username": username, "email": email, "scopes": ["labs:*"]}


def _make_mock_db(user_b_domain_doc=None):
    """Mock DB where domains.find_one scoped to user A returns None for user B's domain."""
    db = MagicMock()

    def find_one(query, projection=None):
        domain = query.get("domain")
        user_id_clause = query.get("user_id")
        # If query is scoped to user A's ids and the domain is user B's, return None.
        if user_id_clause is not None and user_b_domain_doc is not None:
            if domain == user_b_domain_doc["domain"]:
                # user B's domain is not in user A's id set
                return None
        # Unscoped or other lookups: return the doc if domain matches
        if user_b_domain_doc is not None and domain == user_b_domain_doc["domain"]:
            return dict(user_b_domain_doc)
        return None

    db.domains.find_one.side_effect = find_one
    db.machine_labs.find_one.return_value = {
        "_id": "labhash_a",
        "instance_hash": "labhash_a",
        "user_id": "user_a",
        "lab_name": "lab_a",
    }
    return db


def test_user_a_cannot_attach_user_b_domain():
    """User A attaching User B's verified domain → refused, no existence leak."""
    user_a = _make_user("user_a", "a", "a@example.com")
    user_b = _make_user("user_b", "b", "b@example.com")
    user_b_domain = {"domain": "b.example.com", "user_id": "user_b", "verified": True}

    mock_db = _make_mock_db(user_b_domain)

    with patch("src.mcp.tools.lifecycle.get_current_user", return_value=user_a), \
         patch("src.mcp.tools.lifecycle.get_db", return_value=mock_db), \
         patch("src.mcp.tools.lifecycle.get_ownership") as mock_ownership, \
         patch("src.mcp.tools.lifecycle.run_labsctl") as mock_labsctl:

        mock_ownership.return_value.resolve_lab.return_value = "labhash_a"

        result = asyncio.run(lifecycle.configure_lab_routing(
            None, lab="lab_a", domains=["b.example.com"], public=True
        ))

    # labsctl must NOT be called (refused before apply)
    mock_labslt_assert_not_called = mock_labsctl.call_count
    assert mock_labslt_assert_not_called == 0, (
        f"labsctl should not be called, but was called {mock_labslt_assert_not_called} times"
    )

    # Refused with the same message as non-existent domain (no existence leak)
    assert result.get("success") is False or "error" in result, result
    err = result.get("error") or result.get("success")
    assert "not in your account" in str(err), result

    # The scoped find_one was used (domain not found for user A)
    assert mock_db.domains.find_one.call_count >= 1
    for call in mock_db.domains.find_one.call_args_list:
        query = call[0][0]
        assert "user_id" in query, f"find_one must be scoped to caller, got {query}"

    print("PASS: user_a cannot attach user_b's domain (no existence leak)")


def test_user_a_can_attach_own_verified_domain():
    """User A attaching User A's own verified domain → proceeds to apply."""
    user_a = _make_user("user_a", "a", "a@example.com")
    user_a_domain = {"domain": "a.example.com", "user_id": "user_a", "verified": True}

    mock_db = MagicMock()
    mock_db.domains.find_one.return_value = dict(user_a_domain)
    mock_db.machine_labs.find_one.return_value = {
        "_id": "labhash_a",
        "instance_hash": "labhash_a",
        "user_id": "user_a",
        "lab_name": "lab_a",
    }

    with patch("src.mcp.tools.lifecycle.get_current_user", return_value=user_a), \
         patch("src.mcp.tools.lifecycle.get_db", return_value=mock_db), \
         patch("src.mcp.tools.lifecycle.get_ownership") as mock_ownership, \
         patch("src.mcp.tools.lifecycle.run_labsctl") as mock_labsctl:

        mock_ownership.return_value.resolve_lab.return_value = "labhash_a"
        mock_labsctl.return_value = {"success": True}

        result = asyncio.run(lifecycle.configure_lab_routing(
            None, lab="lab_a", domains=["a.example.com"], public=True, apply=True
        ))

    # labsctl WAS called (domain owned by caller, proceeds)
    assert mock_labsctl.call_count >= 1, "labsctl should be called for owned domain"
    print("PASS: user_a can attach own verified domain")


if __name__ == "__main__":
    test_user_a_cannot_attach_user_b_domain()
    test_user_a_can_attach_own_verified_domain()
    print("\nAll Fix 1 tests passed.")
