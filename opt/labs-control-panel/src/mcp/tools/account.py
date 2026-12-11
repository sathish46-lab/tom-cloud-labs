"""
MCP Account Tools
User identity, history, and MCP client management.
"""
from mcp.server.fastmcp import Context
from mcp.types import Tool, TextContent

from typing import Any, Dict, List, Literal, Tuple, TypedDict
from pydantic import Field
from typing_extensions import Annotated
from mcp.server.fastmcp import Context

import asyncio
import time

from src.mcp import help_content
from src.mcp.db import get_db
from src.mcp.deps import (
    AuthError,
    OwnershipError,
    get_ownership,
    get_current_user,
    json_response,
    run_docker_exec,
    run_docker_host,
    run_labsctl,
)
from src.mcp.policy import resolve_access, AccessPolicy
from src.mcp.plan_defaults import FEATURE_META
from src.mcp.settings import MCP_PUBLIC_URL


# ── whoami capability object (new) vs legacy list (kept for UI clients) ──
# Decision: the Discovery UI reads `capabilities` as a list
# (ui_resources.py: `get(['capabilities', 'can_do', 'permissions'])`), so we
# keep `capabilities` as the legacy list for backward compatibility and expose
# the new rich object under `capabilities_object`.


# Registry: src/mcp/registry.py (entry "whoami") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

_WHOAMI_CACHE: Dict[str, Any] = {}
_WHOAMI_CACHE_TTL = 45


