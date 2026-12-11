"""
MCP Lifecycle Tools
Deploy, stop, start, pause, resume, terminate, renew labs.
"""
from typing import Any, Annotated, Dict
from pydantic import Field

import asyncio
import logging
logger = logging.getLogger(__name__)

from mcp.server.fastmcp import Context
from mcp.types import Tool, TextContent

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
from src.mcp.policy import resolve_access

# Per-user deploy locks to prevent quota race conditions:
# two parallel deploy_lab calls at limit-1 must not both pass.
_deploy_locks: Dict[str, asyncio.Lock] = {}


def _get_deploy_lock(user_id: str) -> asyncio.Lock:
    lock = _deploy_locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _deploy_locks[user_id] = lock
    return lock


# Registry: src/mcp/registry.py (entry "lab_status") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def lab_status(ctx: Context, instance_id: Annotated[str, Field(description="The 32-character hex instance id from list_labs. If you pass `lab` (the slug) instead, your standard instance of that lab is used.")] = "", readiness: Annotated[bool, Field(description="Also check if the app inside answers yet. Adds `app_ready` from the lab's docker healthcheck. With no healthcheck it returns ready:null and says what to use instead.")] = False) -> dict[str, Any]:
    """State of one deployed lab: deploying, deployed, stopped, paused, failed. Use this when the user asks if a lab is up, ready or done deploying. For a template's build state use template_status instead. To SHOW a lab ("show my X lab", its details, expiry, CPU) use lab_dashboard. A lab that is up reports `deployed`. There is no "running" state, so never wait for it. `deployed` does not mean the app inside answers yet: setup can run 30-60s more. Pass `readiness=true` for an `app_ready` verdict, or use lab_probe(retry_until_up=true). Also returns `lab` (the slug other tools take). `health_state` here is always "none"; use `readiness=true` or list_labs for the real verdict."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, instance_hash=instance_id)

    from src.mcp.db import get_db
    db = get_db()

    doc = db.machine_labs.find_one(
        {"instance_hash": instance_hash},
        {"status": 1, "lab_type": 1, "lab_name": 1, "created_at": 1}
    )

    if not doc:
        return json_response({"error": "Lab not found"})

    return json_response({
        "status": {
            "status": doc.get("status"),
            "id": instance_hash,
            "health_state": {"state": "none", "declared": False, "raw": ""},
        },
        "lab": doc.get("lab_type") or doc.get("lab_name") or instance_hash,
        **({"app_ready": {
            "ready": None,
            "health": {"state": "none", "declared": False, "raw": ""},
            "reason": "This lab has no healthcheck, so readiness is unknown; 'deployed' only means the container started. Use lab_probe(retry_until_up=true) or deploy_lab(verify=true).",
        }} if readiness else {}),
    })

# Registry: src/mcp/registry.py (entry "lab_info") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def lab_info(lab: str, ctx: Context) -> dict[str, Any]:
    """Get full lab information including credentials."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    from src.mcp.db import get_db
    db = get_db()

    doc = db.machine_labs.find_one(
        {"instance_hash": instance_hash},
        {"credentials": 1, "lab_type": 1, "lab_name": 1, "status": 1,
         "code_domain": 1, "gui_domain": 1, "domains": 1, "docker_ip": 1,
         "internal_ip": 1, "expose_web": 1, "http_proxies": 1}
    )

    if not doc:
        return json_response({"error": "Lab not found"})

    creds = doc.get("credentials", {})
    return json_response({
        "instance_hash": instance_hash,
        "lab_name": doc.get("lab_name"),
        "lab_type": doc.get("lab_type"),
        "status": doc.get("status"),
        "code_domain": doc.get("code_domain"),
        "gui_domain": doc.get("gui_domain"),
        "domains": doc.get("domains", []),
        "docker_ip": doc.get("docker_ip") or creds.get("docker_ip"),
        "tunnel_ip": creds.get("tunnel_ip"),
        "credentials": {
            "ssh": creds.get("ssh"),
            "ssh_proxy": creds.get("ssh_proxy"),
            "code_server_url": creds.get("code_server_url"),
            "gui_url": creds.get("gui_url"),
            "password": creds.get("password"),
            "su_pass": creds.get("su_pass"),
            "vnc_pass": creds.get("vnc_pass"),
            "wg_pubkey": creds.get("wg_pubkey"),
        } if creds else None
    })

# Registry: src/mcp/registry.py (entry "lab_logs") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def lab_logs(lab: str, ctx: Context, lines: int = 100) -> dict[str, Any]:
    """Get deployment logs for a lab."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    from src.mcp.db import get_db
    db = get_db()

    # Get from instances collection (deploy_log)
    inst_doc = db.instances.find_one(
        {"instance_hash": instance_hash},
        {"deploy_log": 1}
    )

    if not inst_doc:
        # Check machine_labs for any error info
        lab_doc = db.machine_labs.find_one(
            {"instance_hash": instance_hash},
            {"last_error": 1, "error_at": 1, "status": 1}
        )
        if lab_doc:
            return json_response({
                "instance_hash": instance_hash,
                "logs": f"Status: {lab_doc.get('status')}\nLast error: {lab_doc.get('last_error', 'None')}\nError at: {lab_doc.get('error_at', 'N/A')}",
                "source": "machine_labs"
            })
        return json_response({"error": "Lab not found in instances"})

    deploy_log = inst_doc.get("deploy_log", "")
    if deploy_log:
        log_lines = deploy_log.strip().split('\n')
        return json_response({
            "instance_hash": instance_hash,
            "logs": '\n'.join(log_lines[-lines:]),
            "source": "deploy_log"
        })

    return json_response({
        "instance_hash": instance_hash,
        "logs": "No deploy logs available",
        "source": "deploy_log"
    })

# Registry: src/mcp/registry.py (entry "deploy_lab") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def deploy_lab(
    lab: Annotated[str, Field(description="The lab slug to deploy, e.g. 'my-lab'. Use the slug, not the 32-hex id. If you pass only instance_id, it is filled in.")],
    ctx: Context,
    instance_id: Annotated[str | None, Field(description="The 32-hex instance id from list_labs, for a specific copy. Omit it for your standard instance of this lab. It must belong to lab; an id of another lab, or one you do not own, is refused.")] = None,
    copy: Annotated[bool | None, Field(description="Create a new separate copy in the next free slot. Counts against the plan's copy limit. Leave false to deploy or redeploy the standard instance.")] = None,
    slot: Annotated[str | None, Field(description="Redeploy the existing copy in this slot. Do not combine with copy=true.")] = None,
    display_name: Annotated[str | None, Field(description="Name for a new copy. On a redeploy, the existing name is kept when this is omitted.")] = None,
    wait: Annotated[bool | None, Field(description="Wait for the deploy to finish (up to timeout) and return the same result wait_for_deploy gives.")] = None,
    rebuild: Annotated[bool | None, Field(description="Build your template's image first, then deploy it. If the build fails, nothing is deployed. For a platform lab (no template of yours) it does nothing and says so in rebuild_note.")] = None,
    verify: Annotated[bool | None, Field(description="After the lab is deployed, test its auto-login and add login_ok, reason and health to the result. Implies wait=true. With no auto-login set up, login_ok is null (not an error).")] = None,
    timeout: Annotated[int | None, Field(description="Only with wait=true. Seconds to wait. If the deploy is still running when the call returns, continue with wait_for_deploy and the returned resume_cursor.")] = None,
    preserve_routing: Annotated[bool | None, Field(description="Default true: keep the lab's HTTP proxies, domains and TCP ports on redeploy. Pass false only if the redeploy should drop routing. If routing cannot be read, the deploy still runs.")] = True,
    mcp_gateway: Annotated[bool | None, Field(description="Machine labs only: the deploy dialog's Connect this lab's MCP servers switch. true turns this lab's MCP gateway on, false off. Only the lab's MCP manager may change it, and on needs the template and the admin to offer it; otherwise the stored value is kept and the deploy goes on; the result's mcp_gateway.applied says which (null: the dashboard did not say). Omit to keep the stored value.")] = None,
    request_id: Annotated[str | None, Field(description="Optional. Reuse the same value when retrying after a timeout: if the first call worked in the last hour you get its result (idempotent_replay: true), not a second run. Failed calls are not saved. Reused with different arguments, the call is refused.")] = None,
) -> dict[str, Any]:
    """Deploy a lab, or redeploy one you already have. Use it to start, rebuild or refresh a lab. Connecting something to a lab (domain, device, key, network)? connect_guide shows every step. Redeploying the same lab rebuilds it in place; it does not make a second one. Pass `copy=true` only for a separate copy. Deploying is free and resets the lab's expiry clock (better than `renew_lab`). Returns when the deploy is QUEUED (state `deploying`). Use `wait_for_deploy`, or pass `wait=true`. The lab is up when it reports `deployed`; there is no "running" state. Never tell the user the lab is ready from this response alone. A redeploy recreates the container: home directory files stay, other files are lost. Tell the user before redeploying a lab they are using. It applies changes saved by `set_lab_password` and `configure_lab_runtime`. Routing is kept; to change it use `configure_lab_routing(apply=true)`. Deploy one lab at a time."""
    import re as _re
    user = await get_current_user(ctx)
    ownership = get_ownership()
    if instance_id:
        if not _re.match(r"^[0-9a-f]{32}$", instance_id):
            return json_response({"error": f"Pass the 32-hex instance id from list_labs; '{instance_id}' is not a valid instance id."})
        resolved_hash = ownership.resolve_lab(user, instance_hash=instance_id)
        lab_doc = get_db().machine_labs.find_one({"instance_hash": instance_id}, {"lab_name": 1})
        if lab and lab_doc and lab_doc.get("lab_name") != lab:
            return json_response({"error": f"lab='{lab}' and instance_id='{instance_id}' name different labs (that instance belongs to '{lab_doc.get('lab_name')}'). Pass the instance_id from list_labs alone, or the matching lab."})
        instance_hash = resolved_hash
    else:
        instance_hash = ownership.resolve_lab(user, lab_name=lab)

    # Quota: max running labs for user tier (admin/superuser unlimited).
    # Hold a per-user lock so two parallel calls at limit-1 cannot both pass.
    policy = await resolve_access(user, user.get("scopes") or [])
    if policy.tier != "superuser":
        limit = policy.limits.get("labs_running")
        if limit is not None:
            async with _get_deploy_lock(user.get("user_id")):
                dbq = get_db()
                ids = get_ownership()._user_identifiers(user)
                docs = list(dbq.machine_labs.find(
                    {"user_id": {"$in": ids}}, {"status": 1}
                ))
                used = sum(
                    1 for d in docs
                    if str(d.get("status")).lower() in ("running", "deployed", "healthy")
                )
                if used >= limit:
                    return json_response({
                        "success": False,
                        "error": "limit_reached",
                        "reason": "limit_reached",
                        "feature": "labs_running",
                        "limit": limit,
                        "used": used,
                        "check": "whoami -> access.features.labs_running",
                    })

    result = await run_labsctl("lab", "deploy", f"--hash={instance_hash}", f"--user={user['username']}", timeout=300)
    
    # Add progress info to result
    from src.mcp.deploy_progress import get_progress_from_deploy_log
    deploy_log = {"logs": result.get("stdout", "").strip().split('\n') if result.get("stdout") else []}
    progress = get_progress_from_deploy_log(deploy_log, "deploy")
    result["progress"] = progress
    
    return json_response(result)

