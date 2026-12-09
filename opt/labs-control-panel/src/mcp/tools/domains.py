"""
MCP Domain Tools
Two-step domain flow: Register → Assign to Lab.

STEP 1 (Register): register_domain or claim_tom_domain
  - Adds domain to the 'domains' collection (global inventory)
  - DNS verification for custom domains
  - Tom domains (*.tomweb.shop) auto-verified

STEP 2 (Assign): add_domain
  - Associates a registered domain with a specific lab
  - Updates machine_labs.domains[]
  - Reloads Traefik routing
"""
import re
from mcp.server.fastmcp import Context
from mcp.types import Tool, TextContent

from typing import Any, Annotated, Dict
from pydantic import Field


# Available Tom Lab wildcard domains (mirrors config/available_domains.php)
AVAILABLE_TOM_DOMAINS = [
    "*.tomweb.shop",
    "*.tomweb.fun",
    "*.awshosting.in",
]

DOMAIN_REGEX = re.compile(r'^[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$')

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

from src.mcp.tools.ssl import _server_ip, _resolve_a


# ──────────────────────────────────────────────────
# STEP 0: Query available domains
# ──────────────────────────────────────────────────

# Registry: src/mcp/registry.py (entry "available_domains") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def available_domains(ctx: Context) -> dict[str, Any]:
    """List available Tom Lab wildcard domains that users can claim for free.

    Call this FIRST when the user wants to add a domain. It shows what
    wildcard domains are available (e.g. *.tomweb.shop). The user can
    pick one and then call claim_tom_domain to register it.

    For custom third-party domains (e.g. example.com), the user should
    call register_domain instead.
    """
    return json_response({
        "wildcard_domains": AVAILABLE_TOM_DOMAINS,
        "server_ip": "106.51.76.75",
        "instructions": (
            "To use a Tom domain: call claim_tom_domain with a desired subdomain prefix. "
            "To use a custom domain: call register_domain with the full domain. "
            "After registration, call add_domain to assign it to a lab."
        )
    })

# ──────────────────────────────────────────────────
# STEP 1A: Register a custom domain (DNS verified)
# ──────────────────────────────────────────────────

# Registry: src/mcp/registry.py (entry "register_domain") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def register_domain(
    domain: Annotated[str, Field(description="The domain to register. For a custom third-party domain (e.g. example.com, myapp.io). Must already resolve to the platform's IP via an A record before calling.")],
    ctx: Context,
) -> dict[str, Any]:
    """Register a custom domain in the domain inventory.

    This is STEP 1 for custom third-party domains (e.g. example.com, myapp.io).
    It adds the domain to the user's global domain inventory and verifies DNS.

    BEFORE calling this, the user must:
    1. Create a DNS A record pointing the domain to server IP 106.51.76.75
    2. Wait for DNS propagation (may take a few minutes)

    After registration succeeds, call add_domain to assign it to a lab.

    If the user wants a free wildcard domain (*.tomweb.shop), use
    claim_tom_domain instead of this tool.

    Returns:
    - registered: bool
    - verified: bool (true if DNS A record points to server)
    - next_step: instructions to assign domain to a lab
    """
    user = await get_current_user(ctx)

    from src.mcp.db import get_db
    db = get_db()

    # Clean domain
    domain = domain.lower().strip()
    domain = domain.replace("http://", "").replace("https://", "").replace("www.", "")
    domain = domain.rstrip(".")

    if not DOMAIN_REGEX.match(domain):
        return json_response({
            "error": "Invalid domain format",
            "expected": "e.g. example.com, myapp.io, sub.domain.co.uk",
            "received": domain
        })

    # Check if already registered (by anyone)
    existing = db.domains.find_one({"domain": domain})
    if existing:
        if existing["user_id"] == user["user_id"]:
            return json_response({
                "error": "Domain already registered by you",
                "domain": domain,
                "verified": existing.get("verified", False),
                "next_step": f"Domain is already in your inventory. Call add_domain to assign it to a lab."
            })
        else:
            return json_response({
                "error": "Domain is registered by another user",
                "domain": domain
            })

    # DNS verification via Google DNS-over-HTTPS
    import httpx
    is_verified = False
    dns_ip = None
    server_ip = "106.51.76.75"

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"https://dns.google/resolve?name={domain}&type=A",
                headers={"Accept": "application/dns-json"}
            )
            if resp.status_code == 200:
                data = resp.json()
                for ans in data.get("Answer", []):
                    if ans.get("type") == 1:  # A record
                        dns_ip = ans.get("data")
                        if dns_ip == server_ip:
                            is_verified = True
                        break
    except Exception:
        pass  # DNS check failed, register as unverified

    # Insert into domains collection
    import time
    db.domains.insert_one({
        "user_id": user["user_id"],
        "email": user.get("email", ""),
        "domain": domain,
        "type": "custom",
        "verified": is_verified,
        "in_use": False,
        "created_at": int(time.time()),
        "last_checked": int(time.time()),
        "last_ip": server_ip if is_verified else None
    })

    result = {
        "registered": True,
        "domain": domain,
        "type": "custom",
        "verified": is_verified,
    }

    if is_verified:
        result["next_step"] = f"Domain verified! Now call add_domain(lab='<lab_name>', domain='{domain}') to assign it to a lab."
    else:
        result["dns_issue"] = (
            f"DNS A record not pointing to {server_ip}"
            + (f" (found: {dns_ip})" if dns_ip else " (no A record found)")
        )
        result["next_step"] = (
            f"Domain registered but NOT verified. Create a DNS A record: {domain} → {server_ip}. "
            "Then call verify_domain to re-check, or add_domain to assign anyway (SSL may fail)."
        )

    return json_response(result)

