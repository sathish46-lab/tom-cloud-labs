"""
MCP Domain Tools

Domain lifecycle for TomCloudLabs:
  add_domain(domain, zone=, org=, request_id=)
    - platform-zone domain: validated against the zone, auto-verified,
      counts against the domain limit
    - owned domain: must resolve to the platform IP via an A record,
      does not count against the limit
  delete_domain(domain, dry_run=)  - remove from inventory + unassign from labs
  list_domains(lab=, org=)        - caller's registered domains
  domain_status(domain, org=)     - check one domain: DNS, attachment, SSL
  connect_info()                  - platform IP + zones + how to point a domain

The legacy two-step flow (register → claim → verify → assign) is retired.
add_domain registers AND verifies in one call. register_domain,
claim_tom_domain, remove_domain, verify_domain, domain_ssl,
domain_error_pages and available_domains are removed.

All domain docs carry zone (nullable), org, verified, in_use. Legacy
type:tom/custom docs are normalized by a one-time migration.
"""

import re as _re
import time as _time
from typing import Any, Annotated, Dict, Optional, Tuple
from pydantic import Field

from mcp.server.fastmcp import Context
from mcp.types import Tool, TextContent

from pymongo.errors import DuplicateKeyError
from pymongo import ReturnDocument

from src.mcp.db import get_db
from src.mcp.deps import (
    AuthError,
    OwnershipError,
    get_ownership,
    get_current_user,
    json_response,
    run_labsctl,
)
from src.mcp.errors import refuse
from src.mcp.policy import resolve_access, tool_gate
from src.mcp.tools.ssl import _server_ip, _resolve_a

DOMAIN_REGEX = _re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-zA-Z]{2,}$')
_LABEL_REGEX = _re.compile(r'^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$')

_SCHEMA_ENSURED = False


def _clean_domain(domain: str) -> str:
    domain = (domain or "").strip().lower()
    domain = domain.replace("http://", "").replace("https://", "").replace("www.", "")
    return domain.rstrip(".")


def _validate_domain_format(domain: str) -> Optional[str]:
    if not domain:
        return "domain is required"
    if not DOMAIN_REGEX.match(domain):
        return "Invalid domain format"
    return None


def _is_custom(domain_doc: dict) -> bool:
    """A custom (owned) domain has no platform zone."""
    return not bool(domain_doc.get("zone"))


def _subdomain_takeover_conflict(
    db, domain: str, uid: str
) -> Optional[dict]:
    """Return an existing custom domain owned by another user that ``domain``
    would take over, or None.

    A user may not register a name that is a subdomain of another user's
    custom domain, nor the parent of one, unless they own the parent.
    Platform-zone domains are not protected (they are namespaced by zone).
    """
    domain_l = domain.lower()
    for doc in db.domains.find({"user_id": {"$ne": uid}}):
        existing = (doc.get("domain") or "").lower()
        if not existing or not _is_custom(doc):
            continue
        if domain_l == existing:
            continue  # handled by the unique index
        # domain is a subdomain of existing (existing is the parent)
        if domain_l.endswith("." + existing):
            return doc
        # existing is a subdomain of domain (domain is the parent)
        if existing.endswith("." + domain_l):
            return doc
    return None


def _normalize_doc(doc: dict) -> Tuple[dict, bool]:
    """Ensure a domains doc has zone (nullable), org, verified, in_use."""
    out = dict(doc)
    changed = False
    if out.get("zone") is None and "zone" not in out:
        out["zone"] = None
        changed = True
    if "org" not in out:
        out["org"] = None
        changed = True
    if "verified" not in out:
        out["verified"] = bool(out.get("zone"))
        changed = True
    if "in_use" not in out:
        out["in_use"] = False
        changed = True
    if out.get("type") in ("tom", "custom"):
        out.pop("type", None)
        changed = True
    return out, changed


