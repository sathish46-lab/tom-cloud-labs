"""plan_my_build and connect_guide — discovery aids for this platform (Tom Labs).

plan_my_build walks an idea through the platform's build features and names the
exact tools available at each step, from the current registry and the
lab template catalogue. connect_guide reads the account's real resources and
answers how two of them connect, with each step's live status.
"""

import json
import os
from typing import Any, Annotated, Optional

from mcp.server.fastmcp import Context
from pydantic import Field

from src.mcp.deps import get_current_user
from src.mcp.ownership import get_ownership
from src.mcp.registry import TOOLS

TEMPLATE_DIR = "/opt/labs-control-panel/lab-templates"
STEP_ORDER = ["requirement", "where_it_runs", "domain", "services", "routing", "survive_redeploy", "deploy"]
STEP_TITLES = {
    "requirement": "What you need first",
    "where_it_runs": "Where it runs (template)",
    "domain": "Domain (optional public name)",
    "services": "Databases and brokers (optional)",
    "routing": "Routing and HTTPS",
    "survive_redeploy": "Survives redeploy",
    "deploy": "Deploy",
}
FUTURES = {
    "add_domain": "tool lands in the next parity batches; attach via the dashboard meanwhile",
    "list_services": "tool lands in the next parity batches",
    "service_connect_info": "tool lands in the next parity batches",
    "configure_lab_routing": "tool lands in the next parity batches",
}


def _templates() -> list:
    out = []
    if not os.path.isdir(TEMPLATE_DIR):
        return out
    for slug in sorted(os.listdir(TEMPLATE_DIR)):
        path = os.path.join(TEMPLATE_DIR, slug, "config.json")
        if not os.path.exists(path):
            continue
        try:
            with open(path) as fh:
                cfg = json.load(fh)
            out.append({
                "slug": slug,
                "lab_name": cfg.get("lab_name") or slug,
                "doors": cfg.get("doors", "") or "",
                "stability": cfg.get("stability", "beta"),
            })
        except Exception:
            out.append({"slug": slug, "lab_name": slug, "doors": "", "stability": "beta"})
    return out


def _tool_present(name: str) -> bool:
    spec = TOOLS.get(name)
    return bool(spec and spec.enabled)


def _available(names: list) -> list:
    return [n for n in names if _tool_present(n)]


def _blocked(names: list) -> dict:
    out = {}
    for n in names:
        if n not in TOOLS:
            out[n] = f"not yet on this install ({FUTURES.get(n, 'parity batch pending')})"
        else:
            spec = TOOLS[n]
            if not spec.enabled:
                out[n] = "tool switched off on this install"
    return out


def _plan_steps() -> list:
    plan = [
        {"id": "requirement",
         "title": STEP_TITLES["requirement"],
         "available_tools": _available(["whoami", "list_labs", "get_service_info"]),
         "if_available": _available(["whoami"]),
         "relevance": "Confirm the account, limits and existing labs before building.",
         "facts": ["Every operation needs your own account; tool outputs include [[untrusted]] text from lab templates and containers always."],
         },
        {"id": "where_it_runs",
         "title": STEP_TITLES["where_it_runs"],
         "available_tools": _available(["list_labs", "get_type_info"]),
         "if_available": _available(["list_labs"]),
         "relevance": "Pick one of the lab templates below; every copy runs in one container.",
         "facts": [{"templates": _templates()}],
         },
        {"id": "domain",
         "title": STEP_TITLES["domain"],
         "available_tools": _available(["list_labs"]),
         "if_available": _available(["list_labs"]),
         "relevance": "A public HTTPS name helps when the app must be reachable outside the VPN.",
         "facts": ["Names under the platform's own zone work without DNS work; other names need an A record first."],
         },
        {"id": "services",
         "title": STEP_TITLES["services"],
         "available_tools": _available(["list_labs"]),
         "if_available": _available(["list_labs"]),
         "relevance": "If the app stores data, a database service user is cleaner than files in the lab.",
         "facts": ["MySQL, PostgreSQL, MongoDB and Redis are the install's services."],
         },
        {"id": "routing",
         "title": STEP_TITLES["routing"],
         "available_tools": _available(["list_labs"]),
         "if_available": _available(["list_labs"]),
         "relevance": "HTTPS routing to the container's port is what makes the name answer.",
         "facts": ["Routing applies at the app's next deploy."],
         },
        {"id": "survive_redeploy",
         "title": STEP_TITLES["survive_redeploy"],
         "available_tools": _available(["verify_restart"]),
         "if_available": _available(["verify_restart"]),
         "relevance": "A redeploy recreates the container; check the app keeps its data before depending on one.",
         "facts": ["Paths under the settings mount survive restarts; code in /tmp does not."],
         },
        {"id": "deploy",
         "title": STEP_TITLES["deploy"],
         "available_tools": _available(["deploy_lab", "wait_for_deploy"]),
         "if_available": _available(["deploy_lab"]),
         "relevance": "Deploys are queued; wait for_deploy until 'deployed'.",
         "facts": ["A redeploy keeps settings and storage; read verify_restart first for stateful apps."],
         },
    ]
    for row in plan:
        blocked = []
        for name in (row["if_available"] or []):
            spec = TOOLS.get(name)
            if spec is None or not spec.enabled:
                blocked.append(name)
        row["blocked"] = blocked
    return plan