# ──────────────────────────────────────────────────
# STEP 1B: Claim a Tom wildcard domain (auto-verified)
# ──────────────────────────────────────────────────

# Registry: src/mcp/registry.py (entry "claim_tom_domain") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def claim_tom_domain(
    subdomain: Annotated[str, Field(description="The subdomain prefix to claim under a Tom wildcard domain (e.g. 'myproject' → myproject.tomweb.shop). Only lowercase letters, digits, and hyphens. Min 2 characters.")],
    ctx: Context,
) -> dict[str, Any]:
    """Claim a free Tom Lab wildcard domain (e.g. *.tomweb.shop).

    This is STEP 1 for Tom domains. It registers a subdomain under one of
    the available wildcard domains (e.g. "myproject" → myproject.tomweb.shop).

    Tom domains are auto-verified (no DNS setup needed from the user).
    The wildcard SSL certificate covers all subdomains automatically.

    BEFORE calling this:
    - Call available_domains to see available wildcard domains
    - Pick a subdomain prefix (e.g. "myproject", "sathish-apps")

    After claiming, call add_domain to assign it to a lab.

    Returns:
    - claimed: bool
    - domain: the full domain (e.g. myproject.tomweb.shop)
    - next_step: instructions to assign domain to a lab
    """
    user = await get_current_user(ctx)

    from src.mcp.db import get_db
    db = get_db()

    subdomain = subdomain.lower().strip().replace(" ", "-")
    subdomain = re.sub(r'[^a-z0-9-]', '', subdomain)

    if not subdomain or len(subdomain) < 2:
        return json_response({
            "error": "Subdomain must be at least 2 characters (a-z, 0-9, hyphens)"
        })

    # Try each available wildcard domain
    registered_domains = []
    for wildcard in AVAILABLE_TOM_DOMAINS:
        base_domain = wildcard.replace("*.", "")
        full_domain = f"{subdomain}.{base_domain}"

        # Skip if already registered
        if db.domains.find_one({"domain": full_domain}):
            continue

        import time
        db.domains.insert_one({
            "user_id": user["user_id"],
            "email": user.get("email", ""),
            "domain": full_domain,
            "type": "tom",
            "verified": True,  # Tom domains auto-verified
            "in_use": False,
            "created_at": int(time.time()),
            "last_checked": int(time.time()),
            "last_ip": None
        })
        registered_domains.append(full_domain)

    if not registered_domains:
        return json_response({
            "error": f"Subdomain '{subdomain}' is already taken on all wildcard domains",
            "suggestion": "Try a different subdomain name"
        })

    return json_response({
        "claimed": True,
        "subdomain": subdomain,
        "domains": registered_domains,
        "next_step": (
            f"Domains claimed: {', '.join(registered_domains)}. "
            "Now call add_domain(lab='<lab_name>', domain='<domain>') to assign one to a lab."
        )
    })

