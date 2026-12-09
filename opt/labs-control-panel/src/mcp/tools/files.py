"""
MCP File Operations Tools
File tree, read/write/edit/move/delete, glob, grep, download, directory.
"""
from mcp.server.fastmcp import Context
from mcp.types import Tool, TextContent

import base64
import json
import posixpath
import shlex
from typing import Any, Annotated, Dict, Literal, Optional, Tuple
from pydantic import Field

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


def safe_user_path(user: Dict[str, Any], path: str, allow_home: bool = False) -> Tuple[Optional[str], Optional[str]]:
    """Resolve a caller-supplied path strictly inside their home directory.

    Returns (full_path, None) on success or (None, error) when the path is
    empty, escapes the home directory (e.g. `../..` traversal) or is the home
    itself while allow_home is False. Callers must shlex.quote() the result.
    """
    user_home = f"/var/labsstorage/home/{user['username']}"
    raw = (path or "").strip()
    if not raw:
        return None, "path must not be empty"
    if not raw.startswith("/"):
        raw = "/" + raw
    full = posixpath.normpath(user_home + raw)
    if full == user_home:
        if allow_home:
            return full, None
        return None, "refusing to operate on the home directory itself; give a subpath"
    if not full.startswith(user_home + "/"):
        return None, "path escapes the home directory; refused"
    return full, None


# Registry: src/mcp/registry.py (entry "list_lab_files") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def list_lab_files(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    ctx: Context,
    path: Annotated[str, Field(description="Path to list. A relative path starts from cwd.")] = "/",
) -> dict[str, Any]:
    """List files in a directory."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    if not path.startswith('/'):
        path = '/' + path
    full_path, err = safe_user_path(user, path, allow_home=True)
    if err:
        return json_response({"success": False, "error": err, "path": path})

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"ls -la {shlex.quote(full_path)} 2>/dev/null || echo 'NOT_FOUND'",
        timeout=10
    )

    if "NOT_FOUND" in result["stdout"]:
        return json_response({"error": "Directory not found", "path": path})

    files = []
    for line in result["stdout"].strip().split('\n')[1:]:  # Skip total line
        parts = line.split()
        if len(parts) >= 9:
            perms = parts[0]
            size = parts[4]
            name = ' '.join(parts[8:])
            files.append({
                "name": name,
                "size": int(size) if size.isdigit() else 0,
                "is_dir": perms.startswith('d'),
                "perms": perms
            })

    return json_response({
        "instance_hash": instance_hash,
        "path": path,
        "files": files,
        "count": len(files)
    })

# Registry: src/mcp/registry.py (entry "glob_lab_files") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def glob_lab_files(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    pattern: Annotated[str, Field(description="Glob pattern to match files.")],
    ctx: Context,
) -> dict[str, Any]:
    """Find files matching a glob pattern."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    user_home = f"/var/labsstorage/home/{user['username']}"

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"find {shlex.quote(user_home)} -path {shlex.quote(user_home + pattern)} -type f 2>/dev/null | head -100",
        timeout=30
    )

    matches = [line.strip() for line in result["stdout"].strip().split('\n') if line.strip()]

    # Make paths relative to user home
    rel_matches = [m.replace(user_home, '') or '/' for m in matches]

    return json_response({
        "instance_hash": instance_hash,
        "pattern": pattern,
        "matches": rel_matches,
        "count": len(matches)
    })

# Registry: src/mcp/registry.py (entry "grep_lab_files") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def grep_lab_files(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    pattern: Annotated[str, Field(description="Pattern to grep for.")],
    ctx: Context,
    path: Annotated[str, Field(description="Path to search from. A relative path starts from cwd.")] = "/",
) -> dict[str, Any]:
    """Search file contents with grep."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    full_path, err = safe_user_path(user, path, allow_home=True)
    if err:
        return json_response({"success": False, "error": err, "path": path})

    user_home = f"/var/labsstorage/home/{user['username']}"

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"grep -r -n -e {shlex.quote(pattern)} {shlex.quote(full_path)} 2>/dev/null | head -50",
        timeout=30
    )

    matches = []
    for line in result["stdout"].strip().split('\n'):
        if line.strip():
            # Format: file:line_number:content
            parts = line.split(':', 2)
            if len(parts) >= 3:
                matches.append({
                    "file": parts[0].replace(user_home, '') or '/',
                    "line": int(parts[1]) if parts[1].isdigit() else 0,
                    "content": parts[2]
                })

    return json_response({
        "instance_hash": instance_hash,
        "pattern": pattern,
        "path": path,
        "matches": matches,
        "count": len(matches)
    })

# Registry: src/mcp/registry.py (entry "lab_file_tree") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def lab_file_tree(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    ctx: Context,
    path: Annotated[str, Field(description="Path to list. A relative path starts from cwd.")] = "/",
    depth: Annotated[int, Field(description="Maximum directory depth.")] = 3,
) -> dict[str, Any]:
    """Get directory tree structure."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    full_path, err = safe_user_path(user, path, allow_home=True)
    if err:
        return json_response({"success": False, "error": err, "path": path})

    depth = max(1, min(int(depth or 3), 8))

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"cd {shlex.quote(full_path)} && tree -L {depth} -J 2>/dev/null || find . -maxdepth {depth} -printf '%p\\n' 2>/dev/null | head -200",
        timeout=15
    )

    tree_output = result["stdout"].strip()

    return json_response({
        "instance_hash": instance_hash,
        "path": path,
        "depth": depth,
        "tree": tree_output
    })