async def plan_my_build(
    ctx: Context,
    idea: Annotated[str, Field(description="What the user wants to build, in their own words, e.g. 'a notes app' or 'a site for my bakery'. Vague or misspelt is fine.")] = "",
    step: Annotated[str, Field(description="Optional. Only this step, to continue: an id (requirement, domain, services, where_it_runs, routing, survive_redeploy, deploy), a number, or words like 'database'. Empty = the whole plan.")] = "",
) -> dict[str, Any]:
    """START HERE when a user wants to BUILD or HOST something, even if the request is vague. Call it before deploying anything.

    Use it when the user describes an app, site or idea instead of an
    operation: 'build me an app', 'I want to host my project', 'make a
    todo app with login'.

    It already knows what THIS account can use. Returns:
    - your_access: plan, and which build features are allowed, with limits.
    - start_here: the first call to make now. then: the order after it.
    - steps: each with available_tools (callable now), blocked (tool, why not, what fixes it), if_blocked (an alternative the USER may choose), relevance to the idea (needed / ask the user / probably not needed), and important platform facts.

    Never call a blocked tool. Walk the steps with the user, show the real
    options from the listed tools, and let the user choose. Do not rank or
    pick for them.

    To continue with one step only, call again with step="services" (or any step id). The answer is small and names the next step.

    Planning is not the end: once the user confirms a step, carry it out
    with that step's tools; point to the web dashboard only after a refusal.

    Read-only: it deploys nothing and costs nothing.
    """
    user = await get_current_user(ctx)
    all_steps = _plan_steps()
    if step:
        chosen = [s for s in all_steps if s["id"] == step]
        if not chosen:
            return {"success": False,
                    "error": f"Unknown step '{step}'. Steps: {', '.join(s['id'] for s in all_steps)}."}
        row = chosen[0]
        return {"step": row["id"], "title": row["title"], "available_tools": row["available_tools"],
                "blocked": row["blocked"], "relevance": row["relevance"],
                "facts": row["facts"],
                "next": "Confirm to the user, then run step tools with execute_request."}
    first = all_steps[0]
    return {
        "your_access": {
            "plan": "Tom Labs", "tier": "superuser" if user.get("role") == "superuser" else "user",
            "feature_gates": {"build_features": True},
            "templates": [t["slug"] for t in _templates()],
        },
        "start_here": f"{first['available_tools'][0]}() first, then walk the steps below" if first["available_tools"] else "list_labs()",
        "then": [s["id"] for s in all_steps[1:]],
        "steps": all_steps,
        "idea": idea or None,
    }


GUIDE_IDS = ["domain_lab", "device_lab", "ssh_key_lab", "database_lab"]


def _db():
    from src.config import Config
    import pymongo
    cfg = Config()
    return pymongo.MongoClient(cfg.mongo_uri)[cfg.main_db]


def _my_devices(db, user):
    ownership = get_ownership()
    ids = ownership._user_identifiers(user)
    return list(db.devices.find({"$and": [{"$or": [
        {"email": user.get("email")}, {"user_id": {"$in": ids}},
    ]}, {"status": {"$ne": "deleted"}}]}))