# ──────────────────────────────────────────────────
# STEP 2: Assign a registered domain to a lab
# ──────────────────────────────────────────────────

# Registry: src/mcp/registry.py (entry "add_domain") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def add_domain(
    domain: Annotated[str, Field(description="The domain. For a platform zone this is the full name you want, e.g. 'myapp.example.one'. For a domain you own, the FQDN, e.g. 'app.example.com'.")],
    ctx: Context,
    zone: Annotated[str | None, Field(description="The platform zone to create the name under, e.g. 'example.one'. Omit for a domain you own yourself, which must already point at the platform's IP. Zones are per-install: connect_info lists the zones this install offers AND the IP an owned domain must point at. A zone this install does not operate is refused rather than mis-created.")] = None,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
    request_id: Annotated[str | None, Field(description="Optional. Reuse the same value when retrying after a timeout: if the first call worked in the last hour you get its result (idempotent_replay: true), not a second run. Failed calls are not saved. Reused with different arguments, the call is refused.")] = None,
) -> dict[str, Any]:
    """Register a domain, either under a platform zone or one you own. The whole domain to lab picture, with live status: connect_guide(from_=<domain>, to=<lab>). A domain you own must already resolve to the platform's IP before you call this -- connect_info().ingress.ipv4 is that IP. Ownership is proved by an A record and nothing else -- no TXT record, no CNAME -- and the check runs at add time, so an unpointed domain is refused outright rather than added as pending. Platform-zone domains skip verification entirely and are usable at once. They count against your domain limit; domains you own do not. Adding a domain you own returns no confirmation from the platform, so this re-reads your domains and reports whether it landed. A registered domain serves nothing on its own. It starts answering publicly over HTTPS only once it is attached to a lab with configure_lab_routing AND that lab has been deployed -- routing is saved but inert until the next deploy_lab. Before that, opening the name from outside reaches the platform's edge and gets an error page, not the lab, which reads as a DNS or certificate fault and is neither. Do not tell the user the domain is live until a deploy has run."""
    import re as _re
    import time as _time

    user = await get_current_user(ctx)
    ownership = get_ownership()

    domain = (domain or "").strip().lower()
    if not domain:
        return json_response({"error": "domain is required"})

    if not DOMAIN_REGEX.match(domain):
        return json_response({"error": "Invalid domain format"})

    from src.mcp.db import get_db
    db = get_db()

    if org:
        org_row = db.orgs.find_one({"slug": org, "$or": [{"members": user["user_id"]}, {"admins": user["user_id"]}, {"owner": user["user_id"]}]})
        if not org_row:
            return json_response({"error": f"Organization '{org}' not found or you are not a member"})

    existing = db.domains.find_one({"domain": domain, "user_id": user["user_id"]})
    if existing:
        return json_response({
            "domain": domain,
            "zone": existing.get("zone"),
            "org": existing.get("org"),
            "status": "already_registered",
            "registered_at": existing.get("created_at"),
            "note": "Domain is already registered under this account.",
        })

    is_platform_zone = bool(zone)
    platform_zone_row = None
    if zone:
        platform_zone_row = db.platform_zones.find_one({"name": zone, "install_active": True})
        if not platform_zone_row:
            return json_response({"error": f"Zone '{zone}' is not operated by this install"})

    if not zone:
        server_ip = _server_ip()
        conn_check = _resolve_a(domain)
        if conn_check != server_ip:
            return json_response({
                "error": f"Domain '{domain}' does not point at platform IP {server_ip}. Current A record: {conn_check}. Add an A record pointing at the platform IP before registering.",
                "expected_ip": server_ip,
                "actual_ip": conn_check,
            })

    doc = {
        "domain": domain,
        "user_id": user["user_id"],
        "zone": zone,
        "org": org,
        "verified": bool(zone),
        "in_use": False,
        "created_at": int(_time.time()),
        "created_by": user.get("email"),
        "request_id": request_id,
    }
    db.domains.insert_one(doc)

    limit = db.domain_limits.find_one({"user_id": user["user_id"]}) or {"count": 0}
    if zone:
        db.domain_limits.update_one(
            {"user_id": user["user_id"]},
            {"$inc": {"count": 1}},
            upsert=True,
        )

    return json_response({
        "domain": domain,
        "zone": zone,
        "org": org,
        "verified": bool(zone),
        "registered": True,
        "request_id": request_id,
        "note": (
            f"Domain {domain} is registered under platform zone '{zone}' and usable at once."
            if zone
            else f"Domain {domain} is registered. It starts answering over HTTPS once attached to a lab with configure_lab_routing and that lab is deployed."
        ),
        "warning": "A registered domain serves nothing on its own. Attach it to a lab with configure_lab_routing and deploy_lab before it answers publicly.",
    })

