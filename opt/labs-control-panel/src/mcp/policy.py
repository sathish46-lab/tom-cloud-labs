"""
MCP access policy — single source of truth for what an MCP client can do.

Phase 1 codifies ONLY the rules that exist today:
  * feature_gate master switch (MCP on/off)
  * feature_gate admin-only mode (superuser required)
  * scope requirement (labs:*)
  * tier ladder: user < admin < superuser

Used by BOTH:
  * the tool dispatcher/registry (loader.py guard) — to actually allow/block tools
  * whoami — to report what's allowed

whoami never claims something the dispatcher would refuse, and vice versa.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.config import Config
from src.mcp.db import get_db
from src.mcp.plan_defaults import (
    FEATURE_META,
    PLAN_DEFAULT_LIMITS,
    PLATFORM_MODULE_OFF,
    SUPERUSER_LIMITS,
    USER_TIER_LIMITS,
)
from src.tiers import TIER_ORDER, resolve_tier  # neutral tier module (no MCP dependency)

logger = logging.getLogger(__name__)

# ── in-memory per-user counter cache (45s, capped) ──────────────────────
_counter_cache: Dict[str, Dict[str, Any]] = {}
_COUNTER_CACHE_TTL = 45
_COUNTER_CACHE_MAX = 1024


def _evict_cache_if_needed() -> None:
    if len(_counter_cache) > _COUNTER_CACHE_MAX:
        # drop the oldest 10%
        oldest = sorted(_counter_cache.items(), key=lambda kv: kv[1].get("ts", 0))[: max(1, len(_counter_cache) // 10)]
        for k, _ in oldest:
            _counter_cache.pop(k, None)


def tier_ge(tier: str, minimum: str) -> bool:
    return TIER_ORDER.get(tier, 0) >= TIER_ORDER.get(minimum, 0)


# ── per-tool gate (shared with loader + whoami tools report) ────────────

def tool_gate(
    spec_tier: str,
    policy: "AccessPolicy",
) -> Tuple[bool, Optional[str]]:
    """Return (allowed, reason) for a tool given its registry tier.

    reason is None when allowed; otherwise one of:
      "scope"   — MCP disabled or required scope missing
      "plan"    — admin-only tool but caller is not superuser
    """
    if not policy.can_exec:
        return False, "scope"
    if spec_tier == "admin" and not policy.is_superuser:
        return False, "plan"
    return True, None


# ── AccessPolicy ────────────────────────────────────────────────────────

class AccessPolicy:
    """Resolved access for one user. whoami and the dispatcher share one."""

    def __init__(
        self,
        *,
        user_id: str,
        username: str,
        email: str,
        client_id: str,
        scopes: List[str],
        role: str,
        tier: str,
        mcp_enabled: bool,
        mcp_admin_only: bool,
        can_exec: bool,
        limits: Dict[str, int | None],
        limit_kind: Dict[str, str],
        plan_id: str,
        plan_label: str,
        plan_source: str,
        has_lab_access: bool,
        is_trial: bool,
        ends_at: Optional[str],
        counters: Dict[str, Any],
        visible_tool_names: List[str],
    ):
        self.user_id = user_id
        self.username = username
        self.email = email
        self.client_id = client_id
        self.scopes = list(scopes)
        self.role = role
        self.tier = tier
        self.mcp_enabled = mcp_enabled
        self.mcp_admin_only = mcp_admin_only
        # can_exec computed ONCE (master switch + admin-only + scope).
        self.can_exec = can_exec
        self.limits = limits
        self.limit_kind = limit_kind
        self.plan_id = plan_id
        self.plan_label = plan_label
        self.plan_source = plan_source
        self.has_lab_access = has_lab_access
        self.is_trial = is_trial
        self.ends_at = ends_at
        self.counters = counters
        self.visible_tool_names = list(visible_tool_names)

    # ── derived booleans ──────────────────────────────────────────

    @property
    def is_superuser(self) -> bool:
        return self.tier == "superuser"

    @property
    def is_admin(self) -> bool:
        return self.tier in ("admin", "superuser")

    @property
    def has_scope(self) -> bool:
        return any(s == "labs:*" for s in self.scopes)

    @property
    def can_deploy(self) -> bool:
        return self.can_exec and self.has_scope

    @property
    def can_manage_services(self) -> bool:
        return self.can_exec

    @property
    def can_edit_templates(self) -> bool:
        # templates switched off on this platform (platform_module)
        return False

    @property
    def can_author_templates(self) -> bool:
        return False

    @property
    def can_destroy(self) -> bool:
        return self.is_superuser

    # ── feature evaluation ────────────────────────────────────────

    def feature(self, key: str) -> Dict[str, Any]:
        """Build one access.features[key] entry from meta + limits + counters.

        can is True/False/None:
          True   -> allowed
          False  -> not allowed (why_not says why)
          None   -> permission truly cannot be determined (counter failed on a
                    configured limit)
        """
        meta = FEATURE_META.get(key, {})
        limit = self.limits.get(key)
        limit_kind = self.limit_kind.get(key, "not_configured")
        counter = self.counters.get(key, {})
        used = counter.get("used")
        counter_note = counter.get("note")

        # platform_module features are off on this install
        if key in PLATFORM_MODULE_OFF:
            return {
                "what": meta.get("what", key),
                "limit": limit,
                "limit_kind": limit_kind,
                "used": used,
                "unit": meta.get("unit"),
                "can": False,
                "check_with": meta.get("check_with"),
                "note": meta.get("note") or "switched off on this platform for your account.",
                "decided_by": "platform_module",
                "why_not": meta.get("note") or "switched off on this platform for your account.",
            }

        if limit_kind == "unlimited":
            return {
                "what": meta.get("what", key),
                "limit": None,
                "limit_kind": "unlimited",
                "used": used,
                "unit": meta.get("unit"),
                "can": True,
                "check_with": meta.get("check_with"),
                "note": counter_note,
            }

        if limit_kind == "configured":
            if used is None:
                # counter failed — permission truly cannot be determined
                return {
                    "what": meta.get("what", key),
                    "limit": limit,
                    "limit_kind": "configured",
                    "used": None,
                    "unit": meta.get("unit"),
                    "can": None,
                    "check_with": meta.get("check_with"),
                    "note": counter_note or "usage unavailable",
                    "why_not": "usage could not be measured",
                }
            at_limit = limit is not None and used >= limit
            return {
                "what": meta.get("what", key),
                "limit": limit,
                "limit_kind": "configured",
                "used": used,
                "unit": meta.get("unit"),
                "can": not at_limit,
                "check_with": meta.get("check_with"),
                "note": counter_note,
                **({} if not at_limit else {"why_not": f"limit of {limit} {meta.get('unit', '')} reached"}),
            }

        # not_configured: allowed, no numeric limit.
        # Only surface the counter note when a counter actually ran;
        # features without counters should not leak "usage unavailable".
        if counter_note and used is not None:
            note = counter_note
        else:
            note = "no limit configured on this platform"
        return {
            "what": meta.get("what", key),
            "limit": None,
            "limit_kind": "not_configured",
            "used": used,
            "unit": meta.get("unit"),
            "can": True,
            "check_with": meta.get("check_with"),
            "note": note,
        }

    # ── tools ─────────────────────────────────────────────────────

    def tools_fingerprint(self, available_names: List[str]) -> str:
        names = sorted(available_names)
        return hashlib.sha256("|".join(names).encode()).hexdigest()

    def tools_report(
        self,
        specs: List[Tuple[str, str]],  # (name, tier)
    ) -> Dict[str, Any]:
        """Build the access.tools block from the served tool specs."""
        available: List[str] = []
        hidden_by_reason: Dict[str, List[str]] = {
            "plan": [],
            "scope": [],
            "account_module": [],
            "platform_module": [],
        }
        for name, tier in specs:
            allowed, reason = tool_gate(tier, self)
            if allowed:
                available.append(name)
            elif reason:
                hidden_by_reason.setdefault(reason, []).append(name)
        fingerprint = self.tools_fingerprint(available)
        return {
            "available": len(available),
            "listed": len(specs),
            "hidden": len(specs) - len(available),
            "hidden_by_reason": hidden_by_reason,
            "fingerprint": fingerprint,
            "how_to_read": (
                "available: operations you can run (get_service_info lists them). "
                "listed: tools tools/list shows on this connector."
            ),
            "reasons": (
                "plan: your plan/tier does not include it through this connector; "
                "scope: required MCP scope missing or MCP disabled; "
                "account_module: that module is not enabled for this account; "
                "platform_module: switched off on this whole platform "
                "(Admin > Modules)."
            ),
        }


# ── resolve_access ─────────────────────────────────────────────────────

async def resolve_access(
    user: Dict[str, Any],
    token_scopes: List[str],
    visible_tool_names: Optional[List[str]] = None,
    tool_specs: Optional[List[Tuple[str, str]]] = None,
) -> AccessPolicy:
    """Resolve the full access policy for one user.

    Never raises. Counters fail silently (used: null).
    """
    from src.mcp.feature_gate import is_mcp_admin_only, is_mcp_enabled

    user_id = user.get("user_id")
    username = user.get("username")
    email = user.get("email")
    client_id = user.get("client_id")
    scopes = list(token_scopes or user.get("scopes") or [])

    # role from users collection, using get_ownership_ids-style $in lookup
    role = "user"
    try:
        db = get_db()
        ids = get_ownership_ids(user)
        doc = None
        if user_id:
            doc = db.users.find_one({"user_id": {"$in": ids}}, {"role": 1})
        if not doc and email:
            doc = db.users.find_one({"email": {"$in": [email]}}, {"role": 1})
        if doc:
            role = doc.get("role", "user")
    except Exception as e:
        logger.warning(f"role lookup failed for {user_id}: {e}")

    tier = resolve_tier(role, scopes)

    # feature gate
    try:
        mcp_enabled = await asyncio.to_thread(is_mcp_enabled)
    except Exception as e:
        logger.warning(f"feature gate read failed: {e}")
        mcp_enabled = True
    try:
        mcp_admin_only = await asyncio.to_thread(is_mcp_admin_only)
    except Exception as e:
        logger.warning(f"admin-only read failed: {e}")
        mcp_admin_only = False

    # effective can_exec computed ONCE (master switch + admin-only + scope)
    can_exec = mcp_enabled and (not mcp_admin_only or tier == "superuser") and any(
        s == "labs:*" for s in scopes
    )

    # plan
    plan_id = "default"
    plan_label = "TomCloudLabs"
    plan_source = "external_auth"
    is_trial = False
    ends_at = None
    has_lab_access = can_exec

    # limits per tier
    if tier in ("admin", "superuser"):
        limits = dict(SUPERUSER_LIMITS)
        limit_kind = {k: "unlimited" for k in FEATURE_META}
    else:
        limits = dict(USER_TIER_LIMITS)
        limit_kind = {
            k: ("configured" if v is not None else "not_configured")
            for k, v in USER_TIER_LIMITS.items()
        }

    # storage is configured for everyone via Config.storage_limit_gb
    try:
        storage_limit_gb = int(Config().storage_limit_gb)
    except Exception:
        storage_limit_gb = None
    limits["storage"] = storage_limit_gb
    limit_kind["storage"] = "configured"

    # counters (concurrent, ~2s timeout, never raise) — awaited properly
    counters = await _compute_counters(user, scopes)

    visible = list(visible_tool_names or [])
    specs = list(tool_specs or [])

    return AccessPolicy(
        user_id=user_id or "",
        username=username or "",
        email=email or "",
        client_id=client_id or "",
        scopes=scopes,
        role=role,
        tier=tier,
        mcp_enabled=mcp_enabled,
        mcp_admin_only=mcp_admin_only,
        can_exec=can_exec,
        limits=limits,
        limit_kind=limit_kind,
        plan_id=plan_id,
        plan_label=plan_label,
        plan_source=plan_source,
        has_lab_access=has_lab_access,
        is_trial=is_trial,
        ends_at=ends_at,
        counters=counters,
        visible_tool_names=visible,
    )


# ── counters ────────────────────────────────────────────────────────────

def _cached_counter(user_id: str, feature: str):
    now = time.time()
    entry = _counter_cache.get(f"{user_id}:{feature}")
    if entry and (now - entry.get("ts", 0)) < _COUNTER_CACHE_TTL:
        return entry["value"]
    return None


def _store_counter(user_id: str, feature: str, value: Any) -> None:
    _evict_cache_if_needed()
    _counter_cache[f"{user_id}:{feature}"] = {"ts": time.time(), "value": value}


async def _run_counter(coro_fn, user_id: str, feature: str):
    """Run one counter coroutine with ~2s timeout; cache result; never raise."""
    cached = _cached_counter(user_id, feature)
    if cached is not None:
        return cached
    try:
        value = await asyncio.wait_for(coro_fn(), timeout=2.0)
    except Exception as e:
        logger.warning(f"counter {feature} failed for {user_id}: {e}")
        value = {"used": None, "note": "usage unavailable"}
    # never cache failed results so they can be retried
    if value.get("used") is not None:
        _store_counter(user_id, feature, value)
    return value


async def _compute_counters(user: Dict[str, Any], scopes: List[str]) -> Dict[str, Any]:
    """Compute all feature counters concurrently. Never raises.

    `db` is resolved once in the main thread (so mocking/patching works) and
    passed into each counter closure; pymongo calls run in threads via
    asyncio.to_thread so gather is truly concurrent.
    """
    user_id = user.get("user_id")
    email = user.get("email")
    username = user.get("username")

    # Resolve DB once in the main thread.
    try:
        db = get_db()
    except Exception:
        db = None

    ids = get_ownership_ids(user)

    # ---- labs_running (mirrors list_labs: machine_labs by user identifiers) ----
    async def labs_running():
        def _q():
            if db is None:
                return {"used": None, "note": "usage unavailable"}
            try:
                docs = list(
                    db.machine_labs.find(
                        {"user_id": {"$in": ids}}, {"status": 1}
                    )
                )
                # Count in-flight states (deploying, starting, building) plus
                # running/deployed/healthy — all consume a lab slot.
                active_states = (
                    "running",
                    "deployed",
                    "healthy",
                    "deploying",
                    "starting",
                    "building",
                )
                running = sum(
                    1
                    for d in docs
                    if str(d.get("status")).lower() in active_states
                )
                return {"used": running, "limit": None, "note": None}
            except Exception as e:
                return {"used": None, "note": "usage unavailable"}

        return await asyncio.to_thread(_q)

    # ---- domains (mirrors list_domains: domains by user_id) ----
    async def domains():
        def _q():
            if db is None:
                return {"used": None, "note": "usage unavailable"}
            try:
                count = db.domains.count_documents({"user_id": {"$in": ids}})
                return {"used": count, "limit": None, "note": None}
            except Exception:
                return {"used": None, "note": "usage unavailable"}

        return await asyncio.to_thread(_q)

    # ---- databases (mirrors list_services: _SERVICE_META users collections) ----
    async def databases():
        def _q():
            if db is None:
                return {"used": None, "note": "usage unavailable"}
            try:
                from src.mcp.tools.services import _SERVICE_META  # lazy import

                total = 0
                for _slug, meta in _SERVICE_META.items():
                    users_col = meta.get("users")
                    if not users_col:
                        continue
                    try:
                        total += (
                            db[users_col].count_documents({"user_id": user_id})
                            if user_id
                            else 0
                        )
                    except Exception:
                        pass
                return {"used": total, "limit": None, "note": None}
            except Exception:
                return {"used": None, "note": "usage unavailable"}

        return await asyncio.to_thread(_q)

    # ---- storage (mirrors storage_usage: storage_usage row) ----
    async def storage():
        def _q():
            if db is None:
                return {"used": None, "note": "usage unavailable"}
            try:
                row = None
                for q in (
                    {"user_id": user_id},
                    {"user_id": str(user_id)} if user_id else {},
                    {"user_email": email} if email else {},
                ):
                    if not q:
                        continue
                    try:
                        row = db.storage_usage.find_one(q)
                        if row:
                            break
                    except Exception:
                        row = None
                used_bytes = (row or {}).get("bytes") or 0
                limit_bytes = (row or {}).get("limit_bytes")
                limit_gb = None
                if limit_bytes:
                    limit_gb = round(limit_bytes / (1024 ** 3), 2)
                else:
                    try:
                        limit_gb = int(Config().storage_limit_gb)
                    except Exception:
                        limit_gb = None
                used_gb = round(used_bytes / (1024 ** 3), 2)
                return {
                    "used": used_gb,
                    "limit": limit_gb,
                    "note": None,
                    "used_bytes": used_bytes,
                }
            except Exception:
                return {"used": None, "note": "usage unavailable"}

        return await asyncio.to_thread(_q)

    # ---- vpn_devices (mirrors list_devices: devices by email/user_id) ----
    async def vpn_devices():
        def _q():
            if db is None:
                return {"used": None, "note": "usage unavailable"}
            try:
                count = db.devices.count_documents(
                    {
                        "$and": [
                            {"$or": [{"email": email}, {"user_id": {"$in": ids}}]},
                            {"status": {"$ne": "deleted"}},
                        ]
                    }
                )
                return {"used": count, "limit": None, "note": None}
            except Exception:
                return {"used": None, "note": "usage unavailable"}

        return await asyncio.to_thread(_q)

    # ---- ssh_keys (mirrors list_ssh_keys: ssh_keys by username) ----
    async def ssh_keys():
        def _q():
            if db is None:
                return {"used": None, "note": "usage unavailable"}
            try:
                count = (
                    db.ssh_keys.count_documents({"username": username})
                    if username
                    else 0
                )
                return {"used": count, "limit": None, "note": None}
            except Exception:
                return {"used": None, "note": "usage unavailable"}

        return await asyncio.to_thread(_q)

    counters = await asyncio.gather(
        _run_counter(labs_running, user_id, "labs_running"),
        _run_counter(domains, user_id, "domains"),
        _run_counter(databases, user_id, "databases"),
        _run_counter(storage, user_id, "storage"),
        _run_counter(vpn_devices, user_id, "vpn_devices"),
        _run_counter(ssh_keys, user_id, "ssh_keys"),
    )
    keys = [
        "labs_running",
        "domains",
        "databases",
        "storage",
        "vpn_devices",
        "ssh_keys",
    ]
    out: Dict[str, Any] = {}
    for k, v in zip(keys, counters):
        out[k] = v
    # features without counters default to null used
    for k in FEATURE_META:
        if k not in out:
            out[k] = {"used": None, "limit": None, "note": "usage unavailable"}
    return out


def get_ownership_ids(user: Dict[str, Any]) -> list:
    """Mirror OwnershipResolver.user_identifiers (avoid import cycles).

    Identity keys only: numeric `user_id`, `email`, and legacy 24-hex `_id`.
    `username` is EXCLUDED so a numeric username cannot alias another
    account's numeric user_id.
    """
    ids = []
    uid = user.get("user_id")
    if uid is not None:
        ids.append(uid)
        if not isinstance(uid, str):
            ids.append(str(uid))
        try:
            ids.append(int(uid))
        except (TypeError, ValueError):
            pass
    email = user.get("email")
    if email is not None:
        ids.append(email)
        ids.append(str(email))
    oid = user.get("_id")
    if oid is not None and isinstance(oid, str):
        ids.append(oid)
    seen = set()
    return [v for v in ids if v is not None and not (v in seen or seen.add(v))]
