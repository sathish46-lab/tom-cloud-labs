"""
Fix 3 test: audit lab / instance_id / instance_hash resolution.

lookup and my_history must scope queries to all ownership identifiers
($in over user_id/_id/email/username), not a single user_id. A lab owned by
another user must not be discoverable.
"""

import asyncio
import sys
from unittest.mock import patch, MagicMock

sys.path.insert(0, "/Users/sathish/Development/Dev_lab/opt/labs-control-panel")

from src.mcp.tools import account


def _make_user(user_id, username, email):
    return {"user_id": user_id, "username": username, "email": email, "scopes": ["labs:*"]}


def _make_mock_db(user_a_labs, user_b_labs):
    """Mock DB where find respects $in over user_id and supports sort/limit chaining."""
    db = MagicMock()

    class FakeCursor:
        def __init__(self, results):
            self._results = list(results)
        def sort(self, *args, **kwargs):
            return self
        def limit(self, *args, **kwargs):
            return self
        def __iter__(self):
            return iter(self._results)

    def machine_labs_find(query, projection=None, **kwargs):
        ids = query.get("user_id", {}).get("$in", [])
        results = [lab for lab in (user_a_labs + user_b_labs) if lab.get("user_id") in ids]
        return FakeCursor(results)

    db.machine_labs.find.side_effect = machine_labs_find
    return db


def test_lookup_scopes_to_caller_ids():
    """lookup('lab') only returns labs whose user_id is in the caller's ids."""
    user_a = _make_user("user_a", "a", "a@example.com")
    user_b = _make_user("user_b", "b", "b@example.com")
    lab_a = {"instance_hash": "a" * 32, "lab_name": "lab_a", "lab_type": "essentials", "status": "deployed", "user_id": "user_a"}
    lab_b = {"instance_hash": "b" * 32, "lab_name": "lab_b", "lab_type": "essentials", "status": "deployed", "user_id": "user_b"}

    mock_db = _make_mock_db([lab_a], [lab_b])

    with patch("src.mcp.tools.account.get_current_user", return_value=user_a), \
         patch("src.mcp.tools.account.get_db", return_value=mock_db):
        result = asyncio.run(account.lookup(None, name="lab"))

    ids_found = {r["id"] for r in result["results"] if r["kind"] == "lab"}
    assert "a" * 32 in ids_found, f"user_a's lab should be found, got {ids_found}"
    assert "b" * 32 not in ids_found, f"user_b's lab must NOT be found by user_a, got {ids_found}"
    # The find query must use $in, not single user_id
    call_args = mock_db.machine_labs.find.call_args
    query = call_args[0][0]
    assert "$in" in str(query), f"lookup must scope with $in, got query {query}"
    print("PASS: lookup scopes to caller ids (user_b lab not discoverable by user_a)")


def test_my_history_scopes_to_caller_ids():
    """my_history only returns labs owned by the caller."""
    user_a = _make_user("user_a", "a", "a@example.com")
    user_b = _make_user("user_b", "b", "b@example.com")
    lab_a = {"instance_hash": "a" * 32, "lab_name": "lab_a", "lab_type": "essentials", "status": "deployed", "user_id": "user_a", "created_at": 1, "last_error": None}
    lab_b = {"instance_hash": "b" * 32, "lab_name": "lab_b", "lab_type": "essentials", "status": "deployed", "user_id": "user_b", "created_at": 2, "last_error": None}

    mock_db = _make_mock_db([lab_a], [lab_b])

    with patch("src.mcp.tools.account.get_current_user", return_value=user_a), \
         patch("src.mcp.db.get_db", return_value=mock_db), \
         patch("src.mcp.tools.account.get_ownership") as mock_ownership:
        mock_ownership.return_value._user_identifiers.return_value = ["user_a", "a@example.com", "a"]
        result = asyncio.run(account.my_history(None))

        ids_found = {a["instance_hash"] for a in result.get("activities", [])}
        assert "a" * 32 in ids_found, f"user_a's lab should be in history, got {ids_found}"
        assert "b" * 32 not in ids_found, f"user_b's lab must NOT be in user_a's history, got {ids_found}"
        print("PASS: my_history scopes to caller ids")


if __name__ == "__main__":
    test_lookup_scopes_to_caller_ids()
    test_my_history_scopes_to_caller_ids()
    print("\nAll Fix 3 tests passed.")
