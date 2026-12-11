"""
MCP structured refusals.

Every tool that cannot perform a requested action returns
refuse(code, reason, decided_by, check, how_to_change) so that whoami's
`access.tools.hidden_by_reason`, execute_request, and direct calls all
present one consistent refusal shape instead of ad-hoc error dicts.

decided_by is one of:
  "plan"        — plan/tier does not include it
  "scope"       — MCP scope missing or MCP disabled
  "account_module" — module not enabled for this account
  "platform_module" — switched off platform-wide (Admin > Modules)
  "input"       — invalid argument
  "ownership"   — resource not owned by caller
  "not_found"   — resource does not exist
  "conflict"    — resource already exists / unique violation
  "precondition" — a precondition (DNS, verification, …) failed
"""


def refuse(code: str, reason: str, decided_by: str, check: str, how_to_change: str) -> dict:
    """Build a JSON-safe refusal payload."""
    return {
        "success": False,
        "error": code,
        "reason": reason,
        "decided_by": decided_by,
        "check": check,
        "how_to_change": how_to_change,
    }
