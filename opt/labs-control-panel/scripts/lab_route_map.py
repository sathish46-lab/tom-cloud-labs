#!/usr/bin/env python3
"""Emit ``tunnel_ip<TAB>docker_ip`` pairs for restoring host routes.

The Docker address is read from the stored top-level ``docker_ip`` first and
falls back to ``credentials.docker_ip`` for older records. A lab that has a
tunnel but no Docker IP is reported on stderr (loudly) and skipped; routes are
never guessed from the tunnel octet.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))


def route_entries(rows):
    """Return (pairs, missing) for an iterable of machine_labs documents."""
    pairs = []
    missing = []
    for lab in rows:
        creds = lab.get("credentials") or {}
        tunnel = lab.get("internal_ip") or creds.get("tunnel_ip")
        if not tunnel:
            continue
        docker_ip = lab.get("docker_ip") or creds.get("docker_ip")
        if not docker_ip:
            missing.append({
                "instance": lab.get("instance_hash"), "tunnel": tunnel,
            })
            continue
        pairs.append((tunnel, docker_ip))
    return pairs, missing


def main():
    import pymongo
    from src.config import Config

    cfg = Config()
    client = pymongo.MongoClient(cfg.mongo_uri, serverSelectionTimeoutMS=2000)
    try:
        rows = client[cfg.main_db]["machine_labs"].find(
            {},
            {
                "instance_hash": 1, "internal_ip": 1, "docker_ip": 1,
                "credentials.tunnel_ip": 1, "credentials.docker_ip": 1,
            },
        )
        pairs, missing = route_entries(rows)
    finally:
        client.close()

    for tunnel, docker_ip in pairs:
        print(f"{tunnel}\t{docker_ip}")
    for item in missing:
        print(
            "[WARN] No stored docker_ip for peer "
            f"{item['tunnel']} (lab {item['instance']}); skipping route.",
            file=sys.stderr,
        )
    print(
        f"[INFO] route map: {len(pairs)} usable, {len(missing)} missing docker_ip",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
