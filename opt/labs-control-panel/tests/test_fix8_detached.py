"""
Fix 8 test: run_docker_exec_detached must be truly detached.

It must NOT await proc.communicate() (which would wait for the container
process to finish). It should start docker exec -d and return immediately.
"""

import asyncio
import sys
from unittest.mock import patch, MagicMock, AsyncMock

sys.path.insert(0, "/Users/sathish/Development/Dev_lab/opt/labs-control-panel")

from src.mcp.deps import run_docker_exec_detached


class FakeStderr:
    def __init__(self, data):
        self._data = data

    async def read(self):
        return self._data


class FakeProc:
    """Fake subprocess that returns immediately (like docker exec -d)."""
    def __init__(self, returncode=0, stderr=b""):
        self.returncode = returncode
        self.stderr = FakeStderr(stderr)

    async def wait(self):
        return self.returncode


async def test_detached_returns_immediately():
    """run_docker_exec_detached must return without waiting for communicate."""
    fake_proc = FakeProc(returncode=0, stderr=b"")

    async def fake_create_subprocess_exec(*args, **kwargs):
        return fake_proc

    with patch("src.mcp.deps.asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec), \
         patch("src.mcp.deps.get_config") as mock_cfg:
        mock_cfg.return_value.labctl_path = "/usr/local/bin/labsctl"
        start = asyncio.get_event_loop().time()
        result = await run_docker_exec_detached("instance_hash", "user", "sleep 100")
        elapsed = asyncio.get_event_loop().time() - start

    assert result["success"] is True, result
    assert result["exit_code"] == 0, result
    # Must return immediately (well under the 30s timeout)
    assert elapsed < 5, f"took {elapsed}s — may be waiting for communicate()"
    print(f"PASS: detached returns immediately ({elapsed:.3f}s)")


async def test_detached_failure():
    """Non-zero returncode from docker exec -d → success=False."""
    fake_proc = FakeProc(returncode=1, stderr=b"container not found")

    async def fake_create_subprocess_exec(*args, **kwargs):
        return fake_proc

    with patch("src.mcp.deps.asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec), \
         patch("src.mcp.deps.get_config") as mock_cfg:
        mock_cfg.return_value.labctl_path = "/usr/local/bin/labsctl"
        result = await run_docker_exec_detached("instance_hash", "user", "bad cmd")

    assert result["success"] is False, result
    assert result["exit_code"] == 1, result
    assert "container not found" in result["stderr"], result
    print("PASS: docker exec -d failure → success=False")


if __name__ == "__main__":
    asyncio.run(test_detached_returns_immediately())
    asyncio.run(test_detached_failure())
    print("\nAll Fix 8 tests passed.")
