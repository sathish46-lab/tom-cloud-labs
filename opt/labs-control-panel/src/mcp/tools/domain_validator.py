"""
Shared domain validator for the MCP ``add_domain`` tool and the PHP domain
endpoints.

The module is intentionally free of MCP/FastMCP/web-framework imports so it
can be unit-tested against a throwaway mongod and mirrored (same rules, same
messages) in the PHP ``DomainManager``.

Responsibilities:
  * normalize_domain()      — lowercase, strip scheme/www/trailing dot,
                              idna/punycode, reject wildcards and IP literals.
  * validate_add_domain()   — async; zone validation, reserved-name refusal,
                              platform-zone / lab-zone / code-domain /
                              lab-hostname refusal, A-record check for custom
                              domains, subdomain-takeover protection, global
                              uniqueness (DuplicateKeyError).
"""
from __future__ import annotations

import idna
import re
from typing import Any, Optional, Sequence, Tuple

DOMAIN_REGEX = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-zA-Z]{2,}$")
_LABEL_REGEX = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$")

# IP-literal patterns (v4 dotted-quad and v6 bracketed).
_IP_LITERAL_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
_IPV6_LITERAL_RE = re.compile(r"^\[[0-9a-fA-F:]+\]$")

# Generated lab hostname pattern: <32-hex>.<lab-zone> (e.g. platform machine_labs
# instance hostnames derived from the instance hash).
_LAB_HOSTNAME_RE = re.compile(r"^[0-9a-f]{32}\.[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")

# Names that may never be registered as a bare custom domain.
RESERVED_NAMES: frozenset[str] = frozenset({
    "www", "mail", "admin", "api", "ftp", "dev", "test", "staging",
    "ns1", "ns2", "mx", "autodiscover", "webmail", "localhost",
})


class DomainError(Exception):
    """Raised when a domain cannot be registered; carries the refusal message."""