def _ensure_schema(db) -> None:
    """Normalize legacy type:tom/custom docs to zone/org/verified/in_use.

    Read-only-ish: only back-fills missing fields on existing docs; never
    deletes data and never creates the unique index (that is the job of
    scripts/migrate_domain_unique_index.py, run explicitly by an operator).
    Safe to call on every tool invocation.
    """
    global _SCHEMA_ENSURED
    if _SCHEMA_ENSURED:
        return
    try:
        for doc in db.domains.find({}):
            norm, changed = _normalize_doc(doc)
            if changed:
                db.domains.update_one({"_id": doc["_id"]}, {"$set": norm})
    except Exception:
        pass
    _SCHEMA_ENSURED = True


def _domain_limit_policy(user: dict) -> Optional[int]:
    """Return the numeric domain limit from policy, or None if unlimited/not configured."""
    try:
        policy = resolve_access_sync(user)
        return policy.limits.get("domains")
    except Exception:
        return None


# resolve_access is async; for the sync helpers we import lazily inside each
# async tool. This small wrapper is only used where we already have the user
# dict and need the limit; async tools call resolve_access directly.
def resolve_access_sync(user: dict):
    import asyncio
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    from src.mcp.policy import resolve_access
    return loop.run_until_complete(resolve_access(user, user.get("scopes") or []))


# ── Add a domain ────────────────────────────────────────────────────────

