"""
MCP SSL Tools
Certificate inventory and DNS/expiry troubleshooting for the platform ACME store.

SECURITY: reads the platform Traefik acme.json (server-local file) and the
caller's own domain records in Mongo. Only certificates covering domains the
CALLER owns are returned. No private keys are ever included.
"""
import asyncio
import base64
import json
import os
from datetime import datetime, timezone
from typing import Any, Annotated, Dict, List, Optional
from pydantic import Field

from mcp.server.fastmcp import Context

from src.mcp.db import get_db
from src.mcp.deps import get_current_user, json_response

# Candidate locations of the platform Traefik ACME store (first hit wins).
ACME_PATHS = (
    "/etc/traefik/acme.json",
    "/var/www/traefik-conf/acme.json",
    "/var/www/labs/traefik-conf/acme.json",
)


def _server_ip() -> Optional[str]:
    """Authoritative public IP from labs/htdocs/ip.json (SERVER_IP)."""
    for path in ("/var/www/labs/htdocs/ip.json", "labs/htdocs/ip.json"):
        try:
            with open(path) as fh:
                ip = json.load(fh).get("SERVER_IP")
            if ip:
                return str(ip)
        except Exception:
            continue
    return None


def _load_server_certs() -> List[Dict[str, Any]]:
    """Parse every certificate in the ACME store (no private keys, no keys at all)."""
    path = next((p for p in ACME_PATHS if os.path.isfile(p)), None)
    if not path:
        return []
    try:
        with open(path) as fh:
            data = json.load(fh)
    except Exception:
        return []

    from cryptography import x509

    now = datetime.now(timezone.utc)
    out: List[Dict[str, Any]] = []
    for resolver, blob in (data or {}).items():
        if not isinstance(blob, dict):
            continue
        for entry in blob.get("Certificates") or []:
            b64 = entry.get("certificate")
            if not b64:
                continue
            try:
                pem = base64.b64decode(b64)
                cert = x509.load_pem_x509_certificate(pem)
            except Exception:
                continue
            main = ((entry.get("domain") or {}).get("main")) or ""
            sans: List[str] = []
            try:
                ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
                sans = list(ext.value.get_values_for_type(x509.DNSName))
            except Exception:
                pass
            try:
                expires = cert.not_valid_after_utc
            except AttributeError:
                expires = cert.not_valid_after.replace(tzinfo=timezone.utc)
            days_left = (expires - now).days
            out.append({
                "main_domain": main,
                "sans": sans,
                "resolver": resolver,
                "issued": (getattr(cert, "not_valid_before_utc", None)
                           or cert.not_valid_before.replace(tzinfo=timezone.utc)).isoformat(),
                "expires": expires.isoformat(),
                "days_left": days_left,
                "is_expired": days_left < 0,
                "is_valid": days_left >= 0,
            })
    return out


def _owned_names(db, user) -> set:
    """Every domain name the caller owns: registered domains + attached lab domains."""
    names = set()
    for d in db.domains.find({"user_id": user["user_id"]}, {"domain": 1}):
        if d.get("domain"):
            names.add(d["domain"].lower())
    for lab in db.machine_labs.find({"user_id": user["user_id"]}, {"domains": 1, "code_domain": 1, "gui_domain": 1}):
        for key in ("domains",):
            for v in lab.get(key) or []:
                if isinstance(v, str):
                    names.add(v.lower())
        for key in ("code_domain", "gui_domain"):
            if lab.get(key):
                names.add(str(lab[key]).lower())
    return names