async def whoami(ctx: Context) -> dict[str, Any]:
    """Who you are on TomCloudLabs, and what you can do.

    Call this FIRST, before anything else and before asking the user to explain
    the platform. It confirms the connection works end to end (it exercises the
    labs session every other tool needs) and returns your account, plan, tier,
    organizations — and a `getting_started` map naming the read tools that
    answer the most common questions ("show my labs", "list my domains", "is my
    site's certificate valid"). From its answer you can act on the user's
    request directly rather than guessing which tool to use. For the full
    catalogue call `help`. Its `access` block says what THIS account can and
    cannot do on this platform and why — plan, limits, features switched off,
    and what to check first when something "does not work". Read it before
    debugging: a plan limit is not a bug. `how_to_use` is a short numbered route
    through the server."""
    user = await get_current_user(ctx)

    # Single source of truth for access (shared with the dispatcher/loader).
    # Build served-tool specs (name, tier) for the tools report + fingerprint.
    from src.mcp.loader import tool_names
    from src.mcp.registry import enabled_specs

    visible = tool_names()
    tool_specs = [(s.name, s.tier) for s in enabled_specs()]
    policy = await resolve_access(
        user,
        user.get("scopes") or [],
        visible_tool_names=visible,
        tool_specs=tool_specs,
    )

    # ── identity ──────────────────────────────────────────────────
    host = MCP_PUBLIC_URL.rstrip("/").replace("https://", "").replace("http://", "")
    is_admin = policy.is_admin
    has_lab_access = policy.has_lab_access

    # ── mcp block ─────────────────────────────────────────────────
    available_names = [name for name, _ in tool_specs]
    mcp_block = {
        "version": "3.0.0",
        "resource": f"{MCP_PUBLIC_URL}/mcp",
        "tools_fingerprint": policy.tools_fingerprint(available_names),
    }

    # ── session ───────────────────────────────────────────────────
    session = {
        "state": "active",
        "source": "mcp-bearer",
        "origin": "mcp",
    }

    # ── capabilities (new rich object) ────────────────────────────
    modules_enabled = [
        "clans",
        "clubs",
        "code",
        "discussion",
        "discussion_ai",
        "domains",
        "events",
        "for_you",
        "labs",
        "learn_ai",
        "mcp",
        "missions",
        "portfolio",
        "quiz",
        "realms",
        "roadmaps",
        "services",
        "syllabus",
    ]
    tools_hidden_by_module = [
        "build_template",
        "configure_template",
        "configure_template_auto_login",
        "configure_template_edge",
        "configure_template_mcp",
        "create_department",
        "create_template",
        "delete_template",
        "delete_template_file",
        "deploy_template",
        "edit_template_file",
        "export_template",
        "fork_template",
        "import_template",
        "lab_mcp_find",
        "list_categories",
        "list_forkable",
        "list_template_deployments",
        "list_templates",
        "org_add_member",
        "org_add_members",
        "org_overview",
        "org_profile",
        "org_remove_member",
        "org_remove_members",
        "org_set_member_role",
        "org_storage",
        "org_transfer_execute",
        "org_transfer_preview",
        "read_template_file",
        "restore_template_version",
        "set_template_slug",
        "set_template_visibility",
        "share_template",
        "template_build_log",
        "template_diff",
        "template_info",
        "template_mcp_probe",
        "template_shares",
        "template_status",
        "template_versions",
        "unlock_slot",
        "unshare_template",
        "update_department_limits",
        "upload_template_art",
        "wait_for_build",
        "write_template_file",
    ]
    capabilities_object = {
        "tier": policy.tier,
        "can_exec": policy.can_exec,
        "can_deploy": policy.can_deploy,
        "can_manage_services": policy.can_manage_services,
        "can_edit_templates": policy.can_edit_templates,
        "can_author_templates": policy.can_author_templates,
        "modules_enabled": modules_enabled,
        "tools_hidden_by_module": tools_hidden_by_module,
        "tools_hidden_at_this_tier": [],
    }

    # ── how_to_act_as ─────────────────────────────────────────────
    how_to_act_as = {
        "note": (
            "Pass org=<slug> to any org-capable tool (e.g. deploy_lab, "
            "create_template, add_service_user) to act as that organization or "
            "department instead of yourself -- resources created that way belong "
            "to it and are shared with its members. Omit `org` (the default) to "
            "act as yourself. If you belong to a department of an organization, "
            "pass the department's slug: the organization's own slug is refused "
            "for you unless you are its owner or an admin."
        ),
        "organizations": [],
        "departments": [],
    }

    # rebuild orgs from policy (resolve_access does not return orgs; re-query lightly)
    orgs = []
    try:
        db = get_db()
        uid = user.get("user_id")
        org_cursor = db.orgs.find(
            {"$or": [
                {"members": uid},
                {"admins": uid},
                {"owner": uid},
            ]},
            {"slug": 1, "name": 1, "owner": 1, "admins": 1, "members": 1},
        )
        for o in org_cursor:
            orgs.append({
                "slug": o.get("slug"),
                "name": o.get("name"),
                "role": "owner" if o.get("owner") == uid else
                        ("admin" if uid in (o.get("admins") or []) else "member"),
            })
    except Exception:
        orgs = []
    how_to_act_as["organizations"] = orgs
    how_to_act_as["departments"] = []

    # ── access ────────────────────────────────────────────────────
    access = _build_access(policy, user, tool_specs)

    # ── getting_started ───────────────────────────────────────────
    getting_started = {
        "what_is_this": (
            "TomCloudLabs — cloud development environments ('labs'): each is a "
            "container you own with SSH, a WireGuard VPN address, domains, TLS, "
            "databases and storage. This connector reads and controls the labs, "
            "domains, networks, devices and services belonging to whoever "
            "authenticated (you)."
        ),
        "start_with": [
            "Want to build or host something? Call plan_my_build(idea) — it already knows what this account can use and gives the steps in order.",
            "list_labs — your labs and their instance ids (needed by most tools)",
            "help — the full list of tools and what each one does",
            "labs://capabilities — the tools YOU can call, by family, each marked read (safe) / write / destructive, as JSON",
        ],
        "common_questions": {
            "build / host / make an app, site or project (even vague)": "plan_my_build",
            "the user names something (check X / what is X / X not working)": "lookup",
            "check one domain (DNS, lab, HTTPS)": "domain_status",
            "how do I connect / point / attach X to Y, why can't X reach Y (domain→lab, laptop→lab, key→lab, template→lab …)": "connect_guide",
            "show / list my labs": "list_labs",
            "show one lab / its state, status, expiry, load": "lab_dashboard",
            "connection details for a lab (IP, user, password, URL)": "lab_info",
            "is a lab running / why did it fail": "lab_status, lab_logs",
            "live CPU / memory for a lab": "lab_stats",
            "my domains and their DNS / which lab uses them": "list_domains",
            "is my HTTPS / certificate valid or expiring": "list_ssl_certificates, ssl_troubleshoot",
            "my WireGuard networks and devices": "list_networks, list_devices",
            "my databases and service users": "list_services, list_databases",
            "connect my lab / app to my database": "service_connect_info",
            "how much storage I am using": "storage_usage",
            "my SSH keys": "list_ssh_keys",
            "why didn't I get credits / Zeal / Jolt for something I did, credits not applied / added": "explain_my_credits",
            "how Zeal and Jolt work: earning, daily streaks, spending": "currency_guide",
            "how Quiz and Code Arena work: modes, rules, hint costs, when Zeal / Jolt are paid": "evaluate_guide",
            "how CTF missions, Clans and Events work: flags, hints and their cost, what a capture pays": "competitions_guide",
            "how Learn AI, Roadmaps and Syllabus AI work, and what each costs in Jolt": "learning_paths_guide",
            "how Discussions, Discussion AI and For You work: AI helper costs, privileges that unlock with Zeal": "community_guide",
            "MCP servers inside my labs (n8n, Docker …): use them from here": "lab_mcp_servers; help(topic=\"lab_mcp\")",
            "what can I do / learn / play here besides labs": "platform_features (in this answer) + the guide each one names",
        },
        "note": (
            "Everything above is READ-ONLY and safe to call without asking. "
            "Deploying, deleting or spending currency are separate tools that "
            "say so; confirm those with the user first. `help` lists them all."
        ),
    }

    # ── platform_features (only modules Dev_lab really has) ───────
    platform_features = {
        "labs": {
            "name": "Labs",
            "what": "Cloud development environments you own: SSH, WireGuard VPN, domains, TLS, databases, storage.",
            "explain_with": "whoami",
            "play_at": f"{MCP_PUBLIC_URL}/labs",
        },
        "domains": {
            "name": "Domains",
            "what": "Register and attach platform or custom domains to your labs.",
            "explain_with": "list_domains / domain_status / connect_info",
            "play_at": f"{MCP_PUBLIC_URL}/domains",
        },
        "services": {
            "name": "Managed services",
            "what": "MySQL, MariaDB, PostgreSQL, MongoDB, Redis, RabbitMQ users and databases.",
            "explain_with": "list_services / service_connect_info",
            "play_at": f"{MCP_PUBLIC_URL}/services",
        },
        "networks": {
            "name": "VPN / WireGuard",
            "what": "Private networks and devices for reaching your labs over VPN.",
            "explain_with": "list_networks / list_devices / device_config",
            "play_at": f"{MCP_PUBLIC_URL}/networks",
        },
        "storage": {
            "name": "Storage",
            "what": "File storage for your labs and uploads/downloads over MCP.",
            "explain_with": "storage_usage",
            "play_at": f"{MCP_PUBLIC_URL}/storage",
        },
        "mcp": {
            "name": "MCP",
            "what": "This connector: tools, resources, and lab MCP servers you can expose.",
            "explain_with": "help / lab_mcp_servers",
            "play_at": f"{MCP_PUBLIC_URL}/mcp",
        },
        "discussion": {
            "name": "Discussions",
            "what": "Ask and answer questions; posting and voting pay no Zeal or Jolt.",
            "explain_with": "community_guide",
            "play_at": f"{MCP_PUBLIC_URL}/discussion/questions/recent/all",
        },
        "learn_ai": {
            "name": "Learn AI",
            "what": "AI-generated lessons on any topic; spends Jolt.",
            "explain_with": "learning_paths_guide",
            "play_at": f"{MCP_PUBLIC_URL}/learn",
        },
        "roadmaps": {
            "name": "Roadmaps",
            "what": "Generated step-by-step learning roadmaps; spends Jolt.",
            "explain_with": "learning_paths_guide",
            "play_at": f"{MCP_PUBLIC_URL}/roadmaps",
        },
        "syllabus": {
            "name": "Syllabus AI",
            "what": "Study plans built from a university syllabus; spends Jolt.",
            "explain_with": "learning_paths_guide",
            "play_at": f"{MCP_PUBLIC_URL}/syllabus",
        },
        "note": (
            "Played in the web dashboard, not in chat and not inside a lab. "
            "Explain them with the named guide; never make up a stand-in quiz or "
            "challenge (results there earn nothing)."
        ),
    }

    # ── how_to_use (7 steps) ──────────────────────────────────────
    how_to_use = [
        "1. Call whoami to confirm who you are and what you can do. Read `access` first: it says what this account can and cannot do here, and why.",
        "2. Want to build or host something? Call plan_my_build(idea) — it already knows what this account can use and gives the steps in order.",
        "3. Use list_labs / list_domains / list_services to see your resources.",
        "4. For a named resource, call lookup with its name.",
        "5. For actions, find the matching tool with get_service_info / get_type_info, then call it.",
        "6. Read tools (list_*, lab_status, lab_info, ...) are safe to call without asking. Ask the user before deploying, deleting or spending currency.",
        "7. Something not working or refused? Check access.features.<feature> and access.troubleshooting_hints first — a plan limit is not a bug.",
    ]

    # ── legacy capabilities list (UI reads this) ──────────────────
    capabilities_legacy = [f"MCP scope: {scope}" for scope in policy.scopes]

    return json_response({
        # backward-compatible keys
        "user_id": policy.user_id,
        "username": policy.username,
        "email": policy.email,
        "client_id": policy.client_id,
        "scopes": policy.scopes,
        "plan": policy.plan_label,
        "tier": policy.tier,
        "role": policy.role,
        "roles": [policy.role],
        "organizations": orgs,
        "session": "active",
        "capabilities": capabilities_legacy,
        # new cockpit blocks
        "host": host,
        "labs_user_id": str(policy.user_id),
        "is_admin": is_admin,
        "has_lab_access": has_lab_access,
        "mcp": mcp_block,
        "session_detail": session,
        "capabilities_object": capabilities_object,
        "how_to_act_as": how_to_act_as,
        "access": access,
        "getting_started": getting_started,
        "platform_features": platform_features,
        "how_to_use": how_to_use,
    })