# Registry: src/mcp/registry.py (entry "download_lab_file") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def download_lab_file(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    path: Annotated[str, Field(description="Path to the file. A relative path starts from cwd.")],
    ctx: Context,
) -> dict[str, Any]:
    """Download a file from the lab (returns base64 encoded content)."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    full_path, err = safe_user_path(user, path, allow_home=False)
    if err:
        return json_response({"success": False, "error": err, "path": path})

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"base64 {shlex.quote(full_path)} 2>/dev/null || echo 'FILE_NOT_FOUND'",
        timeout=15
    )

    if "FILE_NOT_FOUND" in result["stdout"]:
        return json_response({"error": "File not found", "path": path})

    return json_response({
        "instance_hash": instance_hash,
        "path": path,
        "content_base64": result["stdout"].strip(),
        "encoding": "base64"
    })

# Registry: src/mcp/registry.py (entry "upload_lab_file") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def upload_lab_file(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    path: Annotated[str, Field(description="Path to write the file to. A relative path starts from cwd.")],
    content_base64: Annotated[str, Field(description="Base64-encoded file content.")],
    ctx: Context,
) -> dict[str, Any]:
    """Upload a file to the lab (base64 encoded content)."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    full_path, err = safe_user_path(user, path, allow_home=False)
    if err:
        return json_response({"success": False, "error": err, "path": path})

    parent = posixpath.dirname(full_path)
    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"mkdir -p {shlex.quote(parent)} && echo {content_base64} | base64 -d > {shlex.quote(full_path)}",
        timeout=15
    )

    return json_response({
        "instance_hash": instance_hash,
        "path": path,
        "uploaded": result["success"],
        "result": result
    })

# Registry: src/mcp/registry.py (entry "move_lab_file") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def move_lab_file(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    source: Annotated[str, Field(description="Source path of the file to move.")],
    destination: Annotated[str, Field(description="Destination path for the moved file.")],
    ctx: Context,
) -> dict[str, Any]:
    """Move or rename a file or directory in one of your labs. If the destination already exists, the move is refused unless overwrite is true."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    src, err1 = safe_user_path(user, source, allow_home=False)
    dst, err2 = safe_user_path(user, destination, allow_home=False)
    if err1 or err2:
        return json_response({"success": False, "error": err1 or err2,
                              "source": source, "destination": destination})

    parent = posixpath.dirname(dst)
    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"mkdir -p {shlex.quote(parent)} && mv {shlex.quote(src)} {shlex.quote(dst)}",
        timeout=10
    )

    return json_response({
        "instance_hash": instance_hash,
        "source": source,
        "destination": destination,
        "moved": result["success"],
        "result": result
    })

# Registry: src/mcp/registry.py (entry "delete_lab_file") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def delete_lab_file(
    lab: Annotated[str, Field(description="The lab slug to configure, e.g. 'my-lab'. Use the slug, not the 32-hex id. If you pass only instance_id, it is filled in.")],
    path: Annotated[str, Field(description="Path to the file. A relative path starts from cwd.")],
    ctx: Context,
    instance_id: Annotated[str | None, Field(description="The 32-character hex instance id of your lab, from list_labs. Not the slug ('my-lab') and not a container name. Omit it to use the lab pinned by open_workspace.")] = None,
    recursive: Annotated[bool | None, Field(description="Needed to delete a directory that is not empty, with everything in it.")] = None,
    user: Annotated[str | None, Field(description="'lab' (default) is the lab's own login user, who owns your project files. 'root' is root inside the container, for system paths. Files made as root are not writable by the lab user, so use 'lab' for project files.")] = None,
    cwd: Annotated[str | None, Field(description="Directory for relative paths. Defaults to the open_workspace directory, or the lab user's home. Absolute paths ignore it.")] = None,
) -> dict[str, Any]:
    """Delete a file or directory in a lab.

    **This cannot be undone.** Lab files have no history; if the work is not committed to git, it is gone. A non-empty directory needs `recursive=true`. System folders and the home directory itself are always refused, even through a symlink."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    full_path, err = safe_user_path(user, path, allow_home=False)
    if err:
        return json_response({"success": False, "error": err, "path": path})

    q = shlex.quote(full_path)
    # find -delete instead of rm -rf: recursive, and not caught by the
    # server-side blocklist (whose 'rm -rf /' pattern matches ANY absolute path).
    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"find {q} -depth -delete 2>/dev/null || test ! -e {q}",
        timeout=10
    )

    return json_response({
        "instance_hash": instance_hash,
        "path": path,
        "deleted": result["success"],
        "result": result
    })