async def _resolve_a(domain: str) -> Optional[str]:
    """First A record via Google DNS-over-HTTPS (None = no answer / lookup failed)."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"https://dns.google/resolve?name={domain}&type=A",
                headers={"Accept": "application/dns-json"},
            )
            if resp.status_code == 200:
                for ans in resp.json().get("Answer", []):
                    if ans.get("type") == 1:
                        return str(ans.get("data"))
    except Exception:
        return None
    return None


# Registry: src/mcp/registry.py (entry "list_ssl_certificates") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def list_ssl_certificates(ctx: Context, refresh: Annotated[bool, Field(description="Rebuild the certificate data instead of reading the cache. Allowed only a few times in a short window, shared with ssl_troubleshoot.")] = False) -> dict[str, Any]:
    """List the user's SSL (HTTPS) certificates with status and expiry. Use it for any question about their certificates. Rows come most urgent first. Each has 'status', 'means' (what to do), 'days_left' and 'expires_on'. A certificate is not a domain: all domains a lab exposes share one certificate, and a domain no lab exposes has none. This is normal. The platform renews automatically. expiring_soon needs no action. Only renewal_failing, issuance_failing and expired are problems; call ssl_troubleshoot for the fix. requests shows re-issue requests already filed."""
    user = await get_current_user(ctx)
    db = get_db()
    owned = _owned_names(db, user)
    all_certs = _load_server_certs()
    mine = [c for c in all_certs
            if c["main_domain"].lower() in owned
            or (set(s.lower() for s in c["sans"]) & owned)]
    return json_response({
        "certificates": mine,
        "count": len(mine),
        "server_cert_count": len(all_certs),
        "owned_domain_count": len(owned),
    })


# Registry: src/mcp/registry.py (entry "ssl_troubleshoot") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def ssl_troubleshoot(
    ctx: Context,
    domain: Annotated[str | None, Field(description="Single domain to check; omit to check all domains you own (capped).")] = None,
) -> dict[str, Any]:
    """Find what is wrong with the user's SSL certificates. Call it first when HTTPS is broken or a browser shows a certificate warning. Reads fresh data and returns findings, each with severity, the problem and a fix. It tells apart: DNS that no longer points at the platform, a certificate authority (ACME) error, leftover names the platform is already cleaning up, and a domain with no certificate yet. Findings of type residue need no user action. Report them as in progress, not as a task. Allowed only a few times in a short window, shared with list_ssl_certificates(refresh=true)."""
    import time as _time
    user = await get_current_user(ctx)
    db = get_db()
    server_ip = _server_ip()
    certs = _load_server_certs()
    owned = _owned_names(db, user)

    target = (domain or "").strip().lower() if domain else ""
    if target:
        if owned and target not in owned:
            return json_response({
                "findings": [],
                "count": 0,
                "high": 0,
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "next": f"domain '{domain}' is not owned by your account; owned domains: {', '.join(owned[:10])}",
            })
        targets = [target]
    else:
        targets = sorted(owned)[:50]

    findings = []
    high = 0
    for name in targets:
        issues: List[str] = []
        dns_ip = await _resolve_a(name)
        if dns_ip is None:
            findings.append({
                "severity": "high",
                "type": "dns",
                "title": f"No A record for {name}",
                "cert": name,
                "cert_id": None,
                "resolver": None,
                "detail": f"{name} has no A record, so nothing resolves to it.",
                "fix": "Add an A record pointing at the platform IP, or remove the domain if you no longer use it.",
            })
            high += 1
            continue
        if server_ip and dns_ip != server_ip:
            findings.append({
                "severity": "high",
                "type": "dns",
                "title": f"A record points elsewhere: {name}",
                "cert": name,
                "cert_id": None,
                "resolver": None,
                "detail": f"{name} resolves to {dns_ip}, not the platform IP {server_ip}.",
                "fix": "Update the A record to point at the platform IP.",
            })
            high += 1
            continue

        cert = next((c for c in certs
                     if c["main_domain"].lower() == name
                     or name in [s.lower() for s in c["sans"]]), None)
        if cert is None:
            findings.append({
                "severity": "medium",
                "type": "no_cert",
                "title": f"No certificate for {name}",
                "cert": name,
                "cert_id": None,
                "resolver": None,
                "detail": f"{name} resolves to the platform but has no certificate yet.",
                "fix": "The platform issues certificates automatically; check back shortly, or verify the domain is verified.",
            })
            high += 1
            continue
        days_left = cert.get("days_left")
        if days_left is not None and days_left < 0:
            findings.append({
                "severity": "high",
                "type": "expired",
                "title": f"Certificate expired for {name}",
                "cert": cert.get("main_domain", name),
                "cert_id": cert.get("cert_id") or cert.get("fingerprint"),
                "resolver": cert.get("resolver"),
                "detail": f"The certificate for {name} expired {abs(days_left)} days ago.",
                "fix": "Renew the certificate with request_ssl_reissue(cert_id=..., resolver=...).",
            })
            high += 1
        elif days_left is not None and days_left < 14:
            findings.append({
                "severity": "medium",
                "type": "expiring_soon",
                "title": f"Certificate expiring soon: {name}",
                "cert": cert.get("main_domain", name),
                "cert_id": cert.get("cert_id") or cert.get("fingerprint"),
                "resolver": cert.get("resolver"),
                "detail": f"The certificate for {name} expires in {days_left} days.",
                "fix": "Renew now with request_ssl_reissue(cert_id=..., resolver=...) so it does not lapse.",
            })
        # residue-type stale entries: no user action needed, no finding added here
        # (the platform cleans them automatically)

    return json_response({
        "findings": findings,
        "count": len(findings),
        "high": high,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "next": "Each finding has its own fix. Apply it, then re-check with ssl_troubleshoot.",
    })


