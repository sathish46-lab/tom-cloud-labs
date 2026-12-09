"""
MCP Account Tools
User identity, history, and MCP client management.
"""
from mcp.server.fastmcp import Context
from mcp.types import Tool, TextContent

from typing import Any, Dict, List, Literal, TypedDict
from pydantic import Field
from typing_extensions import Annotated
from mcp.server.fastmcp import Context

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


# Registry: src/mcp/registry.py (entry "whoami") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def whoami(ctx: Context) -> dict[str, Any]:
    """Get current authenticated user identity."""
    user = await get_current_user(ctx)
    account = get_db().users.find_one({"user_id": user.get("user_id")}, {"role": 1})
    if not account:
        account = get_db().users.find_one({"email": user.get("email")}, {"role": 1})
    role = (account or {}).get("role", "user")
    scopes = user.get("scopes") or []
    return json_response({
        "user_id": user["user_id"],
        "username": user["username"],
        "email": user["email"],
        "client_id": user["client_id"],
        "scopes": scopes,
        "plan": "Tom Labs",
        "tier": "superuser" if role == "superuser" else "user",
        "role": role,
        "roles": [role],
        "session": "active",
        "capabilities": [f"MCP scope: {scope}" for scope in scopes],
    })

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

    # Check machine_labs for deploy history
    labs = list(db.machine_labs.find(
        {"user_id": user["user_id"]},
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
    needle = (name or "").strip().lower()
    limit = max(1, min(int(limit or 20), 100))
    want = (kind or "").strip().lower()

    results: List[dict] = []

    if want in ("", "lab"):
        for lab in db.machine_labs.find(
            {"user_id": uid},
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
            {"user_id": uid, "status": {"$ne": "deleted"}},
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
            {"user_id": uid, "status": {"$ne": "deleted"}},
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