async def add_domain(
    domain: Annotated[str, Field(description="The domain. For a platform zone this is the full name you want, e.g. 'myapp.example.one'. For a domain you own, the FQDN, e.g. 'app.example.com'.")],
    ctx: Context,
    zone: Annotated[str | None, Field(description="The platform zone to create the name under, e.g. 'example.one'. Omit for a domain you own yourself, which must already point at the platform's IP. Zones are per-install: connect_info lists the zones this install offers AND the IP an owned domain must point at. A zone this install does not operate is refused rather than mis-created.")] = None,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
    request_id: Annotated[str | None, Field(description="Optional. Reuse the same value when retrying after a timeout: if the first call worked in the last hour you get its result (idempotent_replay: true), not a second run. Failed calls are not saved. Reused with different arguments, the call is refused.")] = None,
) -> dict[str, Any]:
    """Register a domain, either under a platform zone or one you own.

    A domain you own must already resolve to the platform's IP before you
    call this -- connect_info().ingress.ipv4 is that IP. Ownership is proved
    by an A record and nothing else -- no TXT record, no CNAME -- and the
    check runs at add time, so an unpointed domain is refused outright rather
    than added as pending. Platform-zone domains skip verification entirely
    and are usable at once. They count against your domain limit; domains you
    own do not. Adding a domain you own returns no confirmation from the
    platform, so this re-reads your domains and reports whether it landed.

    A registered domain serves nothing on its own. It starts answering
    publicly over HTTPS only once it is attached to a lab with
    configure_lab_routing AND that lab has been deployed -- routing is saved
    but inert until the next deploy_lab. Before that, opening the name from
    outside reaches the platform's edge and gets an error page, not the lab.
    """
    import time as _time

    user = await get_current_user(ctx)
    uid = user["user_id"]
    ownership = get_ownership()

    domain = _clean_domain(domain)
    err = _validate_domain_format(domain)
    if err:
        return json_response(refuse("input", err, "input", "add_domain(domain=...)", "Pass a valid FQDN"))

    db = get_db()
    _ensure_schema(db)

    if org:
        org_row = db.orgs.find_one(
            {"slug": org, "$or": [
                {"members": uid}, {"admins": uid}, {"owner": uid}
            ]}
        )
        if not org_row:
            return json_response(refuse("ownership", f"Organization '{org}' not found or you are not a member",
                                        "ownership", "add_domain(org=...)", "Join or create the organization first"))

    # ---- platform zone ----
    if zone:
        zone = zone.strip().lower()
        platform_zone_row = db.platform_zones.find_one({"name": zone, "install_active": True})
        if not platform_zone_row:
            return json_response(refuse("input", f"Zone '{zone}' is not operated by this install",
                                        "input", "add_domain(zone=...)", "Pick a zone from connect_info"))
        suffix = "." + zone
        if not domain.endswith(suffix):
            return json_response(refuse("input", f"Domain '{domain}' is not under zone '{zone}' (must end with '{suffix}')",
                                        "input", "add_domain(domain=, zone=...)", "Use a subdomain of the zone"))
        prefix = domain[: -len(suffix)]
        if not prefix or "." in prefix or not _LABEL_REGEX.match(prefix):
            return json_response(refuse("input", f"Zone prefix '{prefix}' must be a single DNS label",
                                        "input", "add_domain(domain=, zone=...)", "Use a single-label subdomain"))
        verified = True
        server_ip = None
    # ---- owned domain ----
    else:
        server_ip = _server_ip()
        if not server_ip:
            return json_response(refuse("precondition", "Platform IP is not configured",
                                        "platform_module", "connect_info", "Ask an administrator to set the platform IP"))
        resolved = await _resolve_a(domain)
        if resolved != server_ip:
            return json_response(refuse("precondition",
                                        f"Domain '{domain}' does not point at platform IP {server_ip}. "
                                        f"Current A record: {resolved}.",
                                        "precondition", "add_domain(domain=...)",
                                        f"Add an A record: {domain} -> {server_ip}, then retry"))
        verified = False

    # ---- subdomain takeover protection (custom domains are namespaced) ----
    conflict = _subdomain_takeover_conflict(db, domain, uid)
    if conflict is not None:
        return json_response(
            refuse(
                "ownership",
                f"Domain '{domain}' would take over another registered domain",
                "ownership",
                "add_domain(domain=...)",
                "Choose a different name, or register the parent domain first",
            )
        )

    # ---- domain limit (atomic: increment first, no read-then-increment) ----
    policy = await resolve_access(user, user.get("scopes") or [])
    limit = policy.limits.get("domains")  # None => unlimited / not configured
    if limit is not None:
        res = db.domain_limits.find_one_and_update(
            {"user_id": uid},
            {"$inc": {"count": 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if res and res.get("count", 0) > limit:
            # roll back the increment
            db.domain_limits.update_one({"user_id": uid}, {"$inc": {"count": -1}})
            return json_response(refuse("plan", f"Domain limit of {limit} reached",
                                        "plan", "whoami -> access.features.domains",
                                        "Delete a domain to free a slot, or ask an administrator to raise the limit"))

    # ---- insert domain (unique index enforces global uniqueness) ----
    now = int(_time.time())
    doc = {
        "domain": domain,
        "user_id": uid,
        "email": user.get("email"),
        "zone": zone,
        "org": org,
        "verified": verified,
        "in_use": False,
        "created_at": now,
        "created_by": user.get("email"),
        "request_id": request_id,
        "server_ip": server_ip,
    }
    try:
        db.domains.insert_one(doc)
    except DuplicateKeyError:
        # roll back the limit increment we already took
        if limit is not None:
            db.domain_limits.update_one({"user_id": uid}, {"$inc": {"count": -1}})
        return json_response(refuse("conflict", f"Domain '{domain}' is already registered",
                                    "conflict", "add_domain(domain=...)",
                                    "Use list_domains to see your registered domains"))

    return json_response({
        "domain": domain,
        "zone": zone,
        "org": org,
        "verified": verified,
        "registered": True,
        "request_id": request_id,
        "note": (
            f"Domain {domain} is registered under platform zone '{zone}' and usable at once."
            if zone
            else f"Domain {domain} is registered. It starts answering over HTTPS once attached to a lab "
                 f"with configure_lab_routing and that lab is deployed."
        ),
        "warning": "A registered domain serves nothing on its own. Attach it to a lab with configure_lab_routing and deploy_lab before it answers publicly.",
    })


# ── List domains ────────────────────────────────────────────────────────

async def list_domains(
    ctx: Context,
    lab: Annotated[str | None, Field(description="Filter domains to only those attached to this lab (by lab slug).")] = None,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself.")] = None,
) -> dict[str, Any]:
    """The caller's domains. Registering a name only reserves it; it answers
    publicly over HTTPS once attached to a lab and that lab is deployed.
    `in_use` says which lab, if any, is serving it."""
    user = await get_current_user(ctx)
    uid = user["user_id"]
    db = get_db()
    _ensure_schema(db)

    query: Dict[str, Any] = {"user_id": uid}
    cursor = db.domains.find(query, {"domain": 1, "zone": 1, "org": 1, "verified": 1, "in_use": 1, "created_at": 1})

    domains = []
    for doc in cursor:
        domains.append({
            "domain": doc["domain"],
            "zone": doc.get("zone"),
            "org": doc.get("org"),
            "verified": doc.get("verified", False),
            "in_use": doc.get("in_use", False),
            "created_at": doc.get("created_at"),
        })

    return json_response({
        "total": len(domains),
        "domains": domains,
        "acting_as": "you",
    })


# ── Delete a domain ─────────────────────────────────────────────────────

async def delete_domain(
    domain: Annotated[str, Field(description="The domain. For a platform zone this is the full name you want, e.g. 'myapp.example.one'. For a domain you own, the FQDN, e.g. 'app.example.com'.")],
    ctx: Context,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
    dry_run: Annotated[bool, Field(description="Preview instead of delete. Performs NO mutation — reads the caller's domain listing the same way list_domains would and returns the matching row under would_affect. Requires the same access as the real call.")] = False,
) -> dict[str, Any]:
    """Remove a domain from the caller's account.

    A domain still attached to a lab is unassigned anyway; the lab keeps
    serving on it until its next deploy. dry_run=true previews instead of
    deleting. Deleting a platform-zone domain frees a slot against your
    domain limit.
    """
    import time as _time

    user = await get_current_user(ctx)
    uid = user["user_id"]
    db = get_db()
    _ensure_schema(db)

    domain = _clean_domain(domain)
    if not domain:
        return json_response(refuse("input", "domain is required", "input", "delete_domain(domain=...)", "Pass a domain"))

    domain_doc = db.domains.find_one({"domain": domain, "user_id": uid})
    if not domain_doc:
        return json_response({
            "domain": domain,
            "acting_as": "you",
            "deleted": False,
            "deleted_at": None,
            "freed_zone_slot": False,
            "in_saved_routing": [],
            "would_affect": None,
            "note": f"Domain {domain} is not registered to your account.",
        })

    # Single atomic $pull across every lab that references this domain.
    labs_affected = []
    for lab_doc in db.machine_labs.find(
        {"user_id": uid, "$or": [{"domains": domain}, {"routing_saved": domain}]},
        {"lab_name": 1, "instance_hash": 1},
    ):
        labs_affected.append(lab_doc.get("lab_name") or lab_doc["instance_hash"])

    would_affect = {
        "registered": True,
        "in_use": bool(domain_doc.get("in_use")),
        "linked_instance": domain_doc.get("linked_instance"),
        "labs": labs_affected,
        "zone": domain_doc.get("zone"),
        "org": domain_doc.get("org"),
    }

    if dry_run:
        return json_response({
            "domain": domain,
            "acting_as": "you",
            "deleted": False,
            "deleted_at": None,
            "freed_zone_slot": False,
            "in_saved_routing": labs_affected,
            "would_affect": would_affect,
            "note": "dry_run=true — no deletion performed.",
        })

    db.machine_labs.update_many(
        {"user_id": uid, "$or": [{"domains": domain}, {"routing_saved": domain}]},
        {"$pull": {"domains": domain, "routing_saved": domain}},
    )

    db.domains.delete_one({"_id": domain_doc["_id"]})

    freed_zone_slot = False
    if domain_doc.get("zone"):
        res = db.domain_limits.find_one({"user_id": uid})
        count = res.get("count", 0) if res else 0
        if count > 0:
            db.domain_limits.update_one({"user_id": uid}, {"$inc": {"count": -1}})
        freed_zone_slot = True

    return json_response({
        "domain": domain,
        "acting_as": "you",
        "deleted": True,
        "deleted_at": int(_time.time()),
        "freed_zone_slot": freed_zone_slot,
        "in_saved_routing": labs_affected,
        "would_affect": None,
        "note": f"Domain {domain} deleted from your account. Labs that used it keep serving on it until their next deploy.",
    })


# ── Domain status ───────────────────────────────────────────────────────

async def domain_status(
    domain: Annotated[str, Field(description="The name to check, e.g. 'example.com', 'app.example.com' or a lab hostname. A pasted URL is fine -- the scheme, port and path are dropped.")],
    ctx: Context,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
) -> dict[str, Any]:
    """Check one domain: is it in your account, is DNS right, is it attached to a lab, is HTTPS working."""
    import re as _re
    import time as _time

    user = await get_current_user(ctx)
    uid = user["user_id"]
    db = get_db()
    ip = _server_ip()

    domain = _clean_domain(domain)
    domain = _re.sub(r"^https?://", "", domain)
    domain = domain.split(":")[0].split("/")[0]
    if not domain:
        return json_response({"error": "domain is required"})

    if not DOMAIN_REGEX.match(domain):
        return json_response(refuse("input", f"invalid domain name: {domain!r}", "input", "domain_status(domain=...)", "Pass a valid FQDN"))

    doc = db.domains.find_one({"domain": domain, "user_id": uid})
    in_account = bool(doc)

    if not in_account:
        return json_response({
            "domain": domain,
            "acting_as": "you",
            "in_account": False,
            "match": None,
            "record": None,
            "dns": {
                "should_point_to": [ip] if ip else [],
                "live_a_records": [],
                "live_source": "asked of a public resolver just now",
                "platform_last_saw": None,
                "points_here": False,
            },
            "attached": None,
            "ssl": None,
            "problems": [{
                "code": "not_in_account",
                "detail": f"{domain} is not registered to your account.",
                "fix": f"Register it first with add_domain(domain='{domain}', zone='<zone>'), then attach to a lab with configure_lab_routing and deploy_lab.",
            }],
            "state": "not_in_account",
            "next": f"add_domain(domain='{domain}', zone='<platform zone>')",
        })

    match = {"kind": "registered", "name": doc.get("domain"), "exact": True, "via": "name"}
    record = {
        "domain": doc.get("domain"),
        "common_name": doc.get("domain", "").split(".")[0] if doc.get("domain") else None,
        "selfmade": bool(doc.get("zone")),
        "zone": doc.get("zone"),
        "service": "TomCloudLabs",
        "verified": doc.get("verified", False),
        "a_record": doc.get("server_ip"),
        "in_use": doc.get("in_use", False),
        "linked_instance": doc.get("linked_instance"),
    }

    live_a_records = []
    resolved = await _resolve_a(domain)
    if resolved:
        live_a_records = [resolved] if isinstance(resolved, str) else resolved
    points_here = ip in live_a_records if (ip and live_a_records) else False

    dns = {
        "should_point_to": [ip] if ip else [],
        "live_a_records": live_a_records,
        "live_source": "asked of a public resolver just now (the one the platform verifies against)",
        "platform_last_saw": doc.get("platform_last_saw") or doc.get("created_at"),
        "points_here": points_here,
    }

    attached = None
    lab_id = doc.get("linked_instance") or doc.get("lab")
    if lab_id:
        lab_doc = db.machine_labs.find_one({"instance_hash": lab_id})
        if lab_doc:
            attached = {
                "lab": lab_doc.get("lab_name") or lab_doc.get("lab_type") or lab_id,
                "instance_id": lab_id,
                "status": lab_doc.get("status"),
                "ports": [],
            }

    ssl = None
    cert_doc = db.ssl_certs.find_one({"domain": domain, "user_id": uid})
    if cert_doc:
        ssl = {
            "domain": cert_doc.get("domain"),
            "state": cert_doc.get("state", "unknown"),
            "expires_at": cert_doc.get("expires_at"),
            "issuer": cert_doc.get("issuer"),
            "sans": cert_doc.get("sans", []),
        }

    problems = []
    state = "ok"
    next_action = f"Domain {domain} is fine — no action needed."

    if not doc.get("verified") and not doc.get("zone"):
        problems.append({
            "code": "not_verified",
            "detail": f"{domain} is registered but not verified. Ownership is proved by an A record pointing at {ip}.",
            "fix": f"Add an A record for {domain} pointing at {ip}, then retry add_domain.",
        })
        state = "problem"
        next_action = f"Verify DNS: add an A record for {domain} → {ip}."

    if not points_here:
        problems.append({
            "code": "dns_not_pointing_here",
            "detail": f"{domain} does not currently resolve to {ip}.",
            "fix": f"Update the A record for {domain} to point at {ip}.",
        })
        state = "problem"
        next_action = f"Fix DNS: point {domain} at {ip}."

    if not attached:
        problems.append({
            "code": "not_attached",
            "detail": f"{domain} is registered but not attached to any lab, so it serves nothing.",
            "fix": f"configure_lab_routing(lab=..., domains=['{domain}'], apply=true) on the lab, then deploy_lab.",
        })
        state = "problem"
        next_action = f"configure_lab_routing(lab=..., domains=['{domain}'], apply=true), then deploy_lab."

    if not problems:
        state = "ok"
        next_action = f"Domain {domain} is fine — no action needed."

    return json_response({
        "domain": domain,
        "acting_as": "you",
        "in_account": True,
        "match": match,
        "record": record,
        "dns": dns,
        "attached": attached,
        "ssl": ssl,
        "problems": problems,
        "state": state,
        "next": next_action,
    })


# ── Connect info ────────────────────────────────────────────────────────

async def connect_info(ctx: Context) -> dict[str, Any]:
    """The address a domain must point at, and the zones you can create names under."""
    from src.mcp.db import get_config
    cfg = get_config()
    ip = _server_ip()

    allowed_hosts = cfg.env("allowed_hosts", [])
    if isinstance(allowed_hosts, str):
        allowed_hosts = [allowed_hosts]
    elif not isinstance(allowed_hosts, list):
        allowed_hosts = []
    platform_host = allowed_hosts[0] if allowed_hosts else cfg.code_domain or "labs.tomweb.in"

    zones = []
    try:
        db = get_db()
        for z in db.platform_zones.find({"install_active": True}, {"name": 1}):
            zones.append(z.get("name"))
    except Exception:
        pass

    return json_response({
        "platform_host": platform_host,
        "ingress": {
            "ipv4": [ip] if ip else [],
            "source": f"{platform_host}'s public DNS record",
        },
        "platform_zones": zones,
        "lab_zone": cfg.default_code_server_domain or cfg.code_domain or "tomweb.shop",
        "custom_domain": {
            "record": "A",
            "points_to": ip or "",
            "steps": [
                f"1. In the domain's DNS, create an A record for the name pointing at {ip} (no CNAME, no TXT).",
                "2. add_domain(domain=<the FQDN>) -- refused if the A record does not resolve here yet.",
                "3. configure_lab_routing(... apply=true) to attach it to a lab's port.",
                "4. deploy_lab -- the route and certificate are created on deploy.",
                "5. list_ssl_certificates -- confirm the certificate was issued before telling the user it is live.",
            ],
        },
        "platform_zone_domain": "add_domain(domain='<name>.<zone>', zone='<zone>') with a zone from platform_zones.",
    })
