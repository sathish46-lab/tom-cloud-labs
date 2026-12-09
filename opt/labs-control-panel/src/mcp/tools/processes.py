"""
MCP Process Management Tools
List processes, stop processes, wait for processes, stats, storage, probe.
"""
from mcp.server.fastmcp import Context
from mcp.types import Tool, TextContent

import asyncio
import re
import shlex
from typing import Any, Annotated, Dict
from pydantic import Field

from src.mcp.db import get_db
from src.mcp.deps import (
    AuthError,
    OwnershipError,
    get_ownership,
    get_current_user,
    json_response,
    run_docker_exec,
    run_docker_exec_detached,
    run_docker_host,
    run_labsctl,
)


# Registry: src/mcp/registry.py (entry "list_lab_processes") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def list_lab_processes(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    ctx: Context,
) -> dict[str, Any]:
    """List running processes in the lab."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    result = await run_docker_exec(
        instance_hash,
        user["username"],
        "ps aux --no-headers",
        timeout=10
    )

    processes = []
    for line in result["stdout"].strip().split('\n'):
        if line.strip():
            parts = line.split(None, 10)
            if len(parts) >= 11:
                processes.append({
                    "user": parts[0],
                    "pid": int(parts[1]) if parts[1].isdigit() else 0,
                    "cpu": float(parts[2]) if parts[2].replace('.', '').isdigit() else 0,
                    "mem": float(parts[3]) if parts[3].replace('.', '').isdigit() else 0,
                    "vsz": parts[4],
                    "rss": parts[5],
                    "tty": parts[6],
                    "stat": parts[7],
                    "start": parts[8],
                    "time": parts[9],
                    "command": parts[10]
                })

    return json_response({
        "instance_hash": instance_hash,
        "processes": processes,
        "count": len(processes)
    })

# Registry: src/mcp/registry.py (entry "stop_lab_process") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def stop_lab_process(
    name: Annotated[str, Field(description="The name given to start_lab_process.")],
    ctx: Context,
    instance_id: Annotated[str | None, Field(description="The 32-character hex instance id of your lab, from list_labs. Not the slug ('my-lab') and not a container name. Omit it to use the lab pinned by open_workspace.")] = None,
    grace: Annotated[int | None, Field(description="Seconds to wait after SIGTERM before SIGKILL.")] = None,
    user: Annotated[str | None, Field(description="'lab' (default) is the lab's own login user. 'root' is root inside the container only.")] = "lab",
) -> dict[str, Any]:
    """Stop a process started with start_lab_process. Sends SIGTERM to the process and its children, waits grace seconds, then sends SIGKILL. Stopping a process that already stopped returns already_stopped, not an error. The log is kept."""
    import re as _re
    import asyncio as _asyncio
    import time as _time

    user_obj = await get_current_user(ctx)
    ownership = get_ownership()
    if instance_id:
        if not _re.match(r"^[0-9a-f]{32}$", instance_id):
            return json_response({"error": f"Pass the 32-hex instance id from list_labs; '{instance_id}' is not a valid instance id."})
        instance_hash = ownership.resolve_lab(user_obj, instance_hash=instance_id)
    else:
        instance_hash = ownership.resolve_lab(user_obj, lab_name=None)

    # Find the process by name
    find_result = await run_docker_exec(
        instance_hash,
        user_obj["username"],
        f"pgrep -f '{name}' || echo 'NOT_FOUND'",
        timeout=10
    )
    if "NOT_FOUND" in find_result["stdout"] or not find_result["stdout"].strip():
        return json_response({
            "instance_id": instance_hash,
            "name": name,
            "state": "already_stopped",
            "stopped": False,
            "note": "Process not running.",
        })

    pid = find_result["stdout"].strip().splitlines()[0].strip()

    # Send SIGTERM
    term_result = await run_docker_exec(
        instance_hash,
        user_obj["username"],
        f"kill -TERM {pid}",
        timeout=10
    )

    grace_s = grace if grace is not None else 10
    await _asyncio.sleep(grace_s)

    # Check if still running
    check_result = await run_docker_exec(
        instance_hash,
        user_obj["username"],
        f"pgrep -f '{name}' || echo 'NOT_FOUND'",
        timeout=10
    )

    if "NOT_FOUND" in check_result["stdout"] or not check_result["stdout"].strip():
        return json_response({
            "instance_id": instance_hash,
            "name": name,
            "pid": pid,
            "state": "stopped",
            "stopped": True,
            "grace": grace_s,
        })

    # Still running: send SIGKILL
    kill_result = await run_docker_exec(
        instance_hash,
        user_obj["username"],
        f"kill -KILL {pid}",
        timeout=10
    )

    return json_response({
        "instance_id": instance_hash,
        "name": name,
        "pid": pid,
        "state": "killed",
        "stopped": kill_result.get("success", False),
        "grace": grace_s,
    })

# Registry: src/mcp/registry.py (entry "wait_for_process") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def wait_for_process(
    name: Annotated[str, Field(description="The name given to start_lab_process.")],
    ctx: Context,
    instance_id: Annotated[str | None, Field(description="The 32-character hex instance id of your lab, from list_labs. Not the slug ('my-lab') and not a container name. Omit it to use the lab pinned by open_workspace.")] = None,
    timeout: Annotated[int | None, Field(description="Seconds to wait. Values above 300 may be cut to 300 when the server is busy (slot_note says so). If it is still running, call again.")] = 60,
    user: Annotated[str | None, Field(description="'lab' (default) is the lab's own login user. 'root' is root inside the container only.")] = "lab",
) -> dict[str, Any]:
    """Wait until a start_lab_process command ends. Use it for jobs that finish, like a download or a build. Returns exit_code and the last log lines. done is true only when the exit code is 0. A non-zero exit returns done: false with the code. If the process is still running when timeout ends, you get state: 'running'; call again to keep waiting. Do not use it for servers: a server only ends when it crashes. Use lab_process_logs or list_lab_processes for servers. exit_code: null with state: 'stopped' means the process was stopped or killed and did not finish."""
    import asyncio as _asyncio
    import re as _re
    import time as _time

    user_obj = await get_current_user(ctx)
    ownership = get_ownership()
    if instance_id:
        if not _re.match(r"^[0-9a-f]{32}$", instance_id):
            return json_response({"error": f"Pass the 32-hex instance id from list_labs; '{instance_id}' is not a valid instance id."})
        instance_hash = ownership.resolve_lab(user_obj, instance_hash=instance_id)
    else:
        instance_hash = ownership.resolve_lab(user_obj, lab_name=None)

    timeout = max(1, min(int(timeout or 60), 300))
    start = _time.time()

    while True:
        if _time.time() - start > timeout:
            return json_response({
                "instance_id": instance_hash,
                "name": name,
                "state": "running",
                "exit_code": None,
                "done": False,
                "error": "Timeout waiting for process",
            })

        result = await run_docker_exec(
            instance_hash,
            user_obj["username"],
            f"ps -p $(pgrep -f '{name}' | head -1) -o pid= 2>/dev/null || echo 'NOT_FOUND'",
            timeout=5
        )

        if "NOT_FOUND" in result["stdout"] or not result["stdout"].strip():
            return json_response({
                "instance_id": instance_hash,
                "name": name,
                "state": "stopped",
                "exit_code": None,
                "done": False,
            })

        pid = result["stdout"].strip().split()[0]
        res = await run_docker_exec(
            instance_hash,
            user_obj["username"],
            f"ps -p {pid} -o pid=,stat= 2>/dev/null || echo 'NOT_FOUND'",
            timeout=5
        )
        if "NOT_FOUND" in res["stdout"] or not res["stdout"].strip():
            return json_response({
                "instance_id": instance_hash,
                "name": name,
                "state": "stopped",
                "exit_code": None,
                "done": False,
            })

        await _asyncio.sleep(2)

# Registry: src/mcp/registry.py (entry "lab_stats") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def lab_stats(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    ctx: Context,
) -> dict[str, Any]:
    """Get resource usage stats (CPU, memory, disk)."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    result = await run_docker_exec(
        instance_hash,
        "root",
        "docker stats --no-stream --format 'table {{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.NetIO}}\t{{.BlockIO}}' " + instance_hash,
        timeout=15
    )

    # Parse docker stats output
    stats = {}
    for line in result["stdout"].strip().split('\n')[1:]:  # Skip header
        if line.strip():
            parts = line.split('\t')
            if len(parts) >= 5:
                stats = {
                    "cpu_percent": parts[0].strip(),
                    "mem_usage": parts[1].strip(),
                    "mem_percent": parts[2].strip(),
                    "net_io": parts[3].strip(),
                    "block_io": parts[4].strip()
                }

    # Also get disk usage
    disk_result = await run_docker_exec(
        instance_hash,
        "root",
        f"df -h /var/labsstorage/home/{user['username']} 2>/dev/null | tail -1",
        timeout=10
    )

    return json_response({
        "instance_hash": instance_hash,
        "container_stats": stats,
        "disk_usage": disk_result["stdout"].strip() if disk_result["success"] else "N/A"
    })