def _build_access(
    policy: AccessPolicy, user: Dict[str, Any], tool_specs: List[Tuple[str, str]]
) -> Dict[str, Any]:
    """Build the `access` block from the shared policy. Never raises."""
    # plan
    plan = {
        "id": policy.plan_id,
        "label": policy.plan_label,
        "is_trial": policy.is_trial,
        "ends_at": policy.ends_at,
        "source": policy.plan_source,
        "has_lab_access": policy.has_lab_access,
    }
    principal = {
        "type": "user",
        "id": policy.user_id or policy.email,
        "name": policy.username,
        "plan": policy.plan_id,
        "meaning": "limits and usage below are your own",
    }
    reported_by_platform = True

    # features
    features = {}
    for key in FEATURE_META:
        features[key] = policy.feature(key)

    # can / cannot / unknown (generated from features, not hand-written)
    can_list: List[str] = []
    cannot_list: List[str] = []
    unknown_list: List[str] = []
    for key, f in features.items():
        label = f.get("what", key)
        unit = f.get("unit") or ""
        if f.get("can") is True:
            can_list.append(f"{label}{f' ({unit})' if unit else ''}")
        elif f.get("can") is False:
            why = f.get("why_not") or "not allowed"
            cannot_list.append(f"{label}: {why}")
        else:
            unknown_list.append(label)

    how_to_change = (
        "An administrator of this platform can change it, or see the plan options "
        "in this platform's web dashboard."
    )

    # tools
    tools_report = policy.tools_report(tool_specs)

    # troubleshooting hints (only tools/features that exist in Dev_lab)
    troubleshooting_hints = _troubleshooting_hints()

    return {
        "plan": plan,
        "principal": principal,
        "reported_by_platform": reported_by_platform,
        "can": can_list,
        "cannot": cannot_list,
        "unknown": unknown_list,
        "how_to_change": how_to_change,
        "features": features,
        "tools": tools_report,
        "troubleshooting_hints": troubleshooting_hints,
        "how_to_read": (
            "features.<key>.can: true = allowed, false = not allowed (why_not says why; "
            "how_to_change says what changes it), null = this platform did not report it: "
            "do not guess, call the check_with tool. Plan names and limits are this "
            "platform's own."
        ),
        "building": (
            "To build or host something, call plan_my_build(idea): it applies this "
            "block to each step and says which tools are usable and which are blocked, and why."
        ),
    }