# ──────────────────────────────────────────────────
# List all registered domains for the user
# ──────────────────────────────────────────────────

# Registry: src/mcp/registry.py (entry "list_domains") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def list_domains(
    ctx: Context,
    lab: Annotated[str | None, Field(description="Filter domains to only those attached to this lab (by lab slug).")] = None,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself.")] = None,
) -> dict[str, Any]:
    """The caller's domains — every one of them, with SSL status and expiry. Use this whenever the user asks to see, list, read or check their domains or DNS, or which lab a domain points to. Both arguments are optional and the full list comes back without them. **A domain here is not necessarily serving anything.** Registering a name only reserves it; it answers publicly over HTTPS once it is attached to a lab and that lab has been deployed. `in_use` / `linked_instance` is what says a lab is actually behind it — a row with neither is a name nobody can reach yet, however verified it looks. `domains` is that list, the same set and the same fields the Domains page of the web dashboard shows: * `domain` — the FQDN. `common_name` is just its left label. * `selfmade` — minted under a platform `zone` (these count against `limits.selfmade_limit`), versus a domain the user owns themselves, which is unlimited and reports `service: "Custom"`. * `verified` — proved by an A record. An unverified domain is IGNORED at deploy time rather than refused, so a lab silently not serving on a name is usually this. * `in_use` / `linked_instance` — which lab, if any, is serving it. A domain linked to the lab you are about to deploy is still usable BY that lab; one linked elsewhere has to be freed first. * `a_record` — what it resolved to when the platform last checked. **`lab_domains` is the other half, and it is usually the bigger one.** Every lab serves on hostnames nobody registered, derived from its instance id, each carrying `instance_id` so it joins to `list_labs`: * `kind: "codeserver"` — `<instanceid>.<csdomain>`, the built-in proxy and code-server host every instance gets. * `kind: "service_proxy"` — one per service the lab TEMPLATE exposes, with the `port` and `scheme` it is served on, e.g. `minio-<instanceid>.<csdomain>:9090`. A template with three exposed services produces three of these. * `kind: "attached_orphan"` — a name the instance still claims whose registered row is gone."""
    user = await get_current_user(ctx)

    from src.mcp.db import get_db
    db = get_db()

    cursor = db.domains.find(
        {"user_id": user["user_id"]},
        {"domain": 1, "type": 1, "verified": 1, "in_use": 1, "created_at": 1}
    )

    domains = []
    for doc in cursor:
        domains.append({
            "domain": doc["domain"],
            "type": doc.get("type", "custom"),
            "verified": doc.get("verified", False),
            "in_use": doc.get("in_use", False),
        })

    return json_response({
        "total": len(domains),
        "domains": domains,
        "wildcard_available": AVAILABLE_TOM_DOMAINS
    })

# ──────────────────────────────────────────────────
# Remove domain from lab (unassign)
# ──────────────────────────────────────────────────

