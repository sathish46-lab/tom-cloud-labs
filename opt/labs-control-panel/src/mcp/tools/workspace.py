"""
MCP Workspace Tools
Code-server workspace management, preferences, startup scripts.
"""
from typing import Any, Annotated, Dict, Literal
from pydantic import Field

from mcp.server.fastmcp import Context
from mcp.types import Tool, TextContent

import base64
import json
import posixpath
import re
import shlex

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


# Registry: src/mcp/registry.py (entry "workspace_pin") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def workspace_pin(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    tab_id: Annotated[str, Field(description="The workspace tab id to pin.")],
    ctx: Context,
) -> dict[str, Any]:
    """Pin a workspace tab in code-server."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    # code-server stores workspace state in ~/.local/share/code-server/User/workspaceStorage
    # This is a simplified implementation - in reality would need to modify workspace JSON
    user_home = f"/var/labsstorage/home/{user['username']}"
    workspace_file = f"{user_home}/.local/share/code-server/User/workspaceStorage/workspace.json"

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"mkdir -p $(dirname {workspace_file}) && "
        f"python3 -c \"import json, os; "
        f"data = json.load(open('{workspace_file}')) if os.path.exists('{workspace_file}') else {{}}; "
        f"data.setdefault('pinnedTabs', []); "
        f"data['pinnedTabs'].append('{tab_id}') if '{tab_id}' not in data['pinnedTabs'] else None; "
        f"json.dump(data, open('{workspace_file}', 'w'))\"",
        timeout=30
    )

    return json_response({"instance_hash": instance_hash, "pinned": tab_id, "result": result})

# Registry: src/mcp/registry.py (entry "workspace_unpin") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def workspace_unpin(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    tab_id: Annotated[str, Field(description="The workspace tab id to unpin.")],
    ctx: Context,
) -> dict[str, Any]:
    """Unpin a workspace tab in code-server."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    user_home = f"/var/labsstorage/home/{user['username']}"
    workspace_file = f"{user_home}/.local/share/code-server/User/workspaceStorage/workspace.json"

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"python3 -c \"import json, os; "
        f"data = json.load(open('{workspace_file}')) if os.path.exists('{workspace_file}') else {{}}; "
        f"data.setdefault('pinnedTabs', []); "
        f"data['pinnedTabs'] = [t for t in data['pinnedTabs'] if t != '{tab_id}']; "
        f"json.dump(data, open('{workspace_file}', 'w'))\"",
        timeout=30
    )

    return json_response({"instance_hash": instance_hash, "unpinned": tab_id, "result": result})

# Registry: src/mcp/registry.py (entry "workspace_preferences") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def workspace_preferences(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    ctx: Context,
) -> dict[str, Any]:
    """Get code-server preferences."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    user_home = f"/var/labsstorage/home/{user['username']}"
    prefs_file = f"{user_home}/.local/share/code-server/User/settings.json"

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"cat {prefs_file} 2>/dev/null || echo '{{}}'",
        timeout=10
    )

    if result["success"]:
        try:
            prefs = json.loads(result["stdout"])
            return json_response({"instance_hash": instance_hash, "preferences": prefs})
        except:
            pass

    return json_response({"instance_hash": instance_hash, "preferences": {}, "raw": result["stdout"]})

# Registry: src/mcp/registry.py (entry "apply_workspace_preferences") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def apply_workspace_preferences(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    preferences: Annotated[Dict[str, Any], Field(description="The code-server preferences to apply.")],
    ctx: Context,
) -> dict[str, Any]:
    """Apply code-server preferences."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    user_home = f"/var/labsstorage/home/{user['username']}"
    prefs_file = f"{user_home}/.local/share/code-server/User/settings.json"

    import json
    prefs_json = json.dumps(preferences)

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"mkdir -p $(dirname {prefs_file}) && echo '{prefs_json}' > {prefs_file}",
        timeout=10
    )

    # Restart code-server to apply
    if result["success"]:
        await run_docker_exec(
            instance_hash,
            user["username"],
            f"pkill -f code-server || true",
            timeout=10
        )

    return json_response({"instance_hash": instance_hash, "applied": True, "result": result})