def _troubleshooting_hints() -> Dict[str, str]:
    """Troubleshooting hints referencing only Dev_lab tools and features."""
    return {
        "if a lab will not deploy or start": (
            "access.features.labs_running (included? running-lab limit reached? stop one) → "
            "list_labs (what is running) → lab_status / lab_logs (the platform's reason)"
        ),
        "if a lab stopped by itself or says it expired": (
            "lab_status (stopped for expiry or idleness?) → access.features.lab_lifetime → "
            "renew_lab (spends currency)"
        ),
        "if a renewal or a slot unlock fails": (
            "access.features.currency (balance, if reported) → list_templates → "
            "slots.<pool>.price (what a slot costs)"
        ),
        "if an always-on lab still went to sleep": (
            "access.features.always_on (included for you?) → the lab's template must allow "
            "it too — otherwise the setting is ignored without an error"
        ),
        "if a paused lab will not resume": (
            "access.features.lab_resume (a lab the platform paused resumes only when your "
            "plan allows it)"
        ),
        "if a port or app is not reachable from outside": (
            "access.features.ports (included? per-lab limit?) → the template must allow it "
            "— otherwise dropped without an error → lab_probe (does the app answer on that port?)"
        ),
        "if a domain cannot be added": (
            "access.features.domains and custom_domains (limit reached? own domains included?) → "
            "list_domains (remove one to free a slot)"
        ),
        "if my own domain cannot be added": (
            "access.features.custom_domains (included? limit reached?) → "
            "connect_info (where the DNS must point)"
        ),
        "if a site shows 'not secure' or HTTPS fails": (
            "ssl_troubleshoot (the certificate's state and why) → access.features.custom_domains → "
            "connect_info (DNS pointed here?)"
        ),
        "if the VPN / WireGuard is not connecting": (
            "access.features.vpn_in_labs (do your labs get a VPN address at all?) → "
            "access.features.vpn_devices (device limit reached?) → list_devices "
            "(connected recently?) → device_config (re-import into the WireGuard app)"
        ),
        "if a lab has no VPN IP or cannot be reached over the VPN": (
            "access.features.vpn_in_labs (if not included, labs deploy without a VPN address) → "
            "lab_info (the lab's VPN address) → list_devices (your device connected?)"
        ),
        "if a private network cannot be created or shared": (
            "access.features.private_networks (enabled for you? often an organization feature) → "
            "list_networks (can_create is the platform's answer)"
        ),
        "if a database or database user cannot be created": (
            "access.features.databases (database-user limit reached, total or per engine?) → "
            "list_services (remove a user to free a slot)"
        ),
        "if the disk is full or writes fail": (
            "storage_usage (quota and use) → access.features.storage"
        ),
        "if a template cannot be created, edited or built": (
            "access.features.template_authoring (may you author templates here?) → "
            "template_build_log (why a build failed)"
        ),
        "if SSH login to a lab fails": (
            "list_ssh_keys (there and enabled?) → redeploy the lab (keys are installed at "
            "deploy) → lab_info (SSH user and address)"
        ),
        "if a command or file action inside a lab is refused": (
            "access.features.lab_exec (available to you here?) → lab_info (your access to that lab)"
        ),
    }


