"""
MCP SSH Key Tools
SSH keys add/list/delete/enable.
"""
from mcp.server.fastmcp import Context
from mcp.types import Tool, TextContent

from datetime import datetime
from typing import Any, Annotated, Dict
from pydantic import Field
import subprocess
import tempfile
import os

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


# Registry: src/mcp/registry.py (entry "ssh_keys") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def ssh_keys(ctx: Context) -> dict[str, Any]:
    """List SSH keys for the current user."""
    user = await get_current_user(ctx)
    from src.mcp.db import get_db
    db = get_db()

    keys = list(db.ssh_keys.find(
        {"username": user["username"]},
        {"public_key": 1, "title": 1, "enabled": 1, "created_at": 1, "expiration_date": 1}
    ))

    return json_response({
        "username": user["username"],
        "keys": [
            {
                "title": k.get("title"),
                "fingerprint": k.get("fingerprint", "unknown"),
                "enabled": k.get("enabled", True),
                "created_at": str(k.get("created_at", "")),
                "expiration_date": str(k.get("expiration_date", "")),
                "preview": k.get("public_key", "")[:50] + "..."
            }
            for k in keys
        ],
        "count": len(keys)
    })

# Registry: src/mcp/registry.py (entry "add_ssh_key") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def add_ssh_key(
    public_key: Annotated[str, Field(description="The PUBLIC key text: the one line from a .pub file, e.g. 'ssh-ed25519 AAAA... you@host'. Not a file path: read the file yourself and pass its contents.")],
    ctx: Context,
    title: Annotated[str | None, Field(description="A label, e.g. 'work laptop'. Defaults to 'Untitled key'.")] = None,
    request_id: Annotated[str | None, Field(description="Optional. Reuse the same value when retrying after a timeout: if the first call worked in the last hour you get its result (idempotent_replay: true), not a second run. Failed calls are not saved. Reused with different arguments, the call is refused.")] = None,
) -> dict[str, Any]:
    """Add an SSH public key to your account so you can SSH into your labs. How a key reaches a lab, with live status: connect_guide(from_=<key>, to=<lab>). Running labs do not get the key. Keys are installed only when a lab is deployed. Afterwards, offer to run deploy_lab for each lab the user wants to reach; it is free and resets the expiry clock. If the user gives a file path like ~/.ssh/id_ed25519.pub, read the file yourself and pass its contents. This server cannot see the user's machine. Never send a private key. If the user pastes a block starting -----BEGIN ... PRIVATE KEY-----, stop and tell them. If you are unsure whether a call worked (timeout), retry with the same request_id."""
    user = await get_current_user(ctx)
    from src.mcp.db import get_db
    db = get_db()

    # Validate public key format
    if not public_key.strip().startswith(('ssh-rsa ', 'ssh-ed25519 ', 'ecdsa-sha2-', 'sk-ssh-ed25519@', 'sk-ecdsa-sha2-')):
        return json_response({"error": "Invalid public key format"})

    # Generate fingerprint
    with tempfile.NamedTemporaryFile(mode='w', suffix='.pub', delete=False) as f:
        f.write(public_key.strip())
        tmp_path = f.name

    try:
        result = subprocess.run(['ssh-keygen', '-lf', tmp_path], capture_output=True, text=True)
        fingerprint = result.stdout.split()[1] if result.stdout else "unknown"
    finally:
        os.unlink(tmp_path)

    doc = {
        "username": user["username"],
        "user_id": user["user_id"],
        "title": title or "Untitled key",
        "public_key": public_key.strip(),
        "fingerprint": fingerprint,
        "enabled": True,
        "created_at": datetime.utcnow(),
    }

    result = db.ssh_keys.insert_one(doc)

    # Sync to running labs
    await run_labsctl("lab", "sync-user", f"--user={user['username']}", timeout=60)

    return json_response({
        "key_id": str(result.inserted_id),
        "title": doc["title"],
        "fingerprint": fingerprint,
        "added": True,
        "request_id": request_id,
    })

# Registry: src/mcp/registry.py (entry "delete_ssh_key") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def delete_ssh_key(
    fingerprint: Annotated[str, Field(description="The key's fingerprint, e.g. 'SHA256:...', from list_ssh_keys.")],
    ctx: Context,
) -> dict[str, Any]:
    """Delete an SSH key. Deletes one of your platform SSH keys. GitLab keys cannot be deleted here ("not found"); delete them in GitLab, or disable them with set_ssh_key_enabled. Running labs keep the key until they are redeployed. For a lost or leaked key, redeploy every lab. A lab that pinned this key can lose SSH access. If it was the only key chosen with configure_lab_runtime(ssh_keys=[...]), the next deploy installs no keys and nobody can SSH in. Reset such a lab with configure_lab_runtime(ssh_keys=[]) before redeploying it."""
    user = await get_current_user(ctx)
    from src.mcp.db import get_db
    db = get_db()

    result = db.ssh_keys.delete_one({
        "username": user["username"],
        "fingerprint": fingerprint
    })

    if result.deleted_count > 0:
        # Sync to running labs
        await run_labsctl("lab", "sync-user", f"--user={user['username']}", timeout=60)

    return json_response({
        "fingerprint": fingerprint,
        "deleted": result.deleted_count > 0
    })

# Registry: src/mcp/registry.py (entry "enable_ssh_key") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def enable_ssh_key(
    fingerprint: Annotated[str, Field(description="The key's fingerprint, from list_ssh_keys.")],
    enabled: Annotated[bool, Field(description="True to install it on future deploys, false to skip it.")],
    ctx: Context,
) -> dict[str, Any]:
    """Enable/disable an SSH key."""
    user = await get_current_user(ctx)
    from src.mcp.db import get_db
    db = get_db()

    result = db.ssh_keys.update_one(
        {"username": user["username"], "fingerprint": fingerprint},
        {"$set": {"enabled": enabled}}
    )

    if result.matched_count == 0:
        return json_response({"error": f"SSH key not found: fingerprint '{fingerprint}' does not match any of your keys."})

    if result.modified_count > 0:
        # Sync to running labs (takes effect at next deploy, not on running labs)
        await run_labsctl("lab", "sync-user", f"--user={user['username']}", timeout=60)

    return json_response({
        "fingerprint": fingerprint,
        "enabled": enabled,
        "updated": result.modified_count > 0,
        "next": "Applies at the next deploy of each lab, not to labs that are already running."
    })


# ── Tom Labs-parity names (aliases of the implementations above) ──────────────

async def list_ssh_keys(ctx: Context) -> dict[str, Any]:
    """List your SSH public keys, from the platform and from GitLab."""
    return await ssh_keys(ctx)


async def set_ssh_key_enabled(
    fingerprint: Annotated[str, Field(description="The key's fingerprint, from list_ssh_keys.")],
    enabled: Annotated[bool, Field(description="True to install it on future deploys, false to skip it.")],
    ctx: Context,
) -> dict[str, Any]:
    """Turn an SSH key on or off without deleting it. Works on platform and GitLab keys. It is the only way to stop a GitLab key being installed without removing it from GitLab. Takes effect at each lab's next deploy, not on running labs."""
    return await enable_ssh_key(fingerprint, enabled, ctx)