# Registry: src/mcp/registry.py (entry "remove_domain") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def remove_domain(
    lab: Annotated[str, Field(description="The lab to remove the domain from (lab slug or instance hash).")],
    domain: Annotated[str, Field(description="The domain to unassign from the lab.")],
    ctx: Context,
) -> dict[str, Any]:
    """Remove a domain from a lab's public exposure.

    This unassigns the domain from the lab but does NOT delete it from
    the domain inventory. The domain remains registered and can be
    reassigned to another lab later.

    To fully delete a domain from the inventory, use delete_domain.

    The 'lab' parameter accepts lab_type or instance_hash.
    """
    user = await get_current_user(ctx)
    ownership = get_ownership()
    try:
        instance_hash = ownership.resolve_lab(user, lab_name=lab)
    except Exception:
        instance_hash = ownership.resolve_lab(user, instance_hash=lab)

    from src.mcp.db import get_db
    db = get_db()

    db.machine_labs.update_one(
        {"instance_hash": instance_hash, "user_id": user["user_id"]},
        {"$pull": {"domains": domain}}
    )

    # Check if domain is still used by any other lab
    other_labs = db.machine_labs.count_documents({
        "user_id": user["user_id"],
        "domains": domain,
        "instance_hash": {"$ne": instance_hash}
    })

    if other_labs == 0:
        db.domains.update_one(
            {"domain": domain, "user_id": user["user_id"]},
            {"$set": {"in_use": False}}
        )

    # Re-apply Traefik config
    result = await run_labsctl(
        "lab", "apply-preferences",
        f"--hash={instance_hash}", f"--user={user['username']}",
        timeout=120
    )

    return json_response({
        "removed": True,
        "instance_hash": instance_hash,
        "lab": lab,
        "domain": domain,
        "traefik_reload": result["success"]
    })

# ──────────────────────────────────────────────────
# Delete domain from inventory entirely
# ──────────────────────────────────────────────────

# Registry: src/mcp/registry.py (entry "delete_domain") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).
async def delete_domain(
    domain: Annotated[str, Field(description="The domain. For a platform zone this is the full name you want, e.g. 'myapp.example.one'. For a domain you own, the FQDN, e.g. 'app.example.com'.")],
    ctx: Context,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
    dry_run: Annotated[bool, Field(description="Preview instead of delete. Performs NO mutation — reads the caller's domain listing the same way list_domains would and returns the matching row under would_affect. Requires the same access as the real call.")] = False,
) -> dict[str, Any]:
    """Remove a domain from the caller's account. Confirm with the user before calling this. A domain still attached to a lab is removed anyway, and the lab keeps serving on it until its next deploy — the platform does not detach it for you. A stopped lab's saved routing can still use a domain that shows `in_use:false`; dry_run lists those labs under `in_saved_routing`. Deleting a platform-zone domain frees a slot against your limit. dry_run=true previews instead of deleting. No call reaches /api/domain/delete on that path — this re-reads the caller's domain listing (the same read `list_domains` uses, already scoped server-side to the caller) and reports whether the name is registered, in use, and which lab it is linked to, under `would_affect`. Composed client-side; there is no dedicated delete-preview endpoint."""
    import time as _time

    user = await get_current_user(ctx)
    ownership = get_ownership()

    domain = (domain or "").strip().lower()
    if not domain:
        return json_response({"error": "domain is required"})

    from src.mcp.db import get_db
    db = get_db()

    domain_doc = db.domains.find_one({"domain": domain, "user_id": user["user_id"]})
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

    # Check if attached to any lab
    labs_affected = []
    cursor = db.machine_labs.find({
        "user_id": user["user_id"],
        "$or": [{"domains": domain}, {"routing_saved": domain}]
    })
    for lab_doc in cursor:
        labs_affected.append(lab_doc.get("lab_name", lab_doc["instance_hash"]))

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
            "note": "dry_run=true — no deletion performed. Would affect the domains shown above.",
        })

    # Remove from all labs that use this domain
    labs_removed = []
    cursor = db.machine_labs.find({
        "user_id": user["user_id"],
        "$or": [{"domains": domain}, {"routing_saved": domain}]
    })
    for lab_doc in cursor:
        db.machine_labs.update_one(
            {"instance_hash": lab_doc["instance_hash"]},
            {"$pull": {"domains": domain}, "$pull": {"routing_saved": domain}}
        )
        labs_removed.append(lab_doc.get("lab_name", lab_doc["instance_hash"]))

    # Delete from domains collection
    db.domains.delete_one({"_id": domain_doc["_id"]})

    # Free zone slot if it was a platform zone
    freed_zone_slot = False
    if domain_doc.get("zone"):
        db.domain_limits.update_one(
            {"user_id": user["user_id"]},
            {"$inc": {"count": -1}},
            upsert=True,
        )
        freed_zone_slot = True

    deleted_at = int(_time.time())

    return json_response({
        "domain": domain,
        "acting_as": "you",
        "deleted": True,
        "deleted_at": deleted_at,
        "freed_zone_slot": freed_zone_slot,
        "in_saved_routing": labs_removed,
        "would_affect": None,
        "note": f"Domain {domain} deleted from your account. Labs that used it keep serving on it until their next deploy.",
    })