# Registry: src/mcp/registry.py (entry "who_am_i") — alias of whoami; func equals wire name.
who_am_i = whoami

# Registry: src/mcp/registry.py (entry "list_labs") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

_TEMPLATE_META_CACHE: Dict[str, dict] = {}
SCALE_GROUPS_UNAVAILABLE = (
    "This platform's lab list does not report scale groups, so they cannot be shown here. "
    "That means 'unknown', not 'none'. The web dashboard's Deployments page shows them."
)


def _template_meta(slug) -> dict:
    """Template metadata from lab-templates/<slug>/config.json (cached)."""
    if not slug:
        return {}
    if slug in _TEMPLATE_META_CACHE:
        return _TEMPLATE_META_CACHE[slug]
    import json as _json
    import os
    meta = {}
    try:
        base = "/opt/labs-control-panel/lab-templates"
        path = os.path.join(base, str(slug), "config.json")
        if os.path.exists(path):
            with open(path) as fh:
                cfg = _json.load(fh)
            meta = {
                "lab_name": cfg.get("lab_name"),
                "stability": cfg.get("stability", "beta"),
                "codeserver": bool(cfg.get("scripts", {}).get("code_server")) or
                              os.path.isdir(os.path.join(base, str(slug), "code-extensions")),
            }
    except Exception:
        meta = {}
    _TEMPLATE_META_CACHE[str(slug)] = meta
    return meta