def normalize_domain(domain: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Clean and validate a domain name.

    Returns ``(cleaned_domain, None)`` or ``(None, error_message)``.

    Rules (applied in order, before any uniqueness check):
      * required, non-empty
      * lowercase
      * strip ``http://``/``https://`` and ``www.``
      * strip trailing dot
      * reject wildcards (``*``)
      * reject IP literals (IPv4 dotted-quad, IPv6 bracketed)
      * idna/punycode encode internationalized names
      * valid FQDN format
    """
    if domain is None:
        return None, "domain is required"
    d = str(domain).strip().lower()
    d = d.replace("http://", "").replace("https://", "").replace("www.", "")
    d = d.rstrip(".")
    if not d:
        return None, "domain is required"
    if "*" in d:
        return None, "wildcard domains are not allowed"
    if _IP_LITERAL_RE.match(d) or _IPV6_LITERAL_RE.match(d):
        return None, "IP literals are not allowed"
    try:
        d = idna.encode(d).decode("ascii")
    except idna.IDNAError:
        return None, "invalid domain name (punycode)"
    if not DOMAIN_REGEX.match(d):
        return None, "Invalid domain format"
    return d, None


def _ends_with_dot(domain: str, suffix: str) -> bool:
    return domain == suffix or domain.endswith("." + suffix)


async def validate_add_domain(
    domain: str,
    zone: Optional[str],
    db: Any,
    uid: str,
    server_ip: Optional[str],
    platform_zones: Sequence[str],
    lab_zone: Optional[str],
    code_domain: Optional[str],
    reserved_names: Optional[Sequence[str]] = None,
    resolve_a: Optional[Any] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Validate a domain for ``add_domain``.

    Returns ``(cleaned_domain, None)`` on success or ``(None, error_message)``
    on refusal. The error message is intentionally generic (no hint about any
    other owner) so it can be returned verbatim to the caller.

    Checks (custom path only; platform-zone paths skip DNS/takeover):
      * domain must not equal or be a subdomain of any platform zone,
        the lab zone, or the code domain.
      * domain must not be a reserved name.
      * domain must not match the generated lab-hostname pattern.
      * custom domains must resolve (A record) to ``server_ip``.
      * no subdomain/parent takeover of another user's custom domain.
      * global uniqueness (DuplicateKeyError surfaces here at insert time).

    ``resolve_a`` is an optional async callable ``(domain) -> ip-or-None``;
    defaults to :func:`src.mcp.tools.ssl._resolve_a`. It is injected so the
    validator can be tested without real DNS.
    """
    domain, err = normalize_domain(domain)
    if err:
        return None, err
    reserved = set(reserved_names) if reserved_names is not None else set(RESERVED_NAMES)
    lowered = domain.lower()

    # ---- reserved names ----
    if lowered in reserved:
        return None, f"Domain '{domain}' is reserved"
    # a reserved first label (www, mail, admin, api ...) is also refused
    if lowered.split(".")[0] in reserved:
        return None, f"Domain '{domain}' uses a reserved name"

    if zone:
        # ---- platform zone ----
        zone = (zone or "").strip().lower()
        zone_row = db.platform_zones.find_one({"name": zone, "install_active": True})
        if not zone_row:
            return None, f"Zone '{zone}' is not operated by this install"
        suffix = "." + zone
        if not domain.endswith(suffix):
            return None, f"Domain '{domain}' is not under zone '{zone}' (must end with '{suffix}')"
        prefix = domain[: -len(suffix)]
        if not prefix or "." in prefix or not _LABEL_REGEX.match(prefix):
            return None, f"Zone prefix '{prefix}' must be a single DNS label"
        return domain, None

    # ---- owned (custom) domain ----
    if not server_ip:
        return None, "Platform IP is not configured"

    # refuse names equal to or under any platform zone, the lab zone, or the code domain
    for z in platform_zones:
        z = (z or "").strip().lower()
        if z and _ends_with_dot(lowered, z):
            return None, f"Domain '{domain}' is under platform zone '{z}'"
    if lab_zone and _ends_with_dot(lowered, lab_zone.strip().lower()):
        return None, f"Domain '{domain}' is under the lab zone '{lab_zone}'"
    if code_domain and _ends_with_dot(lowered, code_domain.strip().lower()):
        return None, f"Domain '{domain}' is under the code domain '{code_domain}'"

    # refuse generated lab hostnames (<32-hex>.<zone>)
    if _LAB_HOSTNAME_RE.match(lowered):
        return None, f"Domain '{domain}' is a reserved lab hostname pattern"

    # custom domains must point at the platform IP (ownership proof)
    if resolve_a is None:
        from src.mcp.tools.ssl import _resolve_a as _default_resolve_a  # type: ignore

        resolve_a = _default_resolve_a
    try:
        resolved = await resolve_a(domain)
    except Exception:
        resolved = None
    if resolved != server_ip:
        return None, (
            f"Domain '{domain}' does not point at platform IP {server_ip}. "
            f"Current A record: {resolved}."
        )

    # subdomain-takeover protection (custom domains are namespaced)
    conflict = _subdomain_takeover_conflict(db, domain, uid)
    if conflict is not None:
        return None, f"Domain '{domain}' would take over another registered domain"

    return domain, None


def _subdomain_takeover_conflict(db: Any, domain: str, uid: str) -> Optional[dict]:
    """Return an existing custom (zone-less) domain owned by another user that
    ``domain`` would take over, or None.

    A user may not register a subdomain of, or the parent of, another user's
    custom domain unless they own the parent. Platform-zone domains are not
    protected (namespaced by zone).
    """
    domain_l = domain.lower()
    for doc in db.domains.find({"user_id": {"$ne": uid}}):
        existing = (doc.get("domain") or "").lower()
        if not existing:
            continue
        zone = doc.get("zone")
        if zone:  # platform-zone domains are namespaced, not protected here
            continue
        if domain_l == existing:
            continue  # handled by the unique index
        if domain_l.endswith("." + existing):
            return doc
        if existing.endswith("." + domain_l):
            return doc
    return None