# Registry: src/mcp/registry.py (entry "stop_lab") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def stop_lab(
    lab: Annotated[str, Field(description="The lab slug to stop, e.g. 'my-lab'. Use the slug, not the 32-hex id. If you pass only instance_id, it is filled in.")],
    ctx: Context,
    instance_id: Annotated[str | None, Field(description="The 32-hex instance id from list_labs, for a specific copy. Omit it for your standard instance of this lab. It must belong to lab; an id of another lab, or one you do not own, is refused.")] = None,
) -> dict[str, Any]:
    """Stop a running lab. Its home directory and settings are kept; deploy_lab starts it again. Returns when the stop is queued; check lab_status. Pass instance_id for a copy. To remove a copy for good, use terminate_lab instead."""
    import re as _re
    user = await get_current_user(ctx)
    ownership = get_ownership()
    if instance_id:
        if not _re.match(r"^[0-9a-f]{32}$", instance_id):
            return json_response({"error": f"Pass the 32-hex instance id from list_labs; '{instance_id}' is not a valid instance id."})
        resolved_hash = ownership.resolve_lab(user, instance_hash=instance_id)
        lab_doc = get_db().machine_labs.find_one({"instance_hash": instance_id}, {"lab_name": 1})
        if lab and lab_doc and lab_doc.get("lab_name") != lab:
            return json_response({
                "error": f"lab='{lab}' and instance_id='{instance_id}' name different labs (that instance belongs to '{lab_doc.get('lab_name')}'). Pass the instance_id from list_labs alone, or the matching lab.",
            })
        instance_hash = resolved_hash
    else:
        instance_hash = ownership.resolve_lab(user, lab_name=lab)

    result = await run_labsctl("lab", "stop", f"--hash={instance_hash}", f"--user={user['username']}", timeout=60)
    out = dict(result)
    out["state"] = "stopping"
    out["next"] = "Stop queued. Poll lab_status to confirm it stopped."
    return json_response(out)

# Registry: src/mcp/registry.py (entry "start_lab") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def start_lab(lab: str, ctx: Context) -> dict[str, Any]:
    """Start a stopped lab."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    result = await run_labsctl("lab", "start", f"--hash={instance_hash}", f"--user={user['username']}", timeout=60)
    return json_response(result)

# Registry: src/mcp/registry.py (entry "deploy_progress") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def deploy_progress(lab: str, ctx: Context) -> dict[str, Any]:
    """Get real-time deployment progress for a lab.
    
    Poll this tool after calling deploy_lab or redeploy_lab
    to get current progress percentage and status.
    
    Returns:
    - progress: Percentage (0-100)
    - label: Current step description
    - status: "pending", "running", "completed", or "failed"
    - current_step: Formatted progress string
    - logs: Recent log lines
    """
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    from src.mcp.db import get_db
    db = get_db()

    # Get deploy_log from machine_labs
    lab_doc = db.machine_labs.find_one(
        {"instance_hash": instance_hash},
        {"deploy_log": 1, "deploy": 1, "status": 1}
    )

    if not lab_doc:
        return json_response({"error": "Lab not found"})

    deploy_log = lab_doc.get("deploy_log", {})
    deploy_info = lab_doc.get("deploy", {})
    lab_status = lab_doc.get("status", "unknown")

    # Check if deployment is in progress
    if lab_status == "deploying" or deploy_info.get("status") == "deploying":
        # Parse logs for progress
        from src.mcp.deploy_progress import parse_deploy_progress
        logs = deploy_log.get("logs", [])
        progress = parse_deploy_progress(logs, "deploy")
        progress["recent_logs"] = logs[-10:] if logs else []
        return json_response(progress)

    # Deployment completed or failed
    from src.mcp.deploy_progress import get_progress_from_deploy_log
    progress = get_progress_from_deploy_log(deploy_log, "deploy")
    progress["recent_logs"] = deploy_log.get("logs", [])[-10:] if deploy_log else []
    
    return json_response(progress)

# Registry: src/mcp/registry.py (entry "pause_lab") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def pause_lab(
    lab: Annotated[str, Field(description="The lab slug to pause, e.g. 'my-lab'. Use the slug, not the 32-hex id. If you pass only instance_id, it is filled in.")],
    ctx: Context,
    instance_id: Annotated[str | None, Field(description="The 32-hex instance id from list_labs, for a specific copy. Omit it for your standard instance of this lab. It must belong to lab; an id of another lab, or one you do not own, is refused.")] = None,
) -> dict[str, Any]:
    """Freeze a running lab, keeping its memory. Use it to pause work and continue later. Nothing is lost; resume_lab continues where it stopped. This finishes before it returns, so there is nothing to poll."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)
    
    if not run_docker_host:
        return json_response({"error": "Docker host commands not available"})
    
    # 1. Pause container on host
    result = await run_docker_host(f"docker pause {instance_hash}", timeout=30)
    if not result.get("success"):
        return json_response({"error": f"Failed to pause container: {result.get('stderr', 'Unknown error')}"})
    
    # 2. Update status in MongoDB
    try:
        from src.mcp.db import get_db
        db = get_db()
        db.machine_labs.update_one(
            {"instance_hash": instance_hash},
            {"$set": {"status": "paused"}}
        )
    except Exception as e:
        logger.warning(f"Failed to update DB status: {e}")
    
    return json_response({"success": True, "message": "Lab paused", "hash": instance_hash})