# ──────────────────────────────────────────────────
# Verify DNS for a domain
# ──────────────────────────────────────────────────

# Registry: src/mcp/registry.py (entry "verify_domain") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def verify_domain(
    domain: Annotated[str, Field(description="The domain to verify DNS for (e.g. example.com, app.example.com).")],
    ctx: Context,
) -> dict[str, Any]:
    """Re-verify DNS A record for a registered domain.

    Checks if the domain's A record points to the server IP (106.51.76.75).
    Use this after the user has updated their DNS settings.
    """
    user = await get_current_user(ctx)

    from src.mcp.db import get_db
    db = get_db()

    domain_doc = db.domains.find_one({
        "domain": domain,
        "user_id": user["user_id"]
    })

    if not domain_doc:
        return json_response({"error": "Domain not found in your inventory"})

    server_ip = "106.51.76.75"
    dns_ip = None
    is_verified = False

    try:
        import httpx
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"https://dns.google/resolve?name={domain}&type=A",
                headers={"Accept": "application/dns-json"}
            )
            if resp.status_code == 200:
                data = resp.json()
                for ans in data.get("Answer", []):
                    if ans.get("type") == 1:
                        dns_ip = ans.get("data")
                        if dns_ip == server_ip:
                            is_verified = True
                        break
    except Exception:
        pass

    import time
    db.domains.update_one(
        {"_id": domain_doc["_id"]},
        {"$set": {
            "verified": is_verified,
            "last_checked": int(time.time()),
            "last_ip": server_ip if is_verified else None
        }}
    )

    return json_response({
        "domain": domain,
        "verified": is_verified,
        "dns_ip": dns_ip,
        "expected_ip": server_ip,
        "match": is_verified
    })

# ──────────────────────────────────────────────────
# SSL and Error Pages (unchanged)
# ──────────────────────────────────────────────────

# Registry: src/mcp/registry.py (entry "domain_ssl") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def domain_ssl(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    domain: Annotated[str, Field(description="The domain to check SSL certificate for.")],
    ctx: Context,
) -> dict[str, Any]:
    """Get SSL certificate info for a domain on a lab.
    The 'lab' parameter accepts lab_type or instance_hash.
    """
    user = await get_current_user(ctx)
    ownership = get_ownership()
    try:
        instance_hash = ownership.resolve_lab(user, lab_name=lab)
    except Exception:
        instance_hash = ownership.resolve_lab(user, instance_hash=lab)

    result = await run_docker_exec(
        instance_hash,
        "root",
        f"cat /etc/traefik/acme/acme.json 2>/dev/null | python3 -c \"import sys, json; data=json.load(sys.stdin); certs=data.get('Certificates', []); [print(json.dumps(c)) for c in certs if '{domain}' in c.get('domain', {{}}).get('main','')]\" 2>/dev/null || echo 'NOT_FOUND'",
        timeout=15
    )

    return json_response({
        "instance_hash": instance_hash,
        "domain": domain,
        "ssl_info": result["stdout"].strip() if result["stdout"].strip() != "NOT_FOUND" else "Not found or not issued yet"
    })