def _find_lab(user, db, term):
    if not term:
        return None
    ownership = get_ownership()
    ids = ownership._user_identifiers(user)
    doc = db["machine_labs"].find_one({"instance_hash": term, "user_id": {"$in": ids}})
    if doc:
        return {"kind": "lab", "name": doc.get("lab_type") or "lab",
                "instance_id": doc["instance_hash"],
                "running": doc.get("status") in ("running", "deployed", "healthy")}
    return None


def _find_domain(user, db, term):
    if not term:
        return None
    doc = db["domains"].find_one({"domain": term, "user_id": user["user_id"]})
    if doc:
        return {"kind": "domain", "name": doc["domain"], "email": doc.get("email"),
                "verified": bool(doc.get("verified")), "in_use": bool(doc.get("in_use"))}
    return None


def _find_device(user, db, term=None):
    ownership = get_ownership()
    ids = ownership._user_identifiers(user)
    # Must be owned by the user AND not deleted
    base = {
        "$and": [
            {"$or": [
                {"email": user.get("email")},
                {"user_id": {"$in": ids}},
            ]},
            {"status": {"$ne": "deleted"}}
        ]
    }
    if term:
        # When looking up a specific device, it must also match the term
        base["$and"].append({"$or": [{"device_name": term}, {"assigned_ip": term}]})
    doc = db["devices"].find_one(base)
    if doc:
        return {"kind": "device", "name": doc.get("device_name") or "device",
                "device_id": str(doc["_id"]), "type": doc.get("device_type", "")}
    return None


def _find_ssh_key(user, db, term):
    if not term:
        return None
    doc = db["ssh_keys"].find_one({"title": term, "email": user.get("email")})
    if doc:
        return {"kind": "ssh_key", "name": doc.get("title") or "key", "key_id": str(doc["_id"])}
    return None


def _database(user, db, term):
    if not term:
        return None
    svc = db["mysql_users"].find_one({"username": term, "user_id": user["user_id"]})
    if svc:
        return {"kind": "database", "name": term, "service": "mysql"}
    return None


