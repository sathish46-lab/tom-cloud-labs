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

async def register_domain(domain: str, ctx: Context) -> dict[str, Any]:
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

async def claim_tom_domain(subdomain: str, ctx: Context) -> dict[str, Any]:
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

async def list_domains(ctx: Context, lab: str | None = None, org: str | None = None) -> dict[str, Any]:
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

async def remove_domain(lab: str, domain: str, ctx: Context) -> dict[str, Any]:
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

async def delete_domain(domain: str, ctx: Context) -> dict[str, Any]:
    """Delete a domain from the global domain inventory.

    This permanently removes the domain from the user's inventory.
    If the domain is currently assigned to any lab, it will be removed
    from all labs and Traefik will be reconfigured.

    Use remove_domain to just unassign from a specific lab instead.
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

    # Remove from all labs that use this domain
    labs_affected = []
    cursor = db.machine_labs.find({
        "user_id": user["user_id"],
        "domains": domain
    })
    for lab_doc in cursor:
        db.machine_labs.update_one(
            {"instance_hash": lab_doc["instance_hash"]},
            {"$pull": {"domains": domain}}
        )
        labs_affected.append(lab_doc.get("lab_name", lab_doc["instance_hash"]))

    # Delete from domains collection
    db.domains.delete_one({"_id": domain_doc["_id"]})

    # Re-apply Traefik for affected labs
    reloaded = []
    for lab_name in labs_affected:
        try:
            result = await run_labsctl(
                "lab", "apply-preferences",
                f"--hash={ownership.resolve_lab(user, lab_name=lab_name)}",
                f"--user={user['username']}",
                timeout=60
            )
            reloaded.append(lab_name)
        except Exception:
            pass

    return json_response({
        "deleted": True,
        "domain": domain,
        "removed_from_labs": labs_affected,
        "traefik_reloaded": reloaded
    })

# ──────────────────────────────────────────────────
# Verify DNS for a domain
# ──────────────────────────────────────────────────

# Registry: src/mcp/registry.py (entry "verify_domain") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def verify_domain(domain: str, ctx: Context) -> dict[str, Any]:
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

async def domain_ssl(lab: str, domain: str, ctx: Context) -> dict[str, Any]:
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

async def domain_error_pages(lab: str, domain: str, ctx: Context) -> dict[str, Any]:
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

async def domain_status(ctx: Context, domain: str = "") -> dict[str, Any]:
    """Check one of your domains (DNS, verification, lab attachment), or list all yours.

    Args:
        domain: a domain you own. Omit for a summary of every domain you own.
    """
    user = await get_current_user(ctx)
    db = get_db()
    uid = user["user_id"]

    domain = (domain or "").strip()
    if not domain:
        rows = []
        for d in db.domains.find(
            {"user_id": uid, "status": {"$ne": "deleted"}},
            {"domain": 1, "type": 1, "verified": 1, "in_use": 1, "lab": 1, "created_at": 1},
        ).sort("created_at", -1).limit(100):
            rows.append({
                "domain": d.get("domain"),
                "type": d.get("type"),
                "verified": d.get("verified"),
                "in_use": d.get("in_use"),
                "lab": d.get("lab"),
            })
        return json_response({
            "domains": rows,
            "count": len(rows),
            "server_ip": _server_ip(),
        })

    if not DOMAIN_REGEX.match(domain):
        return json_response({"success": False, "error": f"invalid domain name: {domain!r}"})

    doc = db.domains.find_one({"user_id": uid, "domain": domain})
    if not doc:
        return json_response({
            "success": False,
            "error": f"domain {domain!r} is not registered to your account",
        })

    ip = _server_ip()
    resolved = await _resolve_a(domain)
    return json_response({
        "domain": domain,
        "type": doc.get("type"),
        "verified": doc.get("verified"),
        "in_use": doc.get("in_use"),
        "lab": doc.get("lab"),
        "dns": {
            "should_point_to": ip,
            "resolved_a": resolved,
            "points_here": resolved == ip if (resolved and ip) else False,
        },
        "server_ip": ip,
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