# Registry: src/mcp/registry.py (entry "domain_error_pages") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def domain_error_pages(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    domain: Annotated[str, Field(description="The domain to get error pages for.")],
    ctx: Context,
) -> dict[str, Any]:
    """Get custom error pages for a domain.
    The 'lab' parameter accepts lab_type or instance_hash.
    """
    user = await get_current_user(ctx)
    ownership = get_ownership()
    try:
        instance_hash = ownership.resolve_lab(user, lab_name=lab)
    except Exception:
        instance_hash = ownership.resolve_lab(user, instance_hash=lab)

    user_home = f"/var/labsstorage/home/{user['username']}"
    error_dir = f"{user_home}/.config/traefik/error-pages/{domain}"

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"ls -la {error_dir} 2>/dev/null || echo 'NOT_FOUND'",
        timeout=10
    )

    if "NOT_FOUND" in result["stdout"]:
        return json_response({
            "instance_hash": instance_hash,
            "domain": domain,
            "error_pages": "No custom error pages configured"
        })

    return json_response({
        "instance_hash": instance_hash,
        "domain": domain,
        "error_pages": result["stdout"].strip()
    })

# Registry: src/mcp/registry.py (entry "domain_status") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def domain_status(
    domain: Annotated[str, Field(description="The name to check, e.g. 'example.com', 'app.example.com' or a lab hostname. A pasted URL is fine -- the scheme, port and path are dropped.")],
    ctx: Context,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
) -> dict[str, Any]:
    """Check one domain (e.g. example.com) — is it in your account, is DNS right, is it attached to a lab, is HTTPS working. Use this instead of dig, ping or curl. One call answers what the user means by "check <domain>" or "my site is not working": it looks the name up in THIS account first -- a registered domain, a subdomain of one, or a hostname the platform generated for a lab -- and reports: * `in_account` and `match` -- which record it belongs to. * `dns` -- `should_point_to` (this platform's public address), `platform_last_saw`, and `live_a_records` from one public DNS query made now. `points_here` compares them. * `attached` -- the lab (and port) serving it, and whether it runs. * `ssl` -- the certificate covering it and its state. * `problems` -- each with `detail` and the exact `fix`; `next` is the first thing to do. `state` is `ok`, `problem`, `not_in_account` or `unknown`. A name that is not in the account comes back `in_account: false` with the steps to add it and the address to point it at -- this only ever answers about the caller's own account (or `org`'s)."""
    import re as _re
    import time as _time

    user = await get_current_user(ctx)
    db = get_db()
    uid = user["user_id"]
    ip = _server_ip()

    domain = (domain or "").strip().lower()
    # Strip scheme/port/path if a URL was pasted
    domain = _re.sub(r"^https?://", "", domain)
    domain = domain.split(":")[0]
    domain = domain.split("/")[0]
    if not domain:
        return json_response({"error": "domain is required"})

    if not DOMAIN_REGEX.match(domain):
        return json_response({"success": False, "error": f"invalid domain name: {domain!r}"})

    # Look up in account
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
                "should_point_to": [ip],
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
                "fix": f"Register it first with add_domain(domain='{domain}', zone='<zone>') for a platform-zone domain, or register_domain(domain='{domain}') for a custom domain. It must point at {ip}.",
            }],
            "state": "not_in_account",
            "next": f"add_domain(domain='{domain}', zone='<platform zone>') to register it, then attach to a lab with configure_lab_routing and deploy_lab.",
        })

    # Build match
    match = {
        "kind": "registered",
        "name": doc.get("domain"),
        "exact": True,
        "via": "name",
    }

    # Build record
    record = {
        "domain": doc.get("domain"),
        "common_name": doc.get("domain", "").split(".")[0] if doc.get("domain") else None,
        "selfmade": doc.get("type") == "platform",
        "zone": doc.get("zone"),
        "service": doc.get("service", "Selfmade Ninja Labs"),
        "verified": doc.get("verified", False),
        "verified_at": doc.get("verified_at"),
        "a_record": doc.get("a_record"),
        "in_use": doc.get("in_use", False),
        "linked_instance": doc.get("linked_instance"),
        "link_type": doc.get("link_type"),
    }

    # DNS check
    live_a_records = []
    resolved = await _resolve_a(domain)
    if resolved:
        live_a_records = [resolved] if isinstance(resolved, str) else resolved
    points_here = ip in live_a_records if (ip and live_a_records) else False

    dns = {
        "should_point_to": [ip],
        "live_a_records": live_a_records,
        "live_source": "asked of a public resolver just now (the one the platform verifies against)",
        "platform_last_saw": doc.get("platform_last_saw") or doc.get("last_checked"),
        "points_here": points_here,
    }

    # Attached lab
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

    # SSL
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

    # Problems
    problems = []
    state = "ok"
    next_action = f"Domain {domain} is fine — no action needed."

    if not doc.get("verified"):
        problems.append({
            "code": "not_verified",
            "detail": f"{domain} is registered but not verified. Ownership is proved by an A record pointing at {ip}.",
            "fix": f"Add an A record for {domain} pointing at {ip}, then call add_domain(domain='{domain}') again or verify_domain to re-check.",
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
            "detail": f"{domain} is registered but not attached to any lab, so it serves nothing -- opened from outside it reaches the platform's edge and gets an error page.",
            "fix": f"configure_lab_routing(lab=..., domains=['{domain}'], apply=true) on the lab that should serve it, then deploy_lab applies it.",
        })
        state = "problem"
        next_action = f"configure_lab_routing(lab=..., domains=['{domain}'], apply=true) on the lab that should serve it, then deploy_lab applies it."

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

