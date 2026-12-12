#!/usr/bin/env python3
"""
Shared guard for every test that talks to Mongo.

Refuses to run unless the MongoDB URI points at localhost (127.0.0.1 or
localhost), i.e. a throwaway mongod started by the test suite itself. Never
lets a test suite connect to the remote/production database by accident.

Usage in a test module:

    from tests.mongo_guard import assert_local_mongo, mongo_host
    uri = os.environ.get("MCP_MONGO_URI") or <however the suite builds it>
    host = mongo_host(uri)
    print(f"DB host: {host}")
    assert_local_mongo(uri)   # raises RuntimeError if the host is remote
"""
from __future__ import annotations

import os
import re

try:
    from pymongo.uri_parser import parse_uri
except Exception:  # pragma: no cover - pymongo is always present here
    parse_uri = None

# Hosts that are safe to test against: the loopback / throwaway container only.
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


def mongo_host(uri: str | None = None) -> str:
    """Return the host portion of a MongoDB URI, or 'unknown' if it can't be parsed."""
    uri = uri or os.environ.get("MCP_MONGO_URI", "")
    if not uri:
        return "unknown"
    if parse_uri is not None:
        try:
            info = parse_uri(uri)
            hosts = info.get("hosts", [])
            if hosts:
                return f"{hosts[0][0]}:{hosts[0][1]}"
        except Exception:
            pass
    m = re.search(r"@?([^:/]+):(\d+)", uri.split("://", 1)[-1] if "://" in uri else uri)
    return m.group(1) if m else "unknown"


def assert_local_mongo(uri: str | None = None) -> str:
    """Assert the MongoDB URI targets localhost/throwaway; return the host.

    Raises RuntimeError if the URI points at a remote host (e.g. prodmongo) —
    a test suite must never run against production data.
    """
    host = mongo_host(uri).split(":")[0]
    if host not in LOCAL_HOSTS:
        raise RuntimeError(
            f"Refusing to run MongoDB test against remote host '{host}'. "
            "Mongo tests may only use a throwaway localhost mongod "
            "(set MCP_MONGO_URI to a local mongod)."
        )
    return host