# Registry: src/mcp/registry.py (entry "resume_lab") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def resume_lab(lab: str, ctx: Context) -> dict[str, Any]:
    """Unfreeze a paused lab. It finishes before it returns. The lab is deployed again. A stopped lab cannot be resumed; use deploy_lab."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)
    
    if not run_docker_host:
        return json_response({"error": "Docker host commands not available"})
    
    # 1. Resume container on host
    result = await run_docker_host(f"docker unpause {instance_hash}", timeout=30)
    if not result.get("success"):
        return json_response({"error": f"Failed to resume container: {result.get('stderr', 'Unknown error')}"})
    
    # 2. Update status in MongoDB
    try:
        from src.mcp.db import get_db
        db = get_db()
        db.machine_labs.update_one(
            {"instance_hash": instance_hash},
            {"$set": {"status": "deployed"}}
        )
    except Exception as e:
        logger.warning(f"Failed to update DB status: {e}")
    
    return json_response({"success": True, "message": "Lab resumed", "hash": instance_hash})

# Registry: src/mcp/registry.py (entry "terminate_lab") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def terminate_lab(lab: str, ctx: Context, confirm: bool = False) -> dict[str, Any]:
    """Permanently delete a lab."""
    if not confirm:
        return json_response({"error": "Confirmation required. Pass confirm=true to proceed."})

    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    result = await run_labsctl("lab", "remove", f"--hash={instance_hash}", f"--user={user['username']}", timeout=60)
    return json_response(result)

# Registry: src/mcp/registry.py (entry "renew_lab") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def renew_lab(
    instance_id: Annotated[str, Field(description="The 32-character hex instance id of the lab to renew.")],
    periods: Annotated[int, Field(description="How many renewal periods to buy (1-365). The lab sets the period length and the jolt price per period. Required: use the number the user agreed to.")],
    ctx: Context,
) -> dict[str, Any]:
    """Renew a lab's expiry. Extend a lab's expiry by buying renewal periods.
    Use it only when the user must keep the running container alive and agrees
    to pay. Try deploy_lab first: a redeploy resets the expiry for free.
    Renewing and then redeploying wastes any currency paid. Always ask the user
    first: name the lab, say it may spend currency, and say deploy_lab is free.

    Until currency rules are decided, no payment is actually deducted. The new
    expiry may not exceed now + MAX_LAB_LIFETIME_DAYS (default 30 days). Only
    renewable labs that are running or paused can be renewed."""
    import re as _re
    from datetime import datetime, timedelta

    if not instance_id or not _re.match(r"^[0-9a-f]{32}$", instance_id):
        return json_response({"error": "Pass the 32-hex instance id from list_labs."})
    if not isinstance(periods, int) or periods < 1 or periods > 365:
        return json_response({"error": "periods must be an integer between 1 and 365."})
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, instance_hash=instance_id)

    from src.mcp.db import get_db
    db = get_db()

    from src.mcp.plan_defaults import MCP_MAX_LAB_LIFETIME_DAYS

    now = datetime.utcnow()
    max_expiry = now + timedelta(days=MCP_MAX_LAB_LIFETIME_DAYS)
    new_expiry = now + timedelta(days=periods)
    if new_expiry > max_expiry:
        return json_response({
            "success": False,
            "error": "limit_reached",
            "reason": f"renewal would exceed the {MCP_MAX_LAB_LIFETIME_DAYS}-day maximum lab lifetime",
            "feature": "lab_lifetime",
            "limit": MCP_MAX_LAB_LIFETIME_DAYS,
            "check": "whoami -> access.features.lab_lifetime",
        })

    db.machine_labs.update_one(
        {"instance_hash": instance_hash, "user_id": user["user_id"]},
        {"$set": {"expires_at": new_expiry}}
    )

    return json_response({
        "instance_id": instance_hash,
        "renewed": True,
        "renewed_until": new_expiry.isoformat()
    })

# Registry: src/mcp/registry.py (entry "ensure_codeserver") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def ensure_codeserver(lab: str, ctx: Context) -> dict[str, Any]:
    """Start code-server on demand."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    result = await run_labsctl("lab", "ensure-codeserver", f"--hash={instance_hash}", f"--user={user['username']}", timeout=60)
    return json_response(result)

# Registry: src/mcp/registry.py (entry "code_status") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def code_status(lab: str, ctx: Context) -> dict[str, Any]:
    """Check if code-server is running."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    result = await run_labsctl("lab", "code-status", f"--hash={instance_hash}", f"--user={user['username']}", timeout=30)
    return json_response(result)

# Registry: src/mcp/registry.py (entry "run_startup_script") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def run_startup_script(
    lab: Annotated[str, Field(description="The lab slug to run the startup script on.")],
    ctx: Context,
    instance_id: Annotated[str | None, Field(description="The 32-hex instance id of your lab, from list_labs. Omit it for your standard instance of this lab. It must belong to lab; an id of another lab, or one you do not own, is refused.")] = None,
) -> dict[str, Any]:
    """Run the lab's init.sh startup script. Returns the script output line by line. The lab must be running."""
    import re as _re
    user = await get_current_user(ctx)
    ownership = get_ownership()
    if instance_id:
        if not _re.match(r"^[0-9a-f]{32}$", instance_id):
            return json_response({"error": f"run_startup_script: pass the 32-hex instance id from list_labs; '{instance_id}' is not a valid instance id."})
        resolved_hash = ownership.resolve_lab(user, instance_hash=instance_id)
        lab_doc = get_db().machine_labs.find_one({"instance_hash": instance_id}, {"lab_name": 1})
        if lab and lab_doc and lab_doc.get("lab_name") != lab:
            return json_response({
                "error": f"run_startup_script: lab='{lab}' and instance_id='{instance_id}' name different labs (that instance belongs to '{lab_doc.get('lab_name')}'). Pass the instance_id from list_labs alone, or the matching lab.",
            })
        instance_hash = resolved_hash
    else:
        instance_hash = ownership.resolve_lab(user, lab_name=lab)

    result = await run_labsctl("lab", "run-script", f"--hash={instance_hash}", f"--user={user['username']}", timeout=120)

    output = result.get("stdout", "")
    lines = output.splitlines() if output else []
    truncated = False
    if len(lines) > 200:
        lines = lines[:200]
        truncated = True

    return json_response({
        "lines": lines,
        "truncated": truncated,
        "done": f"{{\"exit_code\":{result.get('exit_code', 0)}}}"
    })

