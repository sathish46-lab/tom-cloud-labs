"""
Plan defaults for Dev_lab (TomCloudLabs).

Single source of truth for per-tier feature limits. Phase 1 codifies ONLY the
rules that exist today; it does not invent new restrictions.

limit_kind:
  "unlimited"     -> no cap (superuser/admin). limit is null.
  "configured"    -> a real configured limit exists. limit is a number.
  "not_configured"-> this platform has not set a limit. limit is null.

For superuser/admin every feature is "unlimited" with limit: null.
For the user tier everything is "not_configured" with limit: null, except
storage, which comes from Config.storage_limit_gb (limit_kind "configured").

`used` is computed live by whoami's counters (never hardcoded here).
"""

from __future__ import annotations

import os
from typing import Any, Dict


# Feature key -> {what, unit, check_with, note}
FEATURE_META: Dict[str, Dict[str, Any]] = {
    "labs_running": {
        "what": "deploying and running labs",
        "unit": "labs",
        "check_with": "list_labs",
        "note": "Running labs are stopped after 30 days without account activity; a stopped lab can be deployed again.",
    },
    "lab_copies": {
        "what": "running several copies of a lab (copies, scale groups)",
        "unit": "copies",
        "check_with": "list_labs",
        "note": "Whether a lab can be copied is set per lab, for each plan, by that lab.",
    },
    "lab_lifetime": {
        "what": "how long a running lab lasts without activity (and renewing it)",
        "unit": "idle_days",
        "check_with": "lab_info",
        "note": "Running labs are stopped after 30 days without account activity; a stopped lab can be deployed again.",
    },
    "always_on": {
        "what": "keeping a lab always on",
        "unit": "labs",
        "check_with": "lab_info",
        "note": "Each lab must also allow always-on in its own configuration.",
    },
    "lab_resume": {
        "what": "resuming a paused lab",
        "unit": "labs",
        "check_with": "lab_status",
        "note": "A lab the platform paused resumes only when your plan allows it.",
    },
    "ports": {
        "what": "publishing ports and proxies from a lab",
        "unit": "ports per lab",
        "check_with": "lab_info",
        "note": "The lab must also allow publishing TCP ports.",
    },
    "domains": {
        "what": "adding names under this platform's own domains",
        "unit": "domains",
        "check_with": "list_domains",
        "note": None,
    },
    "custom_domains": {
        "what": "adding your own (custom) domains",
        "unit": "domains",
        "check_with": "list_domains",
        "note": None,
    },
    "certificates": {
        "what": "HTTPS certificates",
        "unit": "certificates",
        "check_with": "ssl_troubleshoot",
        "note": "not reported by this platform",
    },
    "vpn_devices": {
        "what": "connecting your own devices to the VPN (WireGuard)",
        "unit": "devices",
        "check_with": "list_devices",
        "note": None,
    },
    "vpn_in_labs": {
        "what": "a VPN (WireGuard) address inside your labs",
        "unit": "labs",
        "check_with": "lab_info",
        "note": None,
    },
    "private_networks": {
        "what": "creating private WireGuard networks",
        "unit": "networks",
        "check_with": "list_networks",
        "note": "Private VPN interfaces are an organization feature — create or join an organization, or ask an admin to enable it for your account.",
    },
    "databases": {
        "what": "database users and databases (managed services)",
        "unit": "database users",
        "check_with": "list_services",
        "note": None,
    },
    "storage": {
        "what": "storage for your files",
        "unit": "GB",
        "check_with": "storage_usage",
        "note": "used_mb is updated once a day, so a recent delete may not show yet.",
    },
    "ssh_keys": {
        "what": "SSH keys",
        "unit": "keys",
        "check_with": "list_ssh_keys",
        "note": "not reported by this platform",
    },
    "lab_exec": {
        "what": "running commands and editing files inside labs from this connector",
        "unit": "labs",
        "check_with": "lab_info",
        "note": None,
    },
    "organizations": {
        "what": "organizations and departments",
        "unit": "organizations",
        "check_with": "whoami",
        "note": "switched off on this platform for your account.",
    },
    "template_authoring": {
        "what": "creating and editing your own lab templates",
        "unit": "templates",
        "check_with": "template_status",
        "note": "switched off on this platform for your account.",
    },
    "template_slots": {
        "what": "owning custom templates (instance slots)",
        "unit": "slots",
        "check_with": "list_templates",
        "note": "switched off on this platform for your account.",
    },
    "challenge_slots": {
        "what": "owning challenge templates you author or clone (challenge slots)",
        "unit": "slots",
        "check_with": "list_templates",
        "note": "switched off on this platform for your account.",
    },
    "template_deploy": {
        "what": "deploying your own templates",
        "unit": "templates",
        "check_with": "template_status",
        "note": "switched off on this platform for your account.",
    },
    "template_sharing": {
        "what": "sharing or publishing templates",
        "unit": "templates",
        "check_with": "template_shares",
        "note": "switched off on this platform for your account.",
    },
}