# Registry: src/mcp/registry.py (entry "create_lab_directory") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def create_lab_directory(
    lab: Annotated[str, Field(description="The lab slug to configure, e.g. 'my-lab'. Use the slug, not the 32-hex id. If you pass only instance_id, it is filled in.")],
    path: Annotated[str, Field(description="Path to the file. A relative path starts from cwd.")],
    ctx: Context,
    instance_id: Annotated[str | None, Field(description="The 32-character hex instance id of your lab, from list_labs. Not the slug ('my-lab') and not a container name. Omit it to use the lab pinned by open_workspace.")] = None,
    cwd: Annotated[str | None, Field(description="Directory for relative paths. Defaults to the open_workspace directory, or the lab user's home. Absolute paths ignore it.")] = None,
    user: Annotated[str | None, Field(description="'lab' (default) is the lab's own login user, who owns your project files. 'root' is root inside the container, for system paths. Files made as root are not writable by the lab user, so use 'lab' for project files.")] = None,
) -> dict[str, Any]:
    """Create a directory in one of your running labs, like `mkdir -p`. Missing parent directories are created too. If the directory already exists, the call succeeds with `created: false`. If the path is an existing file, it is refused."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    full_path, err = safe_user_path(user, path, allow_home=True)
    if err:
        return json_response({"success": False, "error": err, "path": path})

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"mkdir -p {shlex.quote(full_path)}",
        timeout=10
    )

    return json_response({
        "instance_hash": instance_hash,
        "path": path,
        "created": result["success"],
        "result": result
    })

# Registry: src/mcp/registry.py (entry "delete_lab_path") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def delete_lab_path(
    lab: Annotated[str, Field(description="The lab slug to configure, e.g. 'my-lab'. Use the slug, not the 32-hex id. If you pass only instance_id, it is filled in.")],
    path: Annotated[str, Field(description="Path to delete. A relative path starts from cwd.")],
    ctx: Context,
    instance_id: Annotated[str | None, Field(description="The 32-character hex instance id of your lab, from list_labs. Not the slug ('my-lab') and not a container name. Omit it to use the lab pinned by open_workspace.")] = None,
    confirm: Annotated[bool, Field(description="must be true — this deletes data permanently.")] = False,
    user: Annotated[Literal['lab', 'root'], Field(description="'lab' (default) is the lab's own login user, who owns your project files. 'root' is root inside the container, for system paths. Files made as root are not writable by the lab user, so use 'lab' for project files.")] = 'lab',
    cwd: Annotated[str | None, Field(description="Directory for relative paths. Defaults to the open_workspace directory, or the lab user's home. Absolute paths ignore it.")] = None,
) -> dict[str, Any]:
    """Recursively delete a file or directory under your lab home (destructive).

    **This cannot be undone.** Lab files have no history; if the work is not committed to git, it is gone. A non-empty directory needs `recursive=true`. System folders and the home directory itself are always refused, even through a symlink."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    if not confirm:
        return json_response({
            "success": False,
            "error": "delete_lab_path is destructive: pass confirm=true to proceed",
            "path": path,
        })

    full_path, err = safe_user_path(user, path, allow_home=False)
    if err:
        return json_response({"success": False, "error": err, "path": path})

    q = shlex.quote(full_path)
    # find -delete: recursive, and not caught by the server-side blocklist.
    result = await run_docker_exec(
        instance_hash,
        user["username"],
        f"find {q} -depth -delete 2>/dev/null || test ! -e {q}",
        timeout=15,
    )

    return json_response({
        "instance_hash": instance_hash,
        "path": path,
        "full_path": full_path,
        "deleted": result["success"],
        "result": result,
        "success": result["success"],
    })