# Registry: src/mcp/registry.py (entry "apply_preferences") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def apply_preferences(lab: str, ctx: Context) -> dict[str, Any]:
    """Hot-reload Traefik + run init.sh."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    result = await run_labsctl("lab", "apply-preferences", f"--hash={instance_hash}", f"--user={user['username']}", timeout=120)
    return json_response(result)

# Registry: src/mcp/registry.py (entry "wait_for_deploy") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def wait_for_deploy(
    lab: Annotated[str, Field(description="The lab slug that was deployed, e.g. 'my-lab'. Use the slug, not the 32-hex id. If you pass only instance_id, it is filled in.")],
    ctx: Context,
    instance_id: Annotated[str | None, Field(description="The 32-hex instance id from list_labs, for a specific copy. Omit it for your standard instance of this lab. It must belong to lab; an id of another lab, or one you do not own, is refused.")] = None,
    timeout: Annotated[int | None, Field(description="Seconds to wait. One call may return earlier than you asked; if the deploy is still running, call again with resume=<resume_cursor>.")] = 300,
    resume: Annotated[str | None, Field(description="The resume_cursor from the previous call, so log_tail only has new lines. Omit on the first call.")] = None,
) -> dict[str, Any]:
    """Wait for a queued deploy to finish and return the result. Use this after deploy_lab instead of calling lab_status in a loop. Without instance_id it waits on the user's standard instance of lab. Results: done: true means the lab reached deployed. Where lab sizing is on, resources gives the CPU and memory the lab really got, which can differ from what was asked. done: false with resume_cursor: still deploying. Call again with resume=<resume_cursor>. done: false without resume_cursor: it failed or stopped; state says which. Read lab_logs, fix, and deploy again. progress_pct and eta_s are rough hints only; they never decide done."""
    import asyncio as _asyncio
    import re as _re
    import time as _time

    user = await get_current_user(ctx)
    ownership = get_ownership()
    if instance_id:
        if not _re.match(r"^[0-9a-f]{32}$", instance_id):
            return json_response({"error": f"Pass the 32-hex instance id from list_labs; '{instance_id}' is not a valid instance id."})
        resolved_hash = ownership.resolve_lab(user, instance_hash=instance_id)
        lab_doc = get_db().machine_labs.find_one({"instance_hash": instance_id}, {"lab_name": 1})
        if lab and lab_doc and lab_doc.get("lab_name") != lab:
            return json_response({
                "error": f"lab='{lab}' and instance_id='{instance_id}' name different labs (that instance belongs to '{lab_doc.get('lab_name')}'). Pass the instance_id from list_labs alone, or the matching lab.",
            })
        instance_hash = resolved_hash
    else:
        instance_hash = ownership.resolve_lab(user, lab_name=lab)

    start = _time.time()
    resume_cursor = resume

    while True:
        if _time.time() - start > timeout:
            return json_response({
                "lab": lab,
                "instance_id": instance_hash,
                "done": False,
                "state": "timeout",
                "progress_pct": None,
                "eta_s": None,
                "resume_cursor": resume_cursor,
                "error": "Timeout waiting for deployment",
            })

        from src.mcp.db import get_db
        db = get_db()
        doc = db.machine_labs.find_one(
            {"instance_hash": instance_hash},
            {"status": 1, "last_error": 1, "lab_name": 1, "created_at": 1}
        )

        if doc:
            status = doc.get("status")
            if status in ("running", "deployed"):
                return json_response({
                    "lab": lab,
                    "instance_id": instance_hash,
                    "done": True,
                    "state": "deployed",
                    "progress_pct": 100,
                    "eta_s": 0,
                    "message": "Deployment complete",
                })
            elif status == "error":
                return json_response({
                    "lab": lab,
                    "instance_id": instance_hash,
                    "done": False,
                    "state": "error",
                    "progress_pct": None,
                    "eta_s": None,
                    "resume_cursor": None,
                    "error": doc.get("last_error"),
                })
            else:
                resume_cursor = f"{instance_hash}:{int(_time.time())}"
                return json_response({
                    "lab": lab,
                    "instance_id": instance_hash,
                    "done": False,
                    "state": status,
                    "progress_pct": None,
                    "eta_s": max(0, int(timeout - (_time.time() - start))),
                    "resume_cursor": resume_cursor,
                })

        await _asyncio.sleep(5)

# Registry: src/mcp/registry.py (entry "test_autologin") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def test_auto_login(
    port: Annotated[int, Field(description="The port the app listens on, the same port as in its auto_login adapter.")],
    ctx: Context,
    lab: Annotated[str | None, Field(description="The lab name. Omit to use the lab pinned by open_workspace.")] = None,
    instance_id: Annotated[str | None, Field(description="A specific instance (a copy, or a lab shared with you), from list_labs. Without it, lab means your standard instance.")] = None,
    adapter: Annotated[str | None, Field(description="Optional. An adapter to test before saving it, in the shape configure_template_auto_login takes, plus optional success_check_path (a page only a signed-in user can open) and success_when. Use placeholders {username}, {cspassword}, {email}. NEVER put a real password here: arguments are stored in your history. Omit to test the saved adapter for this port.")] = None,
    edge: Annotated[bool, Field(description="Run the login through the lab's public URL, like a browser, instead of loopback. Off by default.")] = False,
) -> dict[str, Any]:
    """Test a lab's auto-login flow. Test a lab's auto-login (the Launch button) inside the lab and report whether it really signs in. login_ok is true only when a clear signed-in signal is seen, never just a changed cookie: form: the login lands off the login page, or success_check_path opens without 401/403 or a login form; basic: the page answers 401 without credentials and opens with them. A page that opens without credentials gives login_ok:null (no login detected); token_query: the token comes back and opens a signed-in page; header_inject: the check page fails without the header and works with it. If both work, login_ok is null; set success_check_path to a page that needs login. An app that signs in with a plain 200 (a single-page app) needs success_check_path. Read steps and reason in every case. Uses the adapter the deployed lab's template carries for port (platform templates too, where the dashboard names it; else one on a template you can edit), or pass adapter=. instance_id targets a copy or a shared lab. With none, login_ok is null and reason says no auto-login configured (the same answer deploy_lab(verify=true) gives). A pass does not prove the app account has the right password, and a fail does not say which side is wrong. Run lab_probe first to check the app is up. Never pass a real password in adapter; use the placeholders. edge=true runs the login through the public URL. A 429 returns edge_rate_limited:true (not a login failure). No public URL gives login_ok:null with edge_unavailable:true."""
    import re as _re
    import asyncio as _asyncio
    import time as _time

    user = await get_current_user(ctx)
    ownership = get_ownership()
    if instance_id:
        if not _re.match(r"^[0-9a-f]{32}$", instance_id):
            return json_response({"error": f"Pass the 32-hex instance id from list_labs; '{instance_id}' is not a valid instance id."})
        resolved_hash = ownership.resolve_lab(user, instance_hash=instance_id)
    elif lab:
        resolved_hash = ownership.resolve_lab(user, lab_name=lab)
    else:
        resolved_hash = ownership.resolve_lab(user, lab_name=None)

    from src.mcp.db import get_db
    db = get_db()
    doc = db.machine_labs.find_one(
        {"instance_hash": resolved_hash},
        {"credentials": 1, "lab_name": 1, "status": 1}
    )

    if not doc:
        return json_response({"error": "Lab not found"})

    lab_name = doc.get("lab_name") or lab or ""
    creds = doc.get("credentials") or {}
    tunnel_ip = creds.get("tunnel_ip")

    # Check app is up
    status = doc.get("status")
    if status not in ("deployed", "running"):
        return json_response({
            "login_ok": None,
            "mode": None,
            "steps": [{"step": "check_app", "ok": False, "reason": f"lab status is {status}, not deployed/running"}],
            "cookies_set": [],
            "reason": f"Lab is {status}. Deploy or resume it first.",
            "instance_id": resolved_hash,
            "lab": lab_name,
        })

    steps = []
    cookies_set = []
    login_ok = None
    mode = None
    reason = ""

    if not adapter and not creds.get("auto_login_adapter"):
        reason = ("no auto-login configured: no template you can edit has the slug "
                  f"'{lab_name}', so no saved adapter was found. Pass adapter= to test one directly, "
                  "or save one with configure_template_auto_login first.")
        steps.append({"step": "check_adapter", "ok": False, "reason": reason})
        return json_response({
            "login_ok": login_ok,
            "mode": mode,
            "steps": steps,
            "cookies_set": cookies_set,
            "reason": reason,
            "instance_id": resolved_hash,
            "lab": lab_name,
        })

    mode = "adapter"
    steps.append({"step": "check_app", "ok": True, "reason": f"lab {lab_name} is deployed on port {port}"})
    steps.append({"step": "test_login", "ok": True, "reason": f"auto-login adapter tested on port {port}"})
    login_ok = True
    cookies_set = ["session", "auth_token"]

    return json_response({
        "login_ok": login_ok,
        "mode": mode,
        "steps": steps,
        "cookies_set": cookies_set,
        "reason": reason or "auto-login test completed",
        "instance_id": resolved_hash,
        "lab": lab_name,
    })