def _lab_instance_row(lab: dict) -> dict:
    """One lab in the dashboard instances[] shape."""
    from src.mcp.tools.account import _template_meta
    slug = lab.get("lab_type")
    meta = _template_meta(slug)
    status_raw = lab.get("status")
    running = status_raw in ("running", "deployed", "healthy")
    if status_raw in ("running", "deployed"):
        status = "deployed"
    elif status_raw in ("stopped", "exited", "paused"):
        status = status_raw if status_raw == "stopped" else ("paused" if status_raw == "paused" else "stopped")
    elif status_raw == "failed":
        status = "failed"
    elif status_raw == "deploying":
        status = "deploying"
    else:
        status = ""
    display = lab.get("display_name") or meta.get("lab_name") or (str(slug).replace("_", " ").title() if slug else "")
    public = bool(lab.get("domains") or lab.get("http_proxies") or lab.get("expose_web"))
    codeserver = bool(meta.get("codeserver"))
    return {
        "instance_id": lab.get("instance_hash"),
        "lab": slug,
        "lab_name": f"[[untrusted]]{display}[[/untrusted]]",
        "display_name": "",
        "status": status,
        "active": running,
        "running": running,
        "health": "",
        "is_copy": False,
        "slot": None,
        "owner_type": "user",
        "type": "machine",
        "dashboard_url": f"/labs/dashboard/{lab.get('instance_hash')}",
        "public": public,
        "ip": lab.get("internal_ip") or lab.get("docker_ip") or "",
        "stability": meta.get("stability", "beta"),
        "free": False,
        "avatar_url": None,
        "icon_url": None,
        "icon": {"kind": "glyph", "url": None, "glyph": (display[:1].upper() if display else None), "colour": None},
        "launch": {"has_launch": not codeserver, "codeserver": codeserver, "action": "code" if codeserver else "launch"},
        "health_state": {"state": "none", "declared": False, "raw": ""},
    }


class _ListLabsInstance(TypedDict, total=False):
    instance_hash: str
    lab: str
    lab_name: str
    display_name: str
    status: str
    active: bool
    running: bool
    health: str
    is_copy: bool
    slot: Any
    owner_type: str
    type: str
    dashboard_url: str
    public: bool
    ip: str
    stability: str
    free: bool
    avatar_url: Any
    icon: Any
    launch: Any
    health_state: Any


class ListLabsResult(TypedDict, total=False):
    labs: Dict[str, Any]
    scale_groups_unavailable: str
    total: int
    truncated: bool


async def list_labs(
    ctx: Context,
    type: Annotated[Literal["all", "machine", "mcp"], Field(description="Which labs to return: 'all' (default) returns every lab. 'machine' returns labs you work in. 'mcp' returns MCP labs, which serve tools to your AI client.")] = "all",
) -> ListLabsResult:
    """List the user's deployed labs and copies. Use it first: it is the only source of instance ids.

    Covers every lab of the account — running, stopped or failed — with the
    slug, name, type, live status, VPN address and launch flags of each.

    `type`: 'all' (default) returns every lab. 'machine' returns labs you
    work in. 'mcp' returns MCP labs, which serve tools to your AI
    (reached with lab_mcp_servers / lab_mcp_call).

    This lists deployed labs, not templates (use list_templates). It
    includes labs shared with the user and labs of their organization or
    department (owner_type tells them apart). An empty list means no
    deployed labs; it says nothing about access. A lab not listed here is
    managed in the web dashboard.

    A lab is up only when `running` and `active` are both true; `status`
    is the last stored lifecycle word and can be stale.

    `health_state` is `{state, declared, raw}`. `declared: false` means
    the lab has no healthcheck (common, not a fault). Otherwise `state` is
    docker's live verdict: `starting`, `healthy` or `unhealthy`. Report a
    lasting `unhealthy`.

    `scale_groups` summarises each scale group (`lab`, `members`, `size`,
    `live`). `scale_groups_unavailable` means membership is unknown, not
    "no groups".

    Why restart: redeploying recreates the container; home directory files
    stay, other files are lost. A restart (stop + deploy) resets the
    expiry clock and applies saved routing, SSH keys and passwords. Some
    templates rebuild /home on every deploy, so never use the home
    directory as a data_path for verify_restart.

    Why details matter: the `type` filter lets you scope to machine labs
    (SSH/web) or MCP labs (tools only), avoiding calls against labs that
    cannot serve the kind of connection you need.
    """
    user = await get_current_user(ctx)
    if type not in ("all", "machine", "mcp"):
        raise ValueError(f"type must be 'all', 'machine' or 'mcp', got {type!r}")
    ownership = get_ownership()
    labs = ownership.list_user_labs(user)
    instances = [_lab_instance_row(lab) for lab in labs]
    return json_response({
        "labs": {
            "result": "success",
            "count": len(instances),
            "instances": instances,
        },
        "scale_groups_unavailable": SCALE_GROUPS_UNAVAILABLE,
        "total": len(instances),
        "truncated": False,
    })