# Env-driven limits for the user tier. If an env var is unset or empty, the
# corresponding feature keeps limit_kind "not_configured" (no enforcement).


def _env_int(name: str) -> int | None:
    """Read an integer env var; None if unset/empty/invalid (no enforcement)."""
    try:
        raw = os.environ.get(name)
        if raw is None or str(raw).strip() == "":
            return None
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


MCP_MAX_RUNNING_LABS = _env_int("MCP_MAX_RUNNING_LABS")
MCP_MAX_PORTS_PER_LAB = _env_int("MCP_MAX_PORTS_PER_LAB")
MCP_MAX_LAB_COPIES = _env_int("MCP_MAX_LAB_COPIES")
MCP_MAX_LAB_LIFETIME_DAYS = _env_int("MCP_MAX_LAB_LIFETIME_DAYS")
if MCP_MAX_LAB_LIFETIME_DAYS is None:
    MCP_MAX_LAB_LIFETIME_DAYS = 30


# Per-tier limits: feature_key -> limit (None = not configured / unlimited).
# The tier ladder is resolved in policy.py: resolve_tier().
# Every feature starts at None for every tier; resolve_access overrides
# storage limit_kind/limit from Config.storage_limit_gb for the user tier.
USER_TIER_LIMITS: Dict[str, int | None] = {key: None for key in FEATURE_META}
if MCP_MAX_RUNNING_LABS is not None:
    USER_TIER_LIMITS["labs_running"] = MCP_MAX_RUNNING_LABS
if MCP_MAX_PORTS_PER_LAB is not None:
    USER_TIER_LIMITS["ports"] = MCP_MAX_PORTS_PER_LAB
if MCP_MAX_LAB_COPIES is not None:
    USER_TIER_LIMITS["lab_copies"] = MCP_MAX_LAB_COPIES
if MCP_MAX_LAB_LIFETIME_DAYS is not None:
    USER_TIER_LIMITS["lab_lifetime"] = MCP_MAX_LAB_LIFETIME_DAYS
SUPERUSER_LIMITS: Dict[str, int | None] = {key: None for key in FEATURE_META}

PLAN_DEFAULT_LIMITS: Dict[str, Dict[str, int | None]] = {
    "user": dict(USER_TIER_LIMITS),
    "admin": dict(SUPERUSER_LIMITS),
    "superuser": dict(SUPERUSER_LIMITS),
}

# Feature keys that are off on this install (platform_module). Only
# organizations and template_* are platform_module; ssh_keys/certificates etc.
# follow the real tool gate.
PLATFORM_MODULE_OFF: tuple[str, ...] = (
    "organizations",
    "template_authoring",
    "template_slots",
    "challenge_slots",
    "template_deploy",
    "template_sharing",
)

STORAGE_LIMIT_GB_DEFAULT = 25