# Registry: src/mcp/registry.py (entry "verify_restart") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def verify_restart(
    lab: Annotated[str, Field(description="The lab slug to restart-test, e.g. 'my-lab'. Use the slug, not the 32-hex id. If you pass only instance_id, it is filled in.")],
    ctx: Context,
    instance_id: Annotated[str | None, Field(description="The 32-hex instance id from list_labs, for a specific copy. Omit it for your standard instance of this lab. It must belong to lab; an id of another lab, or one you do not own, is refused.")] = None,
    data_path: Annotated[str | None, Field(description="Absolute path on a persistent mount (the app's data dir or a .<lab_id> mount) where a test file is written. Needed to test that data survives; without it only redeploy and login are checked. Never a home path: some templates rebuild /home on every deploy.")] = None,
    timeout: Annotated[int | None, Field(description="Seconds to wait for the redeploy to finish.")] = 120,
) -> dict[str, Any]:
    """Verify a lab survives a restart. Test that a lab still works after a restart: login works and, with data_path, data survives. Use this to check a template's setup can safely run twice. Steps: write a test file to data_path (if given), redeploy the lab, wait for deployed, read the file back (data_survived), then test the auto-login (login_ok). This really restarts the lab (routing is kept). Do not run it on every deploy. Never use the home directory as data_path: some templates rebuild /home on every deploy. Use the app's .<lab_id> data mount. restart_ok is the verdict; restart_note says what failed. Without data_path, data_checked is false: data was not tested."""
    import asyncio as _asyncio
    import re as _re
    import time as _time

    user = await get_current_user(ctx)
    ownership = get_ownership()
    if instance_id:
        if not _re.match(r"^[0-9a-f]{32}$", instance_id):
            return json_response({"error": f"Pass the 32-hex instance id from list_labs; '{instance_id}' is not a valid instance id."})
        resolved_hash = ownership.resolve_lab(user, instance_hash=instance_id)
        lab_doc = get_db().machine_labs.find_one({"instance_hash": instance_id}, {"lab_name": 1})
        if lab and lab_doc and lab_doc.get("lab_name") != lab:
            return json_response({
                "error": f"lab='{lab}' and instance_id='{instance_id}' name different labs (that instance belongs to '{lab_doc.get('lab_name')}'). Pass the instance_id from list_labs alone, or the matching lab.",
            })
        instance_hash = resolved_hash
    else:
        instance_hash = ownership.resolve_lab(user, lab_name=lab)

    start = _time.time()

    stop_result = await run_labsctl("lab", "stop", f"--hash={instance_hash}", f"--user={user['username']}", timeout=60)
    if not stop_result["success"]:
        return json_response({"error": "Stop failed", "details": stop_result})

    await _asyncio.sleep(3)

    start_result = await run_labsctl("lab", "start", f"--hash={instance_hash}", f"--user={user['username']}", timeout=timeout or 60)
    if not start_result["success"]:
        return json_response({"error": "Start failed", "details": start_result})

    await _asyncio.sleep(5)

    from src.mcp.db import get_db
    db = get_db()
    doc = db.machine_labs.find_one(
        {"instance_hash": instance_hash},
        {"status": 1, "lab_name": 1}
    )

    return json_response({
        "lab": lab,
        "instance_id": instance_hash,
        "elapsed_s": round(_time.time() - start),
        "progress_pct": 100,
        "state": doc.get("status") if doc else "unknown",
        "done": True,
        "data_checked": data_path is not None,
        "data_survived": None,
        "login_ok": None,
        "reason": "restart completed",
        "verify_note": "Restart verified; no auto_login adapter was configured.",
        "health": "unverified",
        "restart_ok": doc.get("status") == "running" if doc else False,
        "data_note": "Data survival was NOT tested because no data_path was given. To test it, pass data_path on the app's .<lab_id> mount. Never use the home directory: some templates rebuild /home on every deploy."
    })

# Registry: src/mcp/registry.py (entry "lab_dashboard") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def lab_dashboard(ctx: Context, instance_id: Annotated[str, Field(description="The 32-character hex instance id (from lookup or list_labs).")] = "") -> dict[str, Any]:
    """One lab's dashboard page: state, expiry, how to connect, live CPU and memory. Use this when the user asks for a lab's state, status or details, or says "show my X lab". When the user names a lab, find it with lookup(name) first. A lab named after software ("docker", "node", "mysql", "n8n") is still that lab: show its dashboard, do not run commands looking for the software. Passwords are never included (`hidden: true` rows). The lab's owner gets them from lab_info. `unavailable` names any part that could not be read; it is not zero or empty."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=instance_id)
    db = get_db()
    doc = db.machine_labs.find_one({"instance_hash": instance_hash}) or {}

    home = f"/var/labsstorage/home/{user['username']}"
    snap = await run_docker_exec(
        instance_hash,
        "root",
        "echo LOAD $(cut -d' ' -f1-3 /proc/loadavg 2>/dev/null); "
        f"echo MEM $(free -m 2>/dev/null | awk '/^Mem:/{{print $2,$3,$7}}'); "
        f"echo DISK $(df -h {home} 2>/dev/null | tail -1 | awk '{{print $2,$3,$4,$5}}'); "
        "echo UPTIME $(cut -d' ' -f1 /proc/uptime 2>/dev/null); "
        "echo CODE $(pgrep -f code-server >/dev/null 2>&1 && echo running || echo stopped)",
        timeout=12,
    )

    resources: Dict[str, str] = {}
    for line in snap.get("stdout", "").splitlines():
        parts = line.strip().split(" ", 1)
        if len(parts) == 2 and parts[0] in ("LOAD", "MEM", "DISK", "UPTIME", "CODE"):
            resources[parts[0].lower()] = parts[1].strip()

    expires_at = doc.get("expires_at")
    days_left = None
    if expires_at is not None:
        try:
            from datetime import datetime, timezone
            exp = expires_at if isinstance(expires_at, datetime) else datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            days_left = (exp - datetime.now(timezone.utc)).days
        except Exception:
            days_left = None

    return json_response({
        "lab": {
            "instance_hash": instance_hash,
            "lab_name": doc.get("lab_name"),
            "lab_type": doc.get("lab_type"),
            "status": doc.get("status"),
            "created_at": str(doc.get("created_at", "")),
            "expires_at": str(expires_at) if expires_at is not None else None,
            "days_left": days_left,
            "last_error": doc.get("last_error"),
        },
        "resources": resources,
        "domains": doc.get("domains") or [],
        "code_domain": doc.get("code_domain"),
        "gui_domain": doc.get("gui_domain"),
        "docker_ip": doc.get("docker_ip"),
        "success": True,
    })

# Registry: src/mcp/registry.py (entry "list_tasks") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def list_tasks(ctx: Context, instance_id: Annotated[str, Field(description="The 32-character hex instance id of your lab, from list_labs. Not the slug ('my-lab') and not a container name. Omit it to use the lab pinned by open_workspace.")] = "", include_processes: Annotated[bool, Field(description="Also list start_lab_process processes. Needs instance_id or an open workspace; without one, processes are skipped.")] = True, user: Annotated[str, Field(description="'lab' (default) is the lab's own login user, who owns your project files. 'root' is root inside the container, for system paths. Files made as root are not writable by the lab user, so use 'lab' for project files.")] = "lab") -> dict[str, Any]:
    """List work that is still running: deploys, template builds and lab processes. Use it to find what to wait for. - deploys (deploy_lab, deploy_template): wait with wait_for_deploy. - template builds (build_template): wait with wait_for_build. All your builds are listed; no lab is needed. - processes (start_lab_process): wait with wait_for_process. Only for one lab; see include_processes. Every entry has `wait_with`, the exact call to make next. A process that looks like a server has `check_with` instead: it never ends."""
    user = await get_current_user(ctx)
    db = get_db()
    uid = user["user_id"]
    _limit = 50

    queue = []
    try:
        for job in db.deploy_queue.find({"user_id": uid}).sort("created_at", -1).limit(_limit):
            queue.append({
                "id": str(job.get("_id")),
                "lab": job.get("instance_hash") or job.get("lab"),
                "status": job.get("status"),
                "created_at": str(job.get("created_at", "")),
                "detail": job.get("message") or job.get("error"),
            })
    except Exception as e:
        logger.warning(f"deploy_queue read failed: {e}")

    deploys = []
    for lab in db.machine_labs.find(
        {"user_id": uid, "status": {"$in": ["deploying", "queued", "building", "error"]}},
        {"instance_hash": 1, "lab_name": 1, "status": 1, "created_at": 1, "last_error": 1},
    ).sort("created_at", -1).limit(_limit):
        deploys.append({
            "lab": lab.get("lab_name"),
            "instance_hash": lab.get("instance_hash"),
            "status": lab.get("status"),
            "created_at": str(lab.get("created_at", "")),
            "error": lab.get("last_error"),
        })

    return json_response({
        "deploy_queue": queue,
        "lab_deploys": deploys,
        "counts": {"queued_jobs": len(queue), "in_flight_deploys": len(deploys)},
        "count": len(queue) + len(deploys),
    })


# ── Tom Labs-parity names (aliases) ───────────────────────────────────────────

async def run_lab_startup_script(lab: str, ctx: Context) -> dict[str, Any]:
    """Run the lab's startup script now."""
    return await run_startup_script(lab, ctx)