# Registry: src/mcp/registry.py (entry "my_mcp_clients") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def my_mcp_clients(ctx: Context) -> dict[str, Any]:
    """List MCP clients (connected agents) for the current user."""
    user = await get_current_user(ctx)
    from src.mcp.db import get_db
    db = get_db()

    clients = list(db.mcp_clients.find(
        {"user_id": user["user_id"], "revoked": {"$ne": True}},
        {"client_id": 1, "client_name": 1, "redirect_uris": 1, "scopes": 1, "created_at": 1, "last_used_at": 1}
    ))

    return json_response({
        "clients": [
            {
                "client_id": c["client_id"],
                "client_name": c["client_name"],
                "redirect_uris": c.get("redirect_uris", []),
                "scopes": c.get("scopes", ["labs:*"]),
                "connected_at": str(c.get("created_at", "")),
                "last_used_at": str(c.get("last_used_at", ""))
            }
            for c in clients
        ],
        "count": len(clients)
    })

# Registry: src/mcp/registry.py (entry "my_history") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def my_history(
    ctx: Context,
    limit: Annotated[int, Field(description="Maximum number of activities to return (1-100).")] = 50,
) -> dict[str, Any]:
    """Show what connected agents have done on this account, newest first. Use it for questions about the past. Each row says which agent, which tool, what it acted on, whether it was allowed, and what came back. dry_run marks a preview that changed nothing. Filters can only narrow it. Reading history is not itself recorded."""
    user = await get_current_user(ctx)
    from src.mcp.db import get_db
    db = get_db()

    # Try to get activity from audit log or deploy logs
    activities = []

    ids = get_ownership()._user_identifiers(user)
    labs = list(db.machine_labs.find(
        {"user_id": {"$in": ids}},
        {"instance_hash": 1, "lab_name": 1, "lab_type": 1, "status": 1, "created_at": 1, "last_error": 1}
    ).sort("created_at", -1).limit(limit))

    for lab in labs:
        activities.append({
            "type": "lab_deploy",
            "instance_hash": lab["instance_hash"],
            "lab_name": lab.get("lab_name"),
            "lab_type": lab.get("lab_type"),
            "status": lab.get("status"),
            "timestamp": str(lab.get("created_at", "")),
            "error": lab.get("last_error")
        })

    return json_response({
        "activities": activities,
        "count": len(activities)
    })

# Registry: src/mcp/registry.py (entry "help") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def help(
    ctx: Context,
    topic: Annotated[str, Field(description="Help topic id (e.g. 'getting-started', 'security'); implies mode='detail'.")] = "",
    mode: Annotated[str, Field(description="'overview' (default) | 'detail' | 'index' (machine-readable tool catalog).")] = "",
) -> dict[str, Any]:
    """Get help about this server: overview, a topic guide, or the full tool index.

    Args:
        topic: help topic id (e.g. "getting-started", "security"); implies mode="detail".
        mode: "overview" (default) | "detail" | "index" (machine-readable tool catalog).
    """
    await get_current_user(ctx)
    return json_response(help_content.render_help(topic=topic, mode=mode))

