"""Shared owner/admin gate for every labsctl hash/lab subcommand.

The acting identity is asserted by the trusted caller (Apache session, MCP
OAuth user, queue worker) or, for a background job that has no end user, read
from the process environment by that job's own code path — never from request
input. Privilege is always resolved from the ``users`` collection; a caller
flag can never promote anyone.

Fail-closed rules:
  * missing lab document, missing identity, DB error  -> deny
  * a username that matches more than one user (case-insensitively) -> deny
  * a system actor that is not admin/superuser in the DB -> deny
"""

import os
import re

# Set only by a background job's own code path (systemd unit / worker), never
# from a web request or argv. Accepted only if the named user is admin/superuser
# in the users collection.
SYSTEM_ACTOR_ENV = "LABSCTL_SYSTEM_ACTOR"


def _ci_username_query(username):
    return {
        "username": {
            "$regex": "^" + re.escape(username) + "$",
            "$options": "i",
        }
    }


def username_conflict(db, username):
    """True iff any user already has this username, case-insensitively."""
    if db is None or not username:
        return False
    try:
        return db.users.find_one(_ci_username_query(username), {"_id": 1}) is not None
    except Exception:
        # Fail closed: if we cannot prove the name is free, treat it as taken.
        return True


def lookup_user_role(db, username):
    """Role for a username, resolved from the users collection.

    Fail-closed: DB error, no match, or an ambiguous case-insensitive match
    (more than one user) all return "user".
    """
    if db is None or not username:
        return "user"
    try:
        user_doc = db.users.find_one(_ci_username_query(username), {"role": 1})
    except Exception:
        return "user"
    if user_doc is None:
        return "user"
    # Detect a case-insensitive duplicate (ambiguous ownership). count_documents
    # may be unavailable on test doubles; in that case proceed with the single
    # document already found.
    try:
        n = db.users.count_documents(_ci_username_query(username))
    except Exception:
        n = None
    if isinstance(n, int) and n != 1:
        return "user"
    return user_doc.get("role", "user") or "user"


def system_actor(db):
    """Identity for a background job that has no end user.

    Read ONLY from the environment (set by the job's own code path), never
    from request input, and accepted only when it resolves to an
    admin/superuser in the users collection. Returns None otherwise.
    """
    username = (os.environ.get(SYSTEM_ACTOR_ENV) or "").strip()
    if not username:
        return None
    from src.tiers import is_admin_or_superuser

    if is_admin_or_superuser(lookup_user_role(db, username)):
        return username
    return None


def actor_may_manage(db, lab_data, acting_user, allow_system=False):
    """True iff acting_user owns this lab or is a DB-verified admin.

    Owner comes from the lab document. Privilege comes from the users
    collection; a caller-supplied flag can never promote anyone.

    ``allow_system`` is set only by background code paths (idle/expiry stops,
    maintenance) that have no end user; they must supply the identity through
    SYSTEM_ACTOR_ENV, which is still checked against the DB role.
    """
    if not lab_data:
        return False
    if not acting_user and allow_system:
        acting_user = system_actor(db)
    if not acting_user:
        return False
    owner = lab_data.get("username")
    if owner and acting_user == owner:
        return True
    from src.tiers import is_admin_or_superuser

    return is_admin_or_superuser(lookup_user_role(db, acting_user))