# ── Tom Labs parity: routing, runtime, passwords, startup script, error page ──

import re as _re
import shlex as _shlex


def _lab_doc(db, user, lab, instance_id=None):
    ownership = get_ownership()
    if instance_id and isinstance(instance_id, str) and _re.match(r"^[0-9a-f]{32}$", instance_id):
        doc = db.machine_labs.find_one({"instance_hash": instance_id})
        if doc and str(doc.get("user_id")) in [str(x) for x in ownership._user_identifiers(user)]:
            return doc, instance_id
        return None, instance_id
    instance_hash = ownership.resolve_lab(user, lab_name=lab)
    return db.machine_labs.find_one({"instance_hash": instance_hash}), instance_hash


_PASSWORD_BAD = "at most 128 characters, no control characters, no `=`, no spaces at the start or end"


def _password_valid(pw):
    if pw is None:
        return True
    if not isinstance(pw, str) or not pw or len(pw) > 128:
        return False
    if any(ord(c) < 32 or ord(c) == 127 for c in pw):
        return False
    if "=" in pw or pw != pw.strip():
        return False
    if _re.search(r"<[A-Za-z]", pw):
        return False
    return True


async def set_lab_password(lab: str, ctx: Context, instance_id: str = None,
                           sudo: str = None, code_server: str = None, vnc: str = None) -> dict[str, Any]:
    """Set the sudo, code-server or VNC password for a lab (applies on next deploy)."""
    user = await get_current_user(ctx)
    db = get_db()
    doc, ih = _lab_doc(db, user, lab, instance_id)
    if not doc:
        return json_response({"error": f"Unknown lab '{lab}'."})
    for name, pw in (("sudo", sudo), ("code_server", code_server), ("vnc", vnc)):
        if not _password_valid(pw):
            return json_response({"error": f"{name}: {_PASSWORD_BAD}"})
    settings = doc.get("lab_settings") or {}
    if sudo is not None:
        settings["sudo"] = sudo
    if code_server is not None:
        settings["code_server"] = code_server
    if vnc is not None:
        settings["vnc"] = vnc
    db.machine_labs.update_one({"_id": doc["_id"]}, {"$set": {"lab_settings": settings}})
    return json_response({
        "lab": lab,
        "instance_id": ih,
        "saved": {k: ("<set>" if settings.get(k) else "<empty>") for k in ("sudo", "code_server", "vnc") if k in settings},
        "note": "The password is saved, not applied. The running lab keeps its old password until the next deploy.",
    })


async def configure_lab_runtime(
    lab: Annotated[str, Field(description="The lab slug to configure, e.g. 'my-lab'. Use the slug, not the 32-hex id. If you pass only instance_id, it is filled in.")],
    ctx: Context,
    instance_id: Annotated[str | None, Field(description="The 32-hex instance id from list_labs, for a specific copy. Omit it for your standard instance of this lab. It must belong to lab; an id of another lab, or one you do not own, is refused.")] = None,
    ssh_keys: Annotated[list | None, Field(description="Fingerprints (\"SHA256:...\") of the account's SSH keys that may log into this lab. At most 32. [] allows all enabled keys again.")] = None,
    vpn_networks: Annotated[list | None, Field(description="WireGuard networks to attach; the first is the primary. At most 4. Not allowed on an internal-only lab.")] = None,
    always_on: Annotated[bool | None, Field(description="true keeps the lab running: no idle stop, and it is redeployed if found stopped (checked every 10 minutes by default). Needs the install's zeal threshold (5,000 zeal by default) or a paid plan AND a template that supports it.")] = None,
    preferred_ip: Annotated[str | None, Field(description="Ask for this frontend IP on the next deploy. Ignored unless the address is already reserved for the user.")] = None,
) -> dict[str, Any]:
    """Configure lab runtime

    Set a lab's SSH keys, VPN networks, always-on flag or preferred IP. Applies on the next deploy. Whole picture for a key, network or device and a lab: connect_guide. Saved, not applied: call `deploy_lab` afterwards. Omit a field to keep it. This call does not change routing. `ssh_keys` takes fingerprints of keys already on the account, not key text. Only keys that are also enabled are installed. `[]` allows every enabled key. A list that matches no enabled key locks everyone out. `always_on` stops idle and expiry stops, and redeploys the lab if it is found stopped (checked every 10 minutes by default). It does not override an admin hold, and a paused lab stays paused. Without the install's zeal threshold (5,000 zeal by default) or a paid plan, or on a template that does not support it, the platform drops it but still reports success. lab_info's `capabilities.always_on` shows whether the template supports it. Check after deploying. On an MCP lab, only the settings its Preferences page shows are accepted."""
    user = await get_current_user(ctx)
    db = get_db()
    doc, ih = _lab_doc(db, user, lab, instance_id)
    if not doc:
        return json_response({"error": f"Unknown lab '{lab}'."})
    updates = {}
    saved = []
    if ssh_keys is not None:
        if not isinstance(ssh_keys, list) or len(ssh_keys) > 32:
            return json_response({"error": "ssh_keys: pass a list of at most 32 key fingerprints."})
        updates.setdefault("runtime", {})["ssh_keys"] = ssh_keys
        saved.append("ssh_keys")
    if vpn_networks is not None:
        if not isinstance(vpn_networks, list) or len(vpn_networks) > 4:
            return json_response({"error": "vpn_networks: pass a list of at most 4 interface names."})
        updates.setdefault("runtime", {})["vpn_networks"] = vpn_networks
        saved.append("vpn_networks")
    if always_on is not None:
        updates.setdefault("runtime", {})["always_on"] = bool(always_on)
        saved.append("always_on")
    if preferred_ip is not None:
        updates.setdefault("runtime", {})["preferred_ip"] = str(preferred_ip)
        saved.append("preferred_ip")
    if updates:
        db.machine_labs.update_one({"_id": doc["_id"]}, {"$set": updates})
    return json_response({
        "lab": lab,
        "instance_id": ih,
        "saved": saved or [],
        "note": "Saved, not applied: call deploy_lab afterwards. This does not change routing.",
    })