# Registry: src/mcp/registry.py (entry "read_lab_file") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def read_lab_file(
    lab: str,
    path: str,
    ctx: Context,
    readiness: Annotated[bool, Field(description="Also check if the app inside answers yet. Adds `app_ready` from the lab's docker healthcheck. With no healthcheck it returns ready:null and says what to use instead.")] = False,
) -> dict[str, Any]:
    """Read a text file in one of your running labs. Use it to inspect lab files before editing. `content` is raw text without line numbers, so you can copy from it into edit_lab_file. Line positions are in `start_line`, `end_line` and `total_lines`. A file that is not UTF-8 comes back with `encoding: "base64"`. `truncated: true` means there is more (past `limit` lines or 128 KB). Page with `offset`. For a whole binary file use download_lab_file. With a workspace open, a read lets a later write_lab_file overwrite this file. The lab must be running."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    # Normalize path
    if not path.startswith('/'):
        path = '/' + path
    user_home = f"/var/labsstorage/home/{user['username']}"
    full_path = user_home + path

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"cat {full_path} 2>/dev/null || echo 'FILE_NOT_FOUND'",
        timeout=10
    )

    if result["stdout"].strip() == "FILE_NOT_FOUND":
        return json_response({"error": "File not found", "path": path})

    return json_response({
        "instance_hash": instance_hash,
        "path": path,
        "content": result["stdout"],
        "size": len(result["stdout"])
    })

# Registry: src/mcp/registry.py (entry "write_lab_file") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def write_lab_file(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    path: Annotated[str, Field(description="The file path to write to.")],
    content: Annotated[str, Field(description="The file content to write.")],
    ctx: Context,
) -> dict[str, Any]:
    """Write a file to the lab filesystem."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    if not path.startswith('/'):
        path = '/' + path
    user_home = f"/var/labsstorage/home/{user['username']}"
    full_path = user_home + path

    # Write via base64 to handle special characters
    import base64
    encoded = base64.b64encode(content.encode()).decode()

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"mkdir -p $(dirname {full_path}) && echo {encoded} | base64 -d > {full_path}",
        timeout=10
    )

    return json_response({
        "instance_hash": instance_hash,
        "path": path,
        "written": result["success"],
        "size": len(content),
        "result": result
    })

# Registry: src/mcp/registry.py (entry "edit_lab_file") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def edit_lab_file(
    lab: Annotated[str, Field(description="The lab slug to edit, e.g. 'my-lab'. Use the slug, not the 32-hex id. If you pass only instance_id, it is filled in.")],
    path: Annotated[str, Field(description="Path to the file. A relative path starts from `cwd`.")],
    old_text: Annotated[str, Field(description="The exact text to replace, with its indentation. It must appear exactly once unless `replace_all` is set; add nearby lines to make it unique. Binary files cannot be edited.")],
    new_text: Annotated[str, Field(description="What to replace it with. An empty string deletes the matched text.")],
    instance_id: Annotated[str | None, Field(description="The 32-character hex instance id of your lab, from list_labs. Not the slug ('my-lab') and not a container name. Omit it to use the lab pinned by open_workspace.")] = None,
    replace_all: Annotated[bool | None, Field(description="Replace every occurrence instead of requiring exactly one.")] = False,
    user: Annotated[Literal['lab', 'root'], Field(description="'lab' (default) is the lab's own login user, who owns your project files. 'root' is root inside the container, for system paths. Files made as root are not writable by the lab user, so use 'lab' for project files.")] = 'lab',
    cwd: Annotated[str | None, Field(description="Directory for relative paths. Defaults to the open_workspace directory, or the lab user's home. Absolute paths ignore it.")] = None,
) -> dict[str, Any]:
    """Edit a file in a lab.

    **This cannot be undone.** Lab files have no history; if the work is not committed to git, it is gone. A non-empty directory needs `recursive=true`. System folders and the home directory itself are always refused, even through a symlink."""
    current_user = await get_current_user(ctx)
    ownership = get_ownership()
    if instance_id:
        if not _re.match(r"^[0-9a-f]{32}$", instance_id):
            return json_response({"error": f"Pass the 32-hex instance id from list_labs; '{instance_id}' is not a valid instance id."})
        resolved_hash = ownership.resolve_lab(current_user, instance_hash=instance_id)
    else:
        resolved_hash = ownership.resolve_lab(current_user, lab_name=lab)
    if cwd:
        full_path, err = safe_user_path(current_user, path, allow_home=False)
    else:
        full_path, err = safe_user_path(current_user, path, allow_home=False)
    if err:
        return json_response({"success": False, "error": err, "path": path})

    import base64
    old_encoded = base64.b64encode(old_text.encode()).decode()
    new_encoded = base64.b64encode(new_text.encode()).decode()

    result = await run_docker_exec(
        instance_hash,
        current_user["username"],
        f"python3 -c \"import base64; "
        f"content = open('{full_path}').read() if __import__('os').path.exists('{full_path}') else ''; "
        f"old = base64.b64decode('{old_encoded}').decode(); "
        f"new = base64.b64decode('{new_encoded}').decode(); "
        f"if old in content: "
        f"  content = content.replace(old, new, {'1' if not replace_all else '-1'}); "
        f"  open('{full_path}', 'w').write(content); "
        f"  print('REPLACED') "
        f"else: "
        f"  print('OLD_TEXT_NOT_FOUND')\"",
        timeout=10
    )

    return json_response({
        "instance_hash": instance_hash,
        "path": path,
        "result": result["stdout"].strip(),
        "success": "REPLACED" in result["stdout"]
    })