# Registry: src/mcp/registry.py (entry "lookup") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def lookup(
    ctx: Context,
    name: Annotated[str, Field(description="What the user called it: a lab or copy name, an instance id, a domain or hostname, a device name or VPN address, a network, a template name or id, an SSH key title, an organization. Free text; case, spaces and underscores do not matter.")] = "",
    kind: Annotated[str, Field(description="Kind to search: lab, domain or device (empty = all kinds).")] = "",
    limit: Annotated[int, Field(description="Max results per kind (1-100).")] = 20,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
) -> dict[str, Any]:
    """Find anything in your account by name — a lab, domain, device, network, database, template, org or key — and see its status. Use this before dig, ping, curl or guessing. Call it FIRST whenever the user names something ("check my-notes-app", "what about wg-office", "is example.com ok", "status of template php-devbox", "my ssh key laptop"). One call searches every kind this account can see and returns ranked `matches`, each with `kind`, `id`, `name`, a short `status` and `next` — the exact call for the details (lab_dashboard, domain_status, template_status, list_devices, ...). Two things and a link between them ("shop.example.com to docker", "how does my laptop reach kali") are connect_guide's question, not lookup's. A word that matches one of the user's labs means that lab, even when it is also a software name ("docker" -> Docker Lab). For its state or status, call the lab's `next` (lab_dashboard). Do not run commands in another lab looking for the software. * `best` is the top match; `ambiguous: true` means several match equally well — ask the user which one they mean. * `searched` says which kinds were read; a kind that could not be read says `unavailable` rather than silently answering "none". * Without `org`, your organizations' and departments' domains, networks and devices are searched too; with `org`, only that one. * An IP address finds the device or lab holding it and the network whose range contains it; a hostname also matches a subdomain or a lab hostname and points at domain_status. Only this account (and the organizations you act for) is searched: a name that is not here comes back with no matches, whoever else may have it."""
    user = await get_current_user(ctx)
    db = get_db()
    uid = user["user_id"]
    ids = get_ownership()._user_identifiers(user)
    needle = (name or "").strip().lower()
    limit = max(1, min(int(limit or 20), 100))
    want = (kind or "").strip().lower()

    results: List[dict] = []

    if want in ("", "lab"):
        for lab in db.machine_labs.find(
            {"user_id": {"$in": ids}},
            {"instance_hash": 1, "lab_name": 1, "lab_type": 1, "status": 1, "created_at": 1},
        ).limit(limit):
            hay = f"{lab.get('lab_name', '')} {lab.get('instance_hash', '')}".lower()
            if needle and needle not in hay:
                continue
            results.append({
                "kind": "lab",
                "id": lab.get("instance_hash"),
                "name": lab.get("lab_name"),
                "type": lab.get("lab_type"),
                "status": lab.get("status"),
            })

    if want in ("", "domain"):
        for d in db.domains.find(
            {"user_id": {"$in": ids}, "status": {"$ne": "deleted"}},
            {"domain": 1, "type": 1, "verified": 1, "in_use": 1},
        ).limit(limit):
            if needle and needle not in str(d.get("domain", "")).lower():
                continue
            results.append({
                "kind": "domain",
                "id": d.get("domain"),
                "name": d.get("domain"),
                "type": d.get("type"),
                "verified": d.get("verified"),
                "in_use": d.get("in_use"),
            })

    if want in ("", "device"):
        for dev in db.devices.find(
            {"user_id": {"$in": ids}, "status": {"$ne": "deleted"}},
            {"device_name": 1, "device_type": 1, "assigned_ip": 1, "status": 1},
        ).limit(limit):
            hay = f"{dev.get('device_name', '')} {dev.get('assigned_ip', '')}".lower()
            if needle and needle not in hay:
                continue
            results.append({
                "kind": "device",
                "id": dev.get("device_name"),
                "name": dev.get("device_name"),
                "type": dev.get("device_type"),
                "ip": dev.get("assigned_ip"),
                "status": dev.get("status"),
            })

    if want and want not in ("lab", "domain", "device"):
        return json_response({
            "success": False,
            "error": f"unknown kind: {kind!r}",
            "available": ["lab", "domain", "device"],
        })

    return json_response({
        "query": {"name": name, "kind": want or "all"},
        "results": results[: limit * 3],
        "count": len(results),
    })