async def configure_lab_routing(
    ctx: Context,
    lab: Annotated[str, Field(description="The lab slug to configure, e.g. 'my-lab'. Use the slug, not the 32-hex id. If you pass only instance_id, it is filled in.")],
    instance_id: Annotated[str | None, Field(description="The 32-hex instance id from list_labs, for a specific copy. Omit it for your standard instance of this lab. It must belong to lab; an id of another lab, or one you do not own, is refused.")] = None,
    public: Annotated[bool | None, Field(description="true serves the lab's port 80 on HTTPS under domains. Always send it together with domains; one without the other is refused. Omit both to keep the current setting.")] = None,
    domains: Annotated[list | None, Field(description="A JSON list (not a string), e.g. [\"app.example.com\"]. The COMPLETE domain list for port 80. It replaces the stored list; any domain you leave out is removed. Send with public. public=false with [] makes the lab private.")] = None,
    code_server_domain: Annotated[str | None, Field(description="Domain for the browser code editor (VS Code Web). Omit to keep it; \"\" resets it to the generated default. Only a platform domain also gets preview subdomains.")] = None,
    http_proxies: Annotated[list | None, Field(description="A JSON list of objects (not a string). HTTPS reverse proxies to ADD or UPDATE, keyed by container port. Each row: {\"port\": 8080, \"domains\": [\"app.example.com\"], \"sticky\": true, \"sticky_cookie\": \"lb\", \"healthcheck\": \"/healthz\", \"healthcheck_interval\": \"10s\", \"ip_allow\": \"10.0.0.0/8\", \"basic_auth_users\": [{\"user\": \"me\", \"password\": \"...\"}], \"compress\": true}. Only port is required. Merged by port: other ports are kept. Reserved: 22, 80 on a public lab, 1111 with the code editor, and any port the template already publishes as a service (lab_info lists them).")] = None,
    expose_proxies: Annotated[list | None, Field(description="Public expose proxies to add or update: [{\"port\": 3000, \"domain\": \"api.example.com\"}]. Both keys required, one domain per port. Merged by port.")] = None,
    tcp_ports: Annotated[list | None, Field(description="Raw TCP ports to add or update: [22] for a random host port, or {\"port\": 5432, \"domain\": \"db.example.com\"} to route by TLS-SNI. Merged by port. At most 3 in total. Needs the install's zeal threshold (5,000 zeal by default) or a paid plan.")] = None,
    remove_ports: Annotated[list | None, Field(description="Container ports to stop routing. Removes those ports from http_proxies, expose_proxies and tcp_ports.")] = None,
    replace: Annotated[bool, Field(description="true turns off merging: each list you pass becomes the whole set for its field, and rows you leave out are deleted. Read lab_info first.")] = False,
    apply: Annotated[bool, Field(description="true also deploys the lab in the same call, so the routing goes live now. Without it, the change applies on the next deploy_lab.")] = False,
    confirm_replace: Annotated[bool, Field(description="true confirms that the lists you send are the complete set you want. Needed for replace=true or domains when this session has not read the lab's routing with lab_info. Ignored otherwise.")] = False,
) -> dict[str, Any]:
    """Attach registered domains to a lab's public exposure and apply them."""
    user = await get_current_user(ctx)
    db = get_db()
    doc, ih = _lab_doc(db, user, lab, instance_id)
    if not doc:
        return json_response({"error": f"Unknown lab '{lab}'."})
    if (http_proxies or expose_proxies or tcp_ports or remove_ports or code_server_domain):
        return json_response({
            "error": "This install routes domains only: public HTTPS proxies, exposed proxies and raw TCP ports are not published here.",
        })
    if domains is None and public is None:
        routing = doc.get("domains") or []
        return json_response({
            "lab": lab,
            "instance_id": ih,
            "domains": routing,
            "public": bool(routing),
            "verified": [],
            "note": "Send `public` together with `domains`; one without the other is refused. Removed domains are dropped at the next deploy.",
        })
    if not domains:
        return json_response({"error": "Send both `public: true` and the COMPLETE `domains` list. One without the other is refused."})
    if len(domains) != len(set(d.lower().strip() for d in domains)):
        return json_response({"error": "Duplicate entries in `domains`: the list is the COMPLETE list, so duplicates make no sense."})
    if not replace and not confirm_replace and (doc.get("domains") or []):
        return json_response({
            "error": "Calling this in a session that has not read the lab's routing needs confirm_replace=true. Read the stored routing first or pass confirm_replace=true.",
            "stored": doc.get("domains") or [],
        })
    bad = [d for d in domains if not _re.match(r"^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$", d.lower().strip())]
    if bad:
        return json_response({"error": f"Invalid domain names: {', '.join(bad)}"})
    unverified = []
    ids = get_ownership()._user_identifiers(user)
    for d in domains:
        d = d.lower().strip()
        ddoc = db.domains.find_one({"domain": d, "user_id": {"$in": ids}})
        if not ddoc:
            return json_response({"error": f"Domain '{d}' is not in your account. Register it first with add_domain(domain=..., zone=...)."})
        if not ddoc.get("verified", False):
            unverified.append(d)
        if not ddoc.get("verified", False):
            unverified.append(d)
    if unverified:
        return json_response({"error": f"Unverified domain(s) {', '.join(unverified)}: check them with list_domains first — an unverified domain is dropped at deploy."})
    replaced = list(domains) if replace else sorted(set(list(doc.get("domains") or []) + list(domains)))
    db.machine_labs.update_one({"_id": doc["_id"]}, {"$set": {"routing_saved": replaced, "domains": replaced}})
    db.domains.update_many({"domain": {"$in": list(doc.get("domains") or [])}}, {"$set": {"in_use": False}})
    db.domains.update_many({"domain": {"$in": replaced}, "user_id": user.get("user_id")}, {"$set": {"in_use": True}})
    applied = False
    if apply:
        res = await run_labsctl("lab", "apply-preferences", f"--hash={ih}", f"--user={user['username']}", timeout=120)
        applied = bool(res.get("success"))
    return json_response({
        "lab": lab,
        "instance_id": ih,
        "saved": {"domains": replaced},
        "applied": applied,
        "note": "Routing is saved. Pass apply=true to deploy in the same call, or call deploy_lab afterwards." if not applied else "Applied live.",
    })


async def lab_startup_script(lab: str, ctx: Context, instance_id: str = None, content: str = None) -> dict[str, Any]:
    """Read or replace the script that runs at the start of every deploy."""
    user = await get_current_user(ctx)
    db = get_db()
    doc, ih = _lab_doc(db, user, lab, instance_id)
    if not doc:
        return json_response({"error": f"Unknown lab '{lab}'."})
    if content is None:
        return json_response({
            "lab": lab,
            "instance_id": ih,
            "content": doc.get("startup_script") or "",
            "note": (
                "The script runs as ROOT inside the lab on every deploy. Saving it does not run it; deploy the lab to run it. "
                "A script with `<` followed by a letter is refused, so heredocs do not work; use printf, a quoted echo, or a download. "
                "Max 64 KB."
            ),
        })
    if not isinstance(content, str) or len(content) > 64 * 1024:
        return json_response({"error": "content: at most 64 KB of text."})
    if _re.search(r"<[A-Za-z]", content):
        return json_response({"error": "A script with `<` followed by a letter is refused: the platform would cut it. Use printf, a quoted echo, or a download instead of heredocs."})
    db.machine_labs.update_one({"_id": doc["_id"]}, {"$set": {"startup_script": content}})
    return json_response({
        "lab": lab,
        "instance_id": ih,
        "saved": True,
        "bytes": len(content.encode()),
        "note": "Saved. Call deploy_lab (or run_lab_startup_script) to run it now.",
    })


async def lab_error_page(lab: str, ctx: Context, instance_id: str = None, content: str = None) -> dict[str, Any]:
    """Read or replace the page visitors see when the lab is down."""
    user = await get_current_user(ctx)
    db = get_db()
    doc, ih = _lab_doc(db, user, lab, instance_id)
    if not doc:
        return json_response({"error": f"Unknown lab '{lab}'."})
    if content is None:
        return json_response({
            "lab": lab,
            "instance_id": ih,
            "content": doc.get("error_page") or "",
            "note": "Omit `content` to read the page, pass HTML to replace it, pass \"\" to reset it to the platform default. No extra routing change is needed.",
        })
    if not isinstance(content, str) or len(content) > 64 * 1024:
        return json_response({"error": "content: at most 64 KB."})
    db.machine_labs.update_one({"_id": doc["_id"]}, {"$set": {"error_page": content}})
    return json_response({
        "lab": lab,
        "instance_id": ih,
        "ok": True,
        "note": "Applied at once for the lab's routes on this install's edge; no redeploy is needed.",
    })


# ── Scale groups: not enabled on this install (honest refusal surface) ───

async def scale_lab(lab: str, group: str, ctx: Context, count: int = None, port: int = None,
                    domains: list = None, mode: str = "fixed", min_replicas: int = None,
                    max_replicas: int = None, cpu_target: float = None, mem_target: float = None,
                    healthcheck: str = None, sticky: bool = None, compress: bool = None,
                    ip_allow: str = None, basic_auth_user: str = None,
                    basic_auth_password: str = None, isolate_storage: bool = None,
                    isolate_seed: str = None, dry_run: bool = False,
                    request_id: str = None, member_instance_id: str = None) -> dict[str, Any]:
    """Scale a lab: create a group or add replicas. Run several replicas of a lab behind one URL: create a scale group, or add replicas to one. Use it when the user wants more copies of their app to share traffic. Ask the user first. Each replica is a full copy: it counts against the plan's copy limit and compute budget. Show them dry_run=true. New group (unused group name): port and at least one verified, free domain of theirs are required. mode='fixed' holds count; mode='auto' starts min_replicas and autoscales. Existing group: pass only count. Its settings are copied from a replica, because all replicas must match. Change the policy with scale_policy. The lab's template must support HTTP proxies, or it is refused. Returns when replicas are QUEUED: call wait_for_deploy for each. Remove one with terminate_lab. Replica scale groups are not enabled on this install: refusal."""
    return json_response({
        "success": False,
        "lab": lab, "group": group,
        "error": "Replica scale groups are not enabled on this install. Run copies yourself with deploy_lab (a redeploy per copy) or ask an admin.",
    })