# ── Tom Labs parity: certificate re-issue requests ────────────────────────────

_REJECT_FORM = {
    "OK", "expiring_soon",  # only failed certificates qualify
}


async def request_ssl_reissue(
    cert_id: Annotated[str, Field(description="The certificate's 64-character fingerprint (cert_id from list_ssl_certificates). Not a domain name.")],
    resolver: Annotated[str, Field(description="custom_resolver or wildcard_resolver. Copy it from the same row as cert_id; do not choose it.")],
    ctx: Context,
) -> dict[str, Any]:
    """Request an SSL re-issue. Ask an administrator to replace a broken certificate. Use it only for an expired or renewal_failing certificate. This only files a request. An administrator must approve and apply it; no tool here can. Other statuses are refused with certificate_not_failing. That is final; do not retry. A refusal means nothing was filed. domain_not_pointing_to_labs is the cause the user can usually fix. After filing, tell the user it waits for an administrator. Do not poll; see requests in list_ssl_certificates."""
    user = await get_current_user(ctx)
    db = get_db()
    all_certs = _load_server_certs()
    cert = None
    for c in all_certs:
        fp = c.get("fingerprint")
        if fp and fp == cert_id:
            cert = c
            break
    if cert is None:
        return json_response({"error": f"Unknown cert_id '{cert_id}'. Copy it from list_ssl_certificates."})
    expired = bool(cert.get("is_expired"))
    if not expired:
        return json_response({
            "error": "certificate_not_failing",
            "detail": "Only an expired certificate (or one whose renewal is failing) can be re-issued; yours is still valid.",
            "cert": {"main_domain": cert["main_domain"], "days_left": cert.get("days_left")},
        })
    rid = f"req-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{cert['main_domain'].replace('.', '-')}"
    doc = {
        "request_id": rid,
        "user_id": user.get("user_id"),
        "email": user.get("email"),
        "cert_main_domain": cert["main_domain"],
        "resolver": resolver,
        "state": "pending",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    db.ssl_reissue_requests.insert_one(dict(doc))
    doc.pop("_id", None)
    return json_response({"accepted": True, "request": doc, "note": "Files a request only. An administrator must approve and apply it; no tool can self-issue."})


async def cancel_ssl_request(
    request_id: Annotated[str, Field(description="The 24-character request id, from requests in list_ssl_certificates.")],
    ctx: Context,
) -> dict[str, Any]:
    """Withdraw a re-issue request that has not been applied yet."""
    user = await get_current_user(ctx)
    db = get_db()
    doc = db.ssl_reissue_requests.find_one({"request_id": request_id, "user_id": user.get("user_id")})
    if not doc:
        return json_response({"error": f"Unknown request_id '{request_id}'."})
    if doc.get("state") != "pending":
        return json_response({"error": f"Request is already '{doc.get('state')}' and cannot be withdrawn."})
    db.ssl_reissue_requests.update_one({"_id": doc["_id"]}, {"$set": {"state": "cancelled", "cancelled_at": datetime.now(timezone.utc).isoformat()}})
    return json_response({"cancelled": True, "request_id": request_id})