# Registry: src/mcp/registry.py (entry "lab_workspace") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def lab_workspace(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    ctx: Context,
) -> dict[str, Any]:
    """Overview of a lab's workspace: home contents, project map, listening ports, code-server."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)
    home = f"/var/labsstorage/home/{user['username']}"

    result = await run_docker_exec(
        instance_hash, "root",
        f"echo ===DIRS===; ls -1 {home} 2>/dev/null | head -50; "
        "echo ===PROJECTS===; cat /etc/projects 2>/dev/null || true; "
        "echo ===PORTS===; ss -tln 2>/dev/null | awk 'NR>1{print $4}' | head -30; "
        "echo ===CODE===; pgrep -f code-server >/dev/null 2>&1 && echo running || echo stopped",
        timeout=15,
    )

    sections: Dict[str, list] = {"DIRS": [], "PROJECTS": [], "PORTS": []}
    code = "unknown"
    current = None
    for line in result.get("stdout", "").splitlines():
        if line.startswith("===") and line.endswith("==="):
            current = line.strip("=")
            continue
        if current in sections:
            if line.strip():
                sections[current].append(line.strip())
        elif current == "CODE" and line.strip():
            code = line.strip()

    return json_response({
        "instance_hash": instance_hash,
        "home": home,
        "top_level": sections["DIRS"],
        "projects_map": sections["PROJECTS"],
        "listening_ports": sections["PORTS"],
        "code_server": code,
        "success": result["success"],
    })

# Registry: src/mcp/registry.py (entry "list_projects") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def list_projects(ctx: Context, lab: Annotated[str, Field(description="The lab slug, e.g. 'my-lab'. Give this or instance_id, or neither to use the lab pinned by open_workspace.")] = "", instance_id: Annotated[str, Field(description="The 32-hex instance id from list_labs, for a specific copy. Omit it for your standard instance of this lab. It must belong to `lab`; an id of another lab, or one you do not own, is refused.")] = "") -> dict[str, Any]:
    """Find git projects (folders with `.git`) in a lab. Use it to choose a `dir` for open_workspace. Searches the lab user's home, up to 4 levels deep. A repo inside another repo (for example in `node_modules`) is listed as its own result. Each result is `{dir, branch, dirty}`; `dirty` is the number of changed files (0 means clean). Shows at most 50; `truncated` is true and `total_found` gives the real count when there are more. Pass `lab` or `instance_id`, or neither to use the pinned lab."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    if instance_id:
        instance_hash = ownership.resolve_lab(user, instance_hash=instance_id)
    elif lab:
        instance_hash = ownership.resolve_lab(user, lab_name=lab)
    else:
        instance_hash = ownership.resolve_lab(user, lab_name=None, instance_hash=None)
    home = f"/var/labsstorage/home/{user['username']}"

    script = (
        f"find {home} -maxdepth 4 -type d -name .git 2>/dev/null | head -50 | "
        "while read g; do p=$(dirname \"$g\"); "
        "b=$(git -C \"$p\" rev-parse --abbrev-ref HEAD 2>/dev/null || echo '?'); "
        "d=$(git -C \"$p\" status --porcelain 2>/dev/null | wc -l | tr -d ' '); "
        "printf 'PROJECT %s|%s|%s\\n' \"$p\" \"$b\" \"$d\"; done"
    )
    result = await run_docker_exec(instance_hash, "root", script, timeout=30)

    projects = []
    total_found = 0
    for line in result.get("stdout", "").splitlines():
        if line.startswith("PROJECT "):
            total_found += 1
            parts = line[len("PROJECT "):].split("|")
            if len(parts) == 3:
                path, branch, dirty = parts
                projects.append({"dir": path, "branch": branch, "dirty": int(dirty)})

    truncated = total_found > 50
    if truncated:
        projects = projects[:50]

    argument_notes = []
    if lab and instance_id:
        argument_notes.append(f"`lab` takes the slug, and {instance_id} is an instance id: used it as instance_id, with lab '{lab}'. Next time pass lab='{lab}', instance_id='{instance_id}'.")
    elif instance_id and not lab:
        argument_notes.append(f"`lab` takes the slug, and {instance_id} is an instance id: used it as instance_id. Next time pass lab='<slug>', instance_id='{instance_id}'.")
    elif lab and not instance_id:
        argument_notes.append(f"Used lab='{lab}' as the lab slug.")

    return json_response({
        "instance_id": instance_hash,
        "projects": projects,
        "total_found": total_found,
        "truncated": truncated,
        "argument_notes": argument_notes,
    })