async def connect_guide(
    ctx: Context,
    from_: Annotated[str, Field(description="One side, in the user's words: a name (a lab like 'docker', a domain like 'shop.example.com', a device like 'work laptop', a network 'wg3', a template, an SSH key title, an org slug, a store app, 'mysql'), or just a kind: 'lab', 'domain', 'my laptop', 'vpn', 'ssh key', 'database', 'internet'. Order does not matter.")] = "",
    to: Annotated[str, Field(description="The other side, same rules. Omit it to list your candidates for the other side.")] = "",
    pair: Annotated[str, Field(description="Optional guide id when the two sides fit several guides, e.g. 'domain_lab', 'device_lab', 'ssh_key_lab'. connect_guide() with no arguments lists them all.")] = "",
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
) -> dict[str, Any]:
    """How two things connect
READ-ONLY
IDEMPOTENT
How two of your things connect — a domain to a lab, a laptop to a lab over the VPN, an SSH key to a lab, a template to a lab — with each step's live status and the next call. Use it for "how do I connect / attach / point / link / use X with Y", "why can't my X reach Y", "make my domain point to my lab", "put my laptop on the VPN", "share my network with …". Do not draw your own diagram and do not send the user to the dashboard for these: this reads the real state. Pass what the user said: connect_guide(from_="shop.example.com", to="docker"). Either side may be a name or just a kind ("lab", "my laptop"); a side you omit comes back as `candidates` to choose from. No arguments lists every guide. Returns `from` / `to` (the resources, as their dashboard cards), `steps` in order — each `done`, `todo`, `blocked` (with whoami's reason) or `unknown` — `next_call`, `warnings` and `other_guides`. It changes nothing. A `next_call` with `writes: true` changes the account: confirm with the user before making it.
    """
    user = await get_current_user(ctx)
    db = _db()
    email = user.get("email")
    if not from_ and not to:
        guides = [
            {"id": "domain_lab", "title": "Point a domain at a lab",
             "from": "domain", "to": "lab",
             "summary": "A domain serves a lab once it is in your account, verified, attached to the lab's port and the lab has been deployed since.",
             "call": {"tool": "connect_guide", "args": {"pair": "domain_lab"}, "writes": False}},
            {"id": "lab_internet", "title": "Make a lab reachable from the internet",
             "from": "lab", "to": "internet",
             "summary": "Without a domain of your own, a lab is public through a route under this platform's own zones, saved with configure_lab_routing and made live by a deploy.",
             "call": {"tool": "connect_guide", "args": {"pair": "lab_internet"}, "writes": False}},
            {"id": "certificate_domain", "title": "HTTPS for a domain",
             "from": "certificate", "to": "domain",
             "summary": "A certificate is issued automatically once the domain is verified, attached to a lab and that lab has been deployed.",
             "call": {"tool": "connect_guide", "args": {"pair": "certificate_domain"}, "writes": False}},
            {"id": "device_lab", "title": "Reach a lab from your device over the VPN",
             "from": "device", "to": "lab",
             "summary": "A device reaches a lab when it is connected to the VPN on a network the lab has joined, and the lab runs with an address on it.",
             "call": {"tool": "connect_guide", "args": {"pair": "device_lab"}, "writes": False}},
            {"id": "device_network", "title": "Put a device on a private network",
             "from": "device", "to": "network",
             "summary": "A device joins one network when it is added; to move it, add a new device on the other network.",
             "call": {"tool": "connect_guide", "args": {"pair": "device_network"}, "writes": False}},
            {"id": "network_lab", "title": "Attach a private network to a lab",
             "from": "network", "to": "lab",
             "summary": "A lab joins the networks saved in its runtime settings on its next deploy.",
             "call": {"tool": "connect_guide", "args": {"pair": "network_lab"}, "writes": False}},
            {"id": "network_member", "title": "Share a network with someone",
             "from": "network", "to": "member",
             "summary": "The owner of a private network grants 'use' to a user, team, organization or department; they then add their own devices on it.",
             "call": {"tool": "connect_guide", "args": {"pair": "network_member"}, "writes": False}},
            {"id": "network_organization", "title": "Make an organization's labs join a network by default",
             "from": "network", "to": "organization",
             "summary": "An organization or department sets default networks; its labs join them on their next deploy.",
             "call": {"tool": "connect_guide", "args": {"pair": "network_organization"}, "writes": False}},
            {"id": "lab_lab", "title": "Let two labs talk to each other",
             "from": "lab", "to": "lab",
             "summary": "Two labs reach each other over a VPN network they both joined, at the other lab's address on that network.",
             "call": {"tool": "connect_guide", "args": {"pair": "lab_lab"}, "writes": False}},
            {"id": "ssh_key_lab", "title": "SSH into a lab with your key",
             "from": "ssh_key", "to": "lab",
             "summary": "Enabled keys are installed into a lab's authorized_keys when it is deployed; a lab can narrow which keys it takes.",
             "call": {"tool": "connect_guide", "args": {"pair": "ssh_key_lab"}, "writes": False}},
            {"id": "template_lab", "title": "Run your template as a lab",
             "from": "template", "to": "lab",
             "summary": "A template is configured, built, then deployed; later builds reach a running lab only when it is redeployed.",
             "call": {"tool": "connect_guide", "args": {"pair": "template_lab"}, "writes": False}},
            {"id": "lab_template", "title": "Make your own editable template from a lab",
             "from": "lab", "to": "template",
             "summary": "Forking copies a lab's definition into a private draft template you own; it must build before it deploys.",
             "call": {"tool": "connect_guide", "args": {"pair": "lab_template"}, "writes": False}},
            {"id": "template_member", "title": "Share a template with someone",
             "from": "template", "to": "member",
             "summary": "A built, non-alpha template is shared with a user, team, organization or department with a role.",
             "call": {"tool": "connect_guide", "args": {"pair": "template_member"}, "writes": False}},
            {"id": "member_organization", "title": "Add someone to an organization or department",
             "from": "member", "to": "organization",
             "summary": "An organization admin adds members; members act for it with org=<slug>.",
             "call": {"tool": "connect_guide", "args": {"pair": "member_organization"}, "writes": False}},
            {"id": "member_lab", "title": "Give an organization member a lab",
             "from": "member", "to": "lab",
             "summary": "Labs owned by an organization are visible to its members; a lab is org-owned when it is deployed while acting as the organization.",
             "call": {"tool": "connect_guide", "args": {"pair": "member_lab"}, "writes": False}},
            {"id": "service_lab", "title": "Connect a database or service to a lab",
             "from": "service", "to": "lab",
             "summary": "Managed databases, caches and brokers answer from inside every lab; the service connection tool gives the endpoint and your service users.",
             "call": {"tool": "connect_guide", "args": {"pair": "service_lab"}, "writes": False}},
            {"id": "service_device", "title": "Reach a database from your own machine",
             "from": "service", "to": "device",
             "summary": "Only the services this install publishes answer from outside a lab; the service connection tool says which.",
             "call": {"tool": "connect_guide", "args": {"pair": "service_device"}, "writes": False}},
            {"id": "storage_lab", "title": "Where a lab keeps its data",
             "from": "storage", "to": "lab",
             "summary": "Only the home directory (and the template's declared mount) survives a redeploy; everything else is rebuilt.",
             "call": {"tool": "connect_guide", "args": {"pair": "storage_lab"}, "writes": False}},
            {"id": "workspace_lab", "title": "Work on a project inside a lab from this chat",
             "from": "workspace", "to": "lab",
             "summary": "A workspace pins a lab and a directory for the conversation.",
             "call": {"tool": "connect_guide", "args": {"pair": "workspace_lab"}, "writes": False}},
            {"id": "mcp_client_account", "title": "Connect an AI assistant to your labs",
             "from": "mcp_client", "to": "lab",
             "summary": "Add this platform's connector URL in the assistant and sign in; it then acts for your account.",
             "call": {"tool": "connect_guide", "args": {"pair": "mcp_client_account"}, "writes": False}},
            {"id": "code_editor_lab", "title": "Open a lab's browser code editor",
             "from": "code_editor", "to": "lab",
             "summary": "Labs whose template ships the editor serve it at a generated address, or at a domain of yours.",
             "call": {"tool": "connect_guide", "args": {"pair": "code_editor_lab"}, "writes": False}},
            {"id": "scale_group_domain", "title": "Serve a domain from several replicas",
             "from": "scale_group", "to": "domain",
             "summary": "Replicas of a lab in one scale group share one route; a domain on the group's HTTP proxy reaches every replica.",
             "call": {"tool": "connect_guide", "args": {"pair": "scale_group_domain"}, "writes": False}},
            {"id": "port_lab", "title": "Publish a raw TCP port from a lab",
             "from": "port", "to": "lab",
             "summary": "A TCP port (a database, SSH) is published on a random host port, or routed by TLS name on a domain.",
             "call": {"tool": "connect_guide", "args": {"pair": "port_lab"}, "writes": False}},
            {"id": "process_domain", "title": "Make the app you started answer on your domain",
             "from": "process", "to": "domain",
             "summary": "The process must listen on the port the domain is routed to.",
             "call": {"tool": "connect_guide", "args": {"pair": "process_domain"}, "writes": False}},
        ]
        return {"state": "menu", "guides": guides, "count": len(guides),
                "next": "Name the two things: connect_guide(from_='<a name or kind>', to='<a name or kind>'), e.g. from_='example.com', to='docker'.",
                "acting_as": email or "you"}

    def find(term):
        return (_find_lab(user, db, term) or _find_domain(user, db, term)
                or _find_device(user, db, term) or _find_ssh_key(user, db, term)
                or _database(user, db, term))

    a, b = find(from_), find(to)
    if a is None or b is None:
        missing = [f for f, v in (("from", a), ("to", b)) if v is None]
        ownership = get_ownership()
        my_labs = ownership.list_user_labs(user)
        my_devices = _my_devices(db, user)
        return {"assigned": {"from_": from_ or None, "to": to or None},
                "candidates_note": f"Could not resolve {missing} as one of your resources.",
                "candidates_kinds": ["lab", "domain", "device", "ssh key", "database"],
                "assignable_resources": {"labs": [
                    {"instance_id": d["instance_hash"], "name": d.get("lab_type")}
                    for d in my_labs],
                    "domains": [d["domain"] for d in db["domains"].find({"user_id": user["user_id"]}, {"domain": 1})],
                    "devices": [d.get("device_name", str(d["_id"])) for d in my_devices],
                    "ssh_keys": [d.get("title", str(d["_id"])) for d in db["ssh_keys"].find({"email": user.get("email")}, {"title": 1})]}}

    pair_id = f"{a['kind']}_{b['kind']}" if a["kind"] != b["kind"] else f"{a['kind']}_{b['kind']}"
    if pair_id == "domain_lab":
        steps = [
            {"id": "domain_registered", "state": "done" if a.get("verified") else "todo",
             "detail": "The domain exists in your account." if a.get("verified") else "The domain is not yet in your account or not DNS-verified.",
             "tool": {"tool": "domain_status", "args": {"domain": a["name"]}}},
            {"id": "dns_points_here", "state": "done" if a.get("verified") else "blocked",
             "detail": "The DNS A record points to the platform edge." if a.get("verified") else "Add an A record for the domain pointing at this install's ingress IP, then re-register.",
             "tool": {"tool": "domain_status", "args": {"domain": a["name"]}}},
            {"id": "attach_to_lab", "state": "todo" if a.get("in_use") is False else "done",
             "detail": ("Attach the domain to lab so the next deploy serves HTTPS through it."
                        if not a.get("in_use") else f"Domain currently in use."),
             "tool": {"tool": "configure_lab_routing", "args": {"lab": b["name"], "domains": [a["name"]], "public": True}}},
            {"id": "deploy_lab", "state": "done" if b.get("running") else "todo",
             "detail": "Lab is running; routing applies at the next deploy otherwise.",
             "tool": {"tool": "deploy_lab", "args": {"lab": b["name"]}}},
        ]
        done = [s for s in steps if s["state"] == "done"]
        next_call = [s for s in steps if s["state"] != "done"][0] if done != steps else None
        return {"pair": pair_id, "from": a, "to": b, "steps": steps,
                "next_call": next_call or {"tool": "domain_status", "args": {"domain": a["name"]}},
                "warnings": ["Routing applies on the next deploy; nothing answers publicly until the lab has been deployed at least once."]}
    if pair_id == "device_lab" or pair_id == "lab_device":
        steps = [
            {"id": "device_exists", "state": "done" if a["kind"] == "device" else "todo",
             "tool": {"tool": "add_device", "args": {"name": from_ or "work laptop", "type": "Laptop"}}},
            {"id": "install_config", "state": "todo",
             "tool": {"tool": "device_config", "args": {"device_id": a.get("device_id") if a else ""}},
             "detail": "Save the returned .conf into the device's WireGuard client."},
            {"id": "lab_reachable", "state": "done" if b.get("running") else "blocked",
             "detail": "The lab must be running; deploy_lab brings it back." if not b.get("running") else "Connect by the lab's internal address from the device.",
             "tool": {"tool": "deploy_lab", "args": {"lab": b["name"]}}},
        ]
        return {"pair": "device_lab", "from": a, "to": b, "steps": steps,
                "next_call": steps[1] if a.get("device_id") else steps[0]}
    if pair_id == "ssh_key_lab":
        steps = [
            {"id": "key_in_account", "state": "done" if a["kind"] == "ssh_key" else "todo",
             "tool": {"tool": "add_ssh_key", "args": {"public_key": "<paste the .pub file contents>"}}},
            {"id": "deployed_labs_get_key", "state": "done" if b.get("running") else "todo",
             "detail": "Keys install at deploy time; running labs need a redeploy.",
             "tool": {"tool": "deploy_lab", "args": {"lab": b["name"]}}},
        ]
        return {"pair": pair_id, "from": a, "to": b, "steps": steps, "next_call": steps[0]}
    if pair_id == "lab_database" or pair_id == "database_lab":
        steps = [
            {"id": "service_user", "state": "todo",
             "detail": "Create the service user; the platform picks a password once and stores it.",
             "tool": {"tool": "add_service_user", "args": {"service": "mysql", "username": "appsvc", "password": "<agree with the user first>"}}},
            {"id": "create_database", "state": "todo",
             "tool": {"tool": "create_database", "args": {"service": "mysql", "username": "appsvc", "name": "app"}}},
            {"id": "connection_info", "state": "todo",
             "tool": {"tool": "service_connect_info", "args": {"service": "mysql", "username": "appsvc"}}},
            {"id": "lab_running", "state": "done" if b.get("running") else "todo",
             "tool": {"tool": "deploy_lab", "args": {"lab": b["name"]}}},
        ]
        return {"pair": pair_id, "from": a, "to": b, "steps": steps, "next_call": steps[0]}
    known = ", ".join(GUIDE_IDS)
    return {"pair": pair_id, "from": a, "to": b,
            "error": f"No how-to guide for '{a['kind']}' to '{b['kind']}' in this install yet. Known guides: {known}."}