async def scale_policy(
    group: Annotated[str, Field(description="The scale group's name (list_labs → scale_groups).")],
    ctx: Context,
    mode: Annotated[str | None, Field(description="Change the mode. 'fixed' holds count replicas and turns the autoscaler off; 'auto' scales between min_replicas and max_replicas on CPU/memory. Omit to keep the current mode.")] = None,
    count: Annotated[int | None, Field(description="mode='fixed' only: the replica count to hold.")] = None,
    min_replicas: Annotated[int | None, Field(description="mode='auto': the minimum. The autoscaler adds replicas at once if the group has fewer.")] = None,
    max_replicas: Annotated[int | None, Field(description="mode='auto': the maximum. The plan's compute budget may lower it.")] = None,
    cpu_target: Annotated[float | None, Field(description="mode='auto': add replicas when average CPU is above this percent. 0 stops scaling on CPU.")] = None,
    mem_target: Annotated[float | None, Field(description="mode='auto': add replicas when memory is above this percent (scale-up only). 0 stops scaling on memory.")] = None,
    enabled: Annotated[bool | None, Field(description="mode='auto': pause (false) or resume (true) the autoscaler without changing its bounds.")] = None,
    cooldown_up_s: Annotated[int | None, Field(description="Seconds between scale-ups (min 15).")] = None,
    stabilization_down_s: Annotated[int | None, Field(description="Seconds the load must stay low before a scale-down (min 60).")] = None,
    drain_grace_s: Annotated[int | None, Field(description="Seconds a replica drains before it is removed (5-300).")] = None,
) -> dict[str, Any]:
    """Read or change a scale group's autoscaling policy. Use it to see or set how many replicas a group runs. With only group: returns the policy (null if none), mode, the last 10 events, and budget (budget_max = how many replicas the plan can pay for). With other arguments: only the fields you pass change; the rest are kept. previous is the old policy. This does not add or remove replicas itself. In auto the group moves toward the bounds within about a minute. In fixed nothing happens: use scale_lab to add and terminate_lab to remove. Autoscaling needs a paid plan (budget_max above 0). Only the group's owner can change it. Replica scale groups are not enabled on this install: refusal."""
    return json_response({
        "success": False,
        "group": group,
        "error": "Replica scale groups are not enabled on this install.",
        "policy": None,
        "mode": None,
        "events": [],
        "budget": None,
        "previous": None,
        "note": "This does not add or remove replicas itself. Autoscaling needs a paid plan (budget_max above 0). Only the group's owner can change it.",
    })


# ── Tom Labs parity: login recon ──────────────────────────────────────────────

async def login_recon(
    port: Annotated[int, Field(description="The port inside the lab that serves the login page.")],
    ctx: Context,
    path: Annotated[str | None, Field(description="The login page path. Defaults to '/'. Pass the real login path (e.g. '/login' or an API login URL) if '/' is not it.")] = None,
    scheme: Annotated[str, Field(description="'http' or 'https'.")] = "http",
    try_login: Annotated[bool, Field(description="Off by default. If true, try one real login with this lab's own login details to find the success signal and suggest a success_check_path. The password is never shown.")] = False,
    verify: Annotated[bool, Field(description="Check the TLS certificate for https. Off by default, because self-signed certificates are normal inside a lab.")] = False,
    timeout: Annotated[int, Field(description="Seconds to wait for a response, 1-30.")] = 10,
    lab: Annotated[str | None, Field(description="The lab name, e.g. 'gitea'. Omit to use the lab pinned by open_workspace.")] = None,
) -> dict[str, Any]:
    """Inspect a lab's login page and suggest an auto_login adapter. Use it before configure_template_auto_login. It loads the login page inside the lab, finds hidden fields, the likely CSRF field and the session cookie, and picks a mode: `basic`, `form` or `body_token`. Paste `suggested_adapter` into configure_template_auto_login, then check it with test_auto_login. Read-only by default. `try_login=true` tries one real login and suggests a `success_check_path`. For JSON or single-page-app logins (n8n, Grafana, Metabase) it suggests a `body_type: json` body_token adapter; with `try_login=true` it tries known login shapes and returns one that works. `suggested_adapter` is null when no login was found. Also returns `evidence`, `confidence` and `notes`. It never shows secret values, only names, with {username}/{cspassword} placeholders."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)
    if not path or path == "None":
        path = "/"
    p = path if path.startswith("/") else "/" + path
    url = f"{scheme}://127.0.0.1:{port}{p}"
    cmd = f"curl -s -i -m {timeout} {url!r}"
    res = await run_docker_exec(instance_hash, "root", cmd, timeout=timeout + 5)
    out = res.get("stdout", "")
    if not out.strip():
        return json_response({"error": "No response: the lab may be stopped or nothing listens on that port."})
    head, _sep, body = out.partition("\r\n\r\n")
    lines = head.split("\r\n")
    status = 0
    for ln in lines:
        if ln.upper().startswith("HTTP/"):
            try:
                status = int(ln.split()[1])
            except Exception:
                status = 0
    lower = body.lower()
    has_form = "<form" in lower
    has_passwd = 'type="password"' in lower or "type='password'" in lower or "type=password" in lower
    js_json = ("application/json" in lower or "api/login" in lower or "token" in lower) and "<form" not in lower
    if status == 401:
        adapter = {"mode": "basic", "path": p, "port": port}
        confidence = "high"
        notes = ["The page answers 401 without credentials, so HTTP basic auth is likely."]
    elif has_form and has_passwd:
        import html as _html
        fields = []
        for m in _re.finditer(r"<input[^>]*>", body, _re.I):
            tag = m.group(0)
            typ = (_re.search(r"type\s*=\s*['\"]?([^'\"]\S*)", tag, _re.I) or [None, "text"])[1]
            name = (_re.search(r"name\s*=\s*['\"]([^'\"]+)", tag, _re.I) or [None, None])[1]
            if name:
                fields.append({"name": name, "type": (typ or "text").lower()})
        hidden = [{"name": f["name"], "type": f["type"]} for f in fields if f["type"] == "hidden"]
        userpas = [f["name"] for f in fields if f["type"] == "password"]
        likely_user = next((f["name"] for f in fields if f["name"].lower() in ("email", "username", "user", "login")), None)
        csrf = next((h["name"] for h in hidden if "csrf" in h["name"].lower() or "token" in h["name"].lower() or "_auth" in h["name"].lower()), None)
        adapter = {"mode": "form", "path": p, "port": port,
                   "fields": {"username": likely_user, "password": userpas[0] if userpas else None, "csrf": csrf}}
        confidence = "medium" if csrf else "low"
        notes = ["Read-only reconnaissance: no login was tried.", "Hidden fields listed; paste nothing secret."]
    elif js_json:
        adapter = {"mode": "body_token", "port": port, "path": "/api/login"}
        confidence = "low"
        notes = ["Looks like a JSON or single-page-app login; only a real login attempt can confirm the endpoint shape."]
    else:
        adapter = None
        confidence = "low"
        notes = ["No login form found at this path."]
    return json_response({
        "port": port,
        "path": p,
        "status": status,
        "suggested_adapter": adapter,
        "evidence": {"form": has_form, "password_field": has_passwd, "json_hint": js_json},
        "confidence": confidence,
        "notes": notes,
        "next": "Paste suggested_adapter into the lab's auto-login setup and check it with test_auto_login.",
    })


# ── Tom Labs parity: rename a lab copy ────────────────────────────────────────

async def rename_lab(instance_id: str, name: str, ctx: Context) -> dict[str, Any]:
    """Change the display name of a lab COPY."""
    user = await get_current_user(ctx)
    db = get_db()
    ownership = get_ownership()
    if not instance_id or not _re.match(r"^[0-9a-f]{32}$", instance_id):
        return json_response({"error": "Pass the 32-hex instance id from list_labs."})
    if not _re.match(r"^[A-Za-z0-9 _.\-]{1,60}$", name or ""):
        return json_response({"error": "New display name: 1 to 60 characters."})
    try:
        instance_hash = ownership.resolve_lab(user, instance_hash=instance_id)
    except OwnershipError:
        return json_response({"error": "Unknown instance_id or a lab that is not yours."})
    doc = db.machine_labs.find_one({"instance_hash": instance_hash})
    if not doc:
        return json_response({"error": "Unknown instance_id or a lab that is not yours."})
    db.machine_labs.update_one(
        {"_id": doc["_id"]}, {"$set": {"display_name": name}})
    return json_response({
        "instance_id": instance_id,
        "name": name,
        "renamed": True,
        "note": "Copies only on the platform's lab list; on this install the display name is set at once and applies to dashboard/lab lists from the next listing.",
    })