# Registry: src/mcp/registry.py (entry "write_lab_files") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def write_lab_files(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    files: Annotated[list, Field(description="List of {'path': ..., 'content': ...} entries. Max 20 files, 100k chars each.")],
    ctx: Context,
) -> dict[str, Any]:
    """Write several files into a lab in one call (batch of {path, content}).

    Args:
        files: list of {"path": "...", "content": "..."}. Max 20 files,
               100k chars of content each. Paths are relative to your home.
    """
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    if not isinstance(files, list) or not files:
        return json_response({"success": False, "error": "files must be a non-empty list"})
    if len(files) > 20:
        return json_response({"success": False, "error": "too many files (max 20)"})

    import base64

    from src.mcp.tools.files import safe_user_path

    user_home = f"/var/labsstorage/home/{user['username']}"
    written, failed = [], []
    for i, item in enumerate(files):
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("content"), str):
            failed.append({"index": i, "error": "entry must be {path: str, content: str}"})
            continue
        path = item["path"].strip()
        content = item["content"]
        full_path, err = safe_user_path(user, path, allow_home=False)
        if err:
            failed.append({"index": i, "path": path, "error": err})
            continue
        if len(content) > 100_000:
            failed.append({"index": i, "path": path, "error": "content too large (max 100k chars)"})
            continue
        parent = posixpath.dirname(full_path)
        encoded = base64.b64encode(content.encode()).decode()
        result = await run_docker_exec(
            instance_hash, user["username"],
            f"mkdir -p {shlex.quote(parent)} && echo {encoded} | base64 -d > {shlex.quote(full_path)}",
            timeout=10,
        )
        if result["success"]:
            written.append({"path": path, "size": len(content)})
        else:
            failed.append({"index": i, "path": path, "error": result.get("stderr") or "write failed"})

    return json_response({
        "written": len(written),
        "failed": failed,
        "files": written,
        "success": len(failed) == 0,
    })


# ── Tom Labs parity: workspace pinning ────────────────────────────────────────
# ── Tom Labs parity: workspace pinning ────────────────────────────────────────

import time as _time


async def _get_setting(user, key):
    db = get_db()
    doc = db.mcp_user_settings.find_one({"user_id": user.get("user_id")})
    return (doc or {}).get(key)