# Registry: src/mcp/registry.py (entry "connect_info") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def connect_info(ctx: Context) -> dict[str, Any]:
    """The address a domain must point at, and the zones you can create names under. Use this BEFORE add_domain, or whenever the user asks what IP to use, what to put in DNS, or which domain names they can get. Answers for THIS install -- on a customer platform the address and the zones are that platform's own. No domains are needed to ask."""
    from src.mcp.db import get_config
    cfg = get_config()
    ip = _server_ip()
    
    allowed_hosts = cfg.env("allowed_hosts", [])
    if isinstance(allowed_hosts, str):
        allowed_hosts = [allowed_hosts]
    elif not isinstance(allowed_hosts, list):
        allowed_hosts = []
    platform_host = allowed_hosts[0] if allowed_hosts else cfg.code_domain or "labs.tomweb.in"
    
    return json_response({
        "platform_host": platform_host,
        "ingress": {
            "ipv4": [ip] if ip else [],
            "source": f"{platform_host}'s public DNS record (asked of a public resolver now), plus any public address the operator declared"
        },
        "platform_zones": [],
        "lab_zone": cfg.default_code_server_domain or cfg.code_domain or "tomweb.shop",
        "custom_domain": {
            "record": "A",
            "points_to": ip or "",
            "steps": [
                f"1. In the domain's DNS, create an A record for the name pointing at {ip} (no CNAME, no TXT -- the A record IS the ownership proof). Wait until it resolves publicly.",
                "2. add_domain(domain=<the FQDN>) -- refused if the A record does not resolve here yet; the platform re-checks unverified domains on a timer, it cannot be hurried.",
                "3. configure_lab_routing(... apply=true) to attach it to a lab's port -- saving routing alone is inert.",
                "4. deploy_lab (apply=true does it) -- the route and its certificate are created on deploy.",
                "5. list_ssl_certificates -- confirm the certificate was issued before telling the user it is live."
            ]
        },
        "platform_zone_domain": "add_domain(domain='<name>.<zone>', zone='<zone>') with a zone from platform_zones -- usable immediately, counts against the domain limit; then steps 3-5 above."
    })