# Registry: src/mcp/registry.py (entry "storage_usage") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def storage_usage(lab: str, ctx: Context) -> dict[str, Any]:
    """Get detailed storage usage breakdown."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    user_home = f"/var/labsstorage/home/{user['username']}"

    # Get directory sizes
    result = await run_docker_exec(
        instance_hash,
        "root",
        f"du -h --max-depth=2 {user_home} 2>/dev/null | sort -hr | head -30",
        timeout=30
    )

    # Get total usage
    total_result = await run_docker_exec(
        instance_hash,
        "root",
        f"du -sh {user_home} 2>/dev/null",
        timeout=15
    )

    return json_response({
        "instance_hash": instance_hash,
        "user_home": user_home,
        "total_usage": total_result["stdout"].strip() if total_result["success"] else "N/A",
        "breakdown": result["stdout"].strip()
    })

# Registry: src/mcp/registry.py (entry "probe_lab") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def probe_lab(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    ctx: Context,
) -> dict[str, Any]:
    """Probe lab connectivity and services."""
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    from src.mcp.db import get_db
    db = get_db()

    doc = db.machine_labs.find_one(
        {"instance_hash": instance_hash},
        {"credentials": 1, "status": 1, "lab_type": 1}
    )

    if not doc:
        return json_response({"error": "Lab not found"})

    results = {
        "instance_hash": instance_hash,
        "status": doc.get("status"),
        "lab_type": doc.get("lab_type"),
        "checks": {}
    }

    creds = doc.get("credentials", {})
    tunnel_ip = creds.get("tunnel_ip")
    docker_ip = creds.get("docker_ip")

    # Test container running
    import subprocess
    container_check = await run_docker_exec(
        instance_hash,
        "root",
        "echo 'container_ok'",
        timeout=5
    )
    results["checks"]["container"] = {
        "running": container_check["success"],
        "output": container_check["stdout"].strip()
    }

    # Test SSH if tunnel_ip available
    if tunnel_ip:
        ssh_test = await run_docker_exec(
            instance_hash,
            user["username"],
            f"ssh -o ConnectTimeout=3 -o BatchMode=yes -o StrictHostKeyChecking=no {user['username']}@{tunnel_ip} 'echo ssh_ok' 2>&1",
            timeout=10
        )
        results["checks"]["ssh"] = {
            "reachable": ssh_test["success"],
            "output": ssh_test["stdout"].strip()[:200]
        }

    # Test code-server if running
    code_check = await run_docker_exec(
        instance_hash,
        user["username"],
        "pgrep -f code-server >/dev/null && echo 'running' || echo 'not_running'",
        timeout=5
    )
    results["checks"]["code_server"] = {
        "running": "running" in code_check["stdout"]
    }

    return json_response(results)

# Registry: src/mcp/registry.py (entry "run_command") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def run_command(
    command: Annotated[str, Field(description="The command to run. Quoting works (echo \"hello world\" is one argument). Pipes, redirection, globs and $VAR need a shell; see shell.")],
    instance_id: Annotated[str | None, Field(description="The 32-character hex instance id of your lab, from list_labs. Not the slug ('my-lab') and not a container name. Omit it to use the lab pinned by open_workspace.")] = None,
    user: Annotated[str | None, Field(description="'lab' (default) runs as the lab's own login user. 'root' runs as root inside the container only.")] = "lab",
    shell: Annotated[bool | None, Field(description="Default: automatic. A command with | & ; < > $ or a backtick runs in the shell; anything else runs as plain arguments. Pass true or false to force one mode.")] = None,
    cwd: Annotated[str | None, Field(description="Absolute working directory in the container. Defaults to the open_workspace directory, or the lab user's home.")] = None,
    timeout: Annotated[int | None, Field(description="Seconds before the command is killed. Default 60, max 900 unless the platform administrator changed them; a larger value is clamped to the max and noted in the result.")] = 60,
    ctx: Context = None,
) -> dict[str, Any]:
    """Run a shell command in one of your running labs and return its output. Works on labs you own, labs of an org or department you belong to, and labs shared with you with code access. The lab must be running. If the user named a lab and asked for its state or status, do not run commands: call lab_dashboard. A lab named after software ("docker") is that lab, not a program to look for in another lab. Output is capped at 256 KB. A command that runs and fails is a normal result: read output and the non-zero exit_code. An error means the command did not run at all. timed_out: true means the command was killed inside the lab when the timeout passed. It may have changed things before it stopped. For slow commands, pass a larger timeout instead of retrying. For files, prefer read_lab_file, write_lab_file, edit_lab_file, glob_lab_files and grep_lab_files. For a server or anything that must keep running, use start_lab_process: a command put in the background here is killed when the call ends."""
    if ctx is None:
        raise TypeError("run_command: missing required argument 'ctx'")
    user_obj = await get_current_user(ctx)
    ownership = get_ownership()
    if instance_id:
        import re as _re
        if not _re.match(r"^[0-9a-f]{32}$", instance_id):
            return json_response({"error": "Pass the 32-hex instance id from list_labs."})
        instance_hash = ownership.resolve_lab(user_obj, instance_hash=instance_id)
    else:
        instance_hash = ownership.resolve_lab(user_obj, lab_name=None)

    if not command or not command.strip():
        return json_response({"success": False, "error": "command must not be empty"})

    timeout = max(1, min(int(timeout or 60), 900))
    home = f"/var/labsstorage/home/{user_obj['username']}"
    target_dir = cwd if cwd else home
    wrapped = f"cd {target_dir} 2>/dev/null && {command}"

    try:
        result = await run_docker_exec(instance_hash, user_obj["username"], wrapped, timeout=timeout)
    except ValueError as e:
        return json_response({"success": False, "error": str(e)})

    stdout = result.get("stdout") or ""
    stderr = result.get("stderr") or ""
    truncated = False
    if len(stdout) > 60_000:
        stdout = stdout[:60_000] + "\n...[truncated]"
        truncated = True
    if len(stderr) > 20_000:
        stderr = stderr[:20_000] + "\n...[truncated]"
        truncated = True

    return json_response({
        "instance_id": instance_hash,
        "command": command,
        "exit_code": result.get("exit_code"),
        "output": stdout,
        "stderr": stderr,
        "success": result.get("success", False),
        "truncated": truncated,
    })

# Registry: src/mcp/registry.py (entry "start_lab_process") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def start_lab_process(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    name: Annotated[str, Field(description="Process id, letters/digits/dot/dash/underscore, max 64 chars.")],
    command: Annotated[str, Field(description="Shell command to run in the background (cwd = your home).")],
    ctx: Context,
) -> dict[str, Any]:
    """Start a long-running background process in your lab (survives this call).

    Args:
        name: process id, letters/digits/dot/dash/underscore, max 64 chars.
        command: shell command to run in the background (cwd = your home).
    """
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    name = (name or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name) or name in (".", ".."):
        return json_response({
            "success": False,
            "error": "name must match [A-Za-z0-9._-]{1,64} (no slashes)",
        })
    if not command or not command.strip():
        return json_response({"success": False, "error": "command must not be empty"})
    if len(command) > 20_000:
        return json_response({"success": False, "error": "command too long"})

    home = f"/var/labsstorage/home/{user['username']}"
    pdir = f"{home}/.labs-processes"
    pidfile = f"{pdir}/{name}.pid"
    logfile = f"{pdir}/{name}.log"

    # Refuse if a live process with this name already exists.
    probe = await run_docker_exec(
        instance_hash, user["username"],
        f"test -f {pidfile} && kill -0 $(cat {pidfile}) 2>/dev/null && echo ALIVE || echo FREE",
        timeout=10,
    )
    if "ALIVE" in (probe.get("stdout") or ""):
        return json_response({
            "success": False,
            "error": f"process {name!r} is already running (stop it first)",
            "name": name,
        })

    script = (
        f"mkdir -p {pdir} && rm -f {pidfile} && "
        f"nohup bash -c {shlex.quote(command)} > {logfile} 2>&1 < /dev/null & "
        f"echo $! > {pidfile}"
    )
    start = await run_docker_exec_detached(instance_hash, user["username"], script, timeout=30)
    if not start.get("success"):
        return json_response({
            "success": False,
            "error": start.get("stderr") or "failed to start process",
        })

    # docker exec -d returns immediately — poll briefly for the pidfile.
    pid = None
    for _ in range(10):
        await asyncio.sleep(0.2)
        check = await run_docker_exec(
            instance_hash, user["username"],
            f"cat {pidfile} 2>/dev/null || echo MISSING",
            timeout=10,
        )
        out = (check.get("stdout") or "").strip()
        if out and out != "MISSING":
            try:
                pid = int(out.splitlines()[-1])
                break
            except ValueError:
                continue

    if pid is None:
        tail = await run_docker_exec(
            instance_hash, user["username"],
            f"tail -n 20 {logfile} 2>/dev/null || true",
            timeout=10,
        )
        return json_response({
            "success": False,
            "error": "process started but did not report a pid (see log tail)",
            "name": name,
            "log_tail": tail.get("stdout", ""),
        })

    return json_response({
        "success": True,
        "name": name,
        "pid": pid,
        "command": command,
        "log": logfile,
        "hint": "read output with lab_process_logs(lab=..., name=...)",
    })

# Registry: src/mcp/registry.py (entry "lab_process_logs") — enabled/tier/cls controlled there (enabled=False or comment out the entry to disable).

async def lab_process_logs(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    ctx: Context,
    name: Annotated[str | None, Field(description="Process name (from start_lab_process); omit to list all.")] = "",
    lines: Annotated[int, Field(description="Tail size for the log (1-2000, default 200).")] = 200,
) -> dict[str, Any]:
    """Show background-process log output, or list all started processes.

    Args:
        name: process name (from start_lab_process); omit to list all.
        lines: tail size for the log (1-2000, default 200).
    """
    user = await get_current_user(ctx)
    ownership = get_ownership()
    instance_hash = ownership.resolve_lab(user, lab_name=lab)

    home = f"/var/labsstorage/home/{user['username']}"
    pdir = f"{home}/.labs-processes"

    name = (name or "").strip()
    if not name:
        listing = await run_docker_exec(
            instance_hash, user["username"],
            f"if [ -d {pdir} ]; then for p in {pdir}/*.pid; do "
            "[ -e \"$p\" ] || continue; n=$(basename \"$p\" .pid); "
            "pid=$(cat \"$p\"); if kill -0 \"$pid\" 2>/dev/null; then s=running; else s=stopped; fi; "
            "echo \"$n|$pid|$s\"; done; else echo NO_DIR; fi",
            timeout=10,
        )
        procs = []
        for line in (listing.get("stdout") or "").splitlines():
            parts = line.strip().split("|")
            if len(parts) == 3 and parts[0] != "NO_DIR":
                procs.append({"name": parts[0], "pid": parts[1], "status": parts[2]})
        return json_response({"processes": procs, "count": len(procs)})

    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name) or name in (".", ".."):
        return json_response({"success": False, "error": "invalid process name"})

    pidfile = f"{pdir}/{name}.pid"
    logfile = f"{pdir}/{name}.log"
    lines = max(1, min(int(lines or 200), 2000))

    status = await run_docker_exec(
        instance_hash, user["username"],
        f"if [ -f {pidfile} ] || [ -f {logfile} ]; then echo EXISTS; "
        f"else echo MISSING; fi; "
        f"pid=$(cat {pidfile} 2>/dev/null); "
        "if [ -n \"$pid\" ] && kill -0 \"$pid\" 2>/dev/null; then echo \"PID $pid\"; echo RUNNING; "
        "elif [ -n \"$pid\" ]; then echo \"PID $pid\"; echo STOPPED; else echo NO_PID; fi",
        timeout=10,
    )
    out = status.get("stdout") or ""
    if "MISSING" in out.splitlines()[0:1] and "EXISTS" not in out:
        return json_response({
            "success": False,
            "error": f"no process named {name!r}",
            "hint": "omit name to list started processes",
        })

    log = await run_docker_exec(
        instance_hash, user["username"],
        f"tail -n {lines} {logfile} 2>/dev/null || echo 'NO_LOG'",
        timeout=10,
    )

    pid = None
    for line in out.splitlines():
        if line.startswith("PID "):
            pid = int(line.split()[1])
    running = "RUNNING" in out

    return json_response({
        "name": name,
        "exists": True,
        "pid": pid,
        "running": running,
        "log": log.get("stdout") or "",
        "lines": lines,
    })


# ── Tom Labs-parity names (aliases) ───────────────────────────────────────────

async def storage_space(
    lab: Annotated[str, Field(description="The lab slug or instance hash.")],
    ctx: Context,
) -> dict[str, Any]:
    """Show a lab's storage usage."""
    return await storage_usage(lab, ctx)


async def lab_probe(lab: str, ctx: Context) -> dict[str, Any]:
    """Probe a lab's connectivity and services."""
    return await probe_lab(lab, ctx)