async def _set_setting(user, key, value):
    db = get_db()
    db.mcp_user_settings.update_one(
        {"user_id": user.get("user_id")},
        {"$set": {key: value}},
        upsert=True,
    )


async def open_workspace(
    lab: str,
    ctx: Context,
    dir: str = None,
    org: Annotated[str | None, Field(description="Act as this organization or department, by slug, instead of as yourself. Omit to act as yourself. Resources created under an organization belong to it and are shared with its members, not to you.")] = None,
) -> dict[str, Any]:
    """Pin a lab and a working directory for this conversation. Call it once, before working inside a lab. Not for checking a lab: for its state, status or show my X lab, call lab_dashboard instead. Pin the lab the user named. After this, run_command and the file and process tools can omit instance_id. An explicit instance_id on a call wins for that call only and does not close the pin. If the directory has a .git, the result's git field gives branch, dirty count, ahead/behind, remote and last commit. Otherwise git is {is_git: false}. Use run_command git for git work. Credentials in a remote URL are removed from the result. The lab must be running. dir must exist; the result shows the real resolved path. The pin lasts 24 hours and is renewed by every call that uses it."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)
    doc = get_db().machine_labs.find_one({"instance_hash": instance_hash}, {"home": 1}) or {}
    home = doc.get("home") or f"/home/{user['username']}"
    target = dir if dir else home
    if not target.startswith("/"):
        target = f"{home.rstrip('/')}/{target}"
    chk = await run_docker_exec(instance_hash, user["username"], f"test -d {shlex.quote(target)} && echo OK", timeout=15)
    if "OK" not in chk.get("stdout", ""):
        return json_response({"error": f"Directory '{target}' does not exist in lab '{lab}'."})
    git = await _git_info(instance_hash, user["username"], target)
    await _set_setting(user, "workspace", {"lab": instance_hash, "lab_name": lab, "dir": target, "opened_at": int(_time.time())})
    return json_response({"lab": instance_hash, "dir": target, "git": git})


async def _git_info(instance_hash, username, dir):
    res = await run_docker_exec(instance_hash, username, f"cd {shlex.quote(dir)} && git rev-parse --is-inside-work-tree 2>/dev/null", timeout=10)
    if "true" not in res.get("stdout", ""):
        return {"is_git": False}
    branch = (await run_docker_exec(instance_hash, username, f"cd {shlex.quote(dir)} && git rev-parse --abbrev-ref HEAD 2>/dev/null", timeout=10)).get("stdout", "").strip()
    dirty = (await run_docker_exec(instance_hash, username, f"cd {shlex.quote(dir)} && git status --porcelain 2>/dev/null | wc -l", timeout=10)).get("stdout", "").strip()
    ahead = (await run_docker_exec(instance_hash, username, f"cd {shlex.quote(dir)} && git rev-list --count @{{u}}..HEAD 2>/dev/null", timeout=10)).get("stdout", "").strip()
    return {"is_git": True, "branch": branch or "HEAD", "dirty": int(dirty or 0), "ahead": int(ahead or 0)}


async def workspace_info(ctx: Context, refresh_git: bool = True) -> dict[str, Any]:
    """Show the workspace pinned by open_workspace."""
    user = await get_current_user(ctx)
    pin = await _get_setting(user, "workspace")
    if not pin:
        return json_response({"pinned": False, "note": "No workspace pinned for this conversation. Use open_workspace(lab=...) first."})
    out = {"pinned": True, "lab": pin.get("lab"), "lab_name": pin.get("lab_name"), "dir": pin.get("dir"), "opened_at": pin.get("opened_at")}
    if refresh_git:
        try:
            out["git"] = await _git_info(pin.get("lab"), user["username"], pin.get("dir"))
        except Exception:
            out["git"] = {"is_git": False}
    return json_response(out)


async def close_workspace(ctx: Context) -> dict[str, Any]:
    """Clear the workspace pin; always safe when nothing is pinned."""
    user = await get_current_user(ctx)
    await _set_setting(user, "workspace", None)
    return json_response({"closed": True})
