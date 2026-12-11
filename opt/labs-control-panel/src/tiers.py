"""
Neutral tier resolution shared by labsctl and MCP.

No dependency on the MCP package — labsctl imports this directly.
Ladder: user < admin < superuser.
Only the role decides tier; scopes never promote to admin.
"""

TIER_ORDER = {
    "user": 0,
    "admin": 1,
    "superuser": 2,
}


def resolve_tier(role, scopes) -> str:
    """Resolve the effective tier from role and scopes.

    A superuser role always wins. "labs:*" scope alone does NOT promote to
    admin — only the role does.
    """
    role = (role or "user").lower()
    if role == "superuser":
        return "superuser"
    if role == "admin":
        return "admin"
    return "user"


def is_admin_or_superuser(role) -> bool:
    return resolve_tier(role, []) in ("admin", "superuser")
