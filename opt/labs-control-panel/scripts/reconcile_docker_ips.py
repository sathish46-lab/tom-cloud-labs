#!/usr/bin/env python3
"""Read-only reconciliation of docker_ip_registry with machine_labs.

    python3 scripts/reconcile_docker_ips.py            # report only
    python3 scripts/reconcile_docker_ips.py --apply    # seed claims from labs

``--apply`` marks registry rows claimed for every machine_labs.docker_ip and
reports duplicate holders instead of overwriting them. Without it nothing is
written. Running containers are read with ``docker network inspect``.
"""
import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

import pymongo

from src import docker_ip_allocator
from src.config import Config


def _running_ips(network):
    """IPs of *running* containers attached to `network` (read-only)."""
    names = set()
    try:
        ps = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=10,
        )
        names = set(ps.stdout.split())
    except Exception:
        return []
    try:
        out = subprocess.run(
            ["docker", "network", "inspect", network, "--format",
             "{{json .Containers}}"],
            capture_output=True, text=True, timeout=10,
        )
        containers = json.loads(out.stdout or "{}")
    except Exception:
        return []
    ips = []
    for entry in containers.values():
        if entry.get("Name") not in names:
            continue
        address = (entry.get("IPv4Address") or "").split("/")[0]
        if address:
            ips.append(address)
    return sorted(set(ips))


_ROUTE_RE = re.compile(
    r"^\s*(\d+\.\d+\.\d+\.\d+)\s+via\s+(\d+\.\d+\.\d+\.\d+)\b"
)


def _host_routes():
    """Read host routes (read-only)."""
    try:
        out = subprocess.run(
            ["ip", "route", "show"], capture_output=True, text=True, timeout=10,
        )
        return out.stdout
    except Exception:
        return ""


def parse_ip_routes(text):
    routes = []
    for line in (text or "").splitlines():
        match = _ROUTE_RE.match(line)
        if match:
            routes.append((match.group(1), match.group(2)))
    return routes


def find_orphan_routes(routes, labs=(), instances=(), challenges=(),
                       registry=(), running_ips=None, tunnel_prefix=""):
    """Return host routes whose tunnel/docker owner is stale or missing."""
    running = set(running_ips or [])
    tunnel_owner = {}
    docker_owner = {}

    def add(collection, row, tunnel, docker_ip):
        if tunnel:
            tunnel_owner[tunnel] = (collection, row.get("instance_hash"), docker_ip)
        if docker_ip:
            docker_owner[docker_ip] = (collection, row.get("instance_hash"))

    for lab in labs:
        creds = lab.get("credentials") or {}
        add("machine_labs", lab,
            lab.get("internal_ip") or creds.get("tunnel_ip"),
            lab.get("docker_ip") or creds.get("docker_ip"))
    for row in instances:
        deploy = row.get("deploy") or {}
        creds = deploy.get("credentials") or row.get("credentials") or {}
        add("instances", row,
            row.get("internal_ip") or creds.get("tunnel_ip"),
            row.get("docker_ip") or creds.get("docker_ip"))
    for row in challenges:
        creds = row.get("credentials") or {}
        add("challenge_instances", row,
            row.get("internal_ip") or creds.get("tunnel_ip"),
            row.get("docker_ip") or creds.get("docker_ip"))
    for row in registry:
        ip = row.get("ip")
        if row.get("status") == "claimed" and ip and ip not in docker_owner:
            docker_owner[ip] = ("docker_ip_registry", row.get("instance_hash"))

    orphans = []
    for tunnel, via in routes:
        if tunnel_prefix and not tunnel.startswith(tunnel_prefix):
            continue
        owner = tunnel_owner.get(tunnel)
        via_owner = docker_owner.get(via)
        expected = owner[2] if owner else None
        reasons = []
        if not owner:
            reasons.append("no owning lab")
        elif expected != via:
            reasons.append("via mismatch")
        if running and via not in running:
            reasons.append("via not running")
        if not reasons:
            continue
        orphans.append({
            "tunnel": tunnel,
            "via": via,
            "owner_collection": owner[0] if owner else
            (via_owner[0] if via_owner and via_owner[0] == "docker_ip_registry"
             else (f"{via_owner[0]}(docker_ip)" if via_owner else "")),
            "owner_instance": owner[1] if owner else
            (via_owner[1] if via_owner else ""),
            "expected_docker_ip": expected,
            "reasons": reasons,
        })
    return orphans


def _print_report(report):
    print("labs missing a registry claim: "
          f"{len(report['labs_missing_claim'])}")
    for item in report["labs_missing_claim"]:
        print(f"  octet {item['octet']} {item['instance']} "
              f"docker_ip={item['docker_ip']} "
              f"registry={item['registry_status']}/{item['registry_instance']}")
    print(f"claims without a matching lab: {len(report['claims_without_lab'])}")
    for item in report["claims_without_lab"]:
        print(f"  octet {item['octet']} {item['ip']} -> {item['instance']}")
    print(f"duplicate lab docker_ip: {len(report['duplicate_labs'])}")
    for item in report["duplicate_labs"]:
        print(f"  octet {item['octet']} {item['ip']} {item['instances']}")
    print(f"registry/lab IP drift: {len(report['ip_drift'])}")
    for item in report["ip_drift"]:
        print(f"  octet {item['octet']} {item['instance']} "
              f"lab={item['machine_labs']} registry={item['registry']}")
    print(f"claimed but not running: {len(report['claims_not_running'])}")
    for ip in report["claims_not_running"]:
        print(f"  {ip}")
    print(f"running but unclaimed: {len(report['running_unclaimed'])}")
    for ip in report["running_unclaimed"]:
        print(f"  {ip}")
    print(f"orphan host routes: {len(report.get('orphan_host_routes', []))}")
    for item in report.get("orphan_host_routes", []):
        print(f"  {item['tunnel']} via {item['via']} "
              f"owner={item['owner_collection']}/{item['owner_instance']} "
              f"expected={item['expected_docker_ip']} "
              f"reasons={','.join(item['reasons'])}")


def _print_docker_ip_sources(sources):
    print("docker_ip source: "
          f"top-level={sources['top_level']} "
          f"credentials-only={sources['credentials_only']} "
          f"missing={sources['missing']} "
          f"conflicting={sources['conflicting']}")
    for item in sources["credentials_only_labs"]:
        print(f"  CREDENTIALS-ONLY {item['instance']} tunnel={item['tunnel']} "
              f"docker_ip={item['docker_ip']}")
    for item in sources["missing_labs"]:
        print(f"  MISSING docker_ip {item['instance']} tunnel={item['tunnel']}")
    for item in sources["conflicting_labs"]:
        print(f"  CONFLICT {item['instance']} top-level={item['top_level']} "
              f"credentials={item['credentials']}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true",
                        help="seed claims from machine_labs (writes registry)")
    parser.add_argument("--backfill-docker-ip", action="store_true",
                        help="copy credentials.docker_ip to top-level docker_ip "
                             "(dry-run unless --apply)")
    args = parser.parse_args()

    cfg = Config()
    client = pymongo.MongoClient(cfg.mongo_uri, serverSelectionTimeoutMS=3000)
    db = client[cfg.main_db]
    registry = db["docker_ip_registry"]

    if args.backfill_docker_ip:
        summary = docker_ip_allocator.backfill_top_level_docker_ip(
            db["machine_labs"], dry_run=not args.apply,
        )
        print(f"backfill candidates: {len(summary['candidates'])}, "
              f"backfilled: {summary['backfilled']}, "
              f"conflicting: {len(summary['conflicting'])}")
        for item in summary["candidates"]:
            print(f"  BACKFILL {item['instance']} docker_ip={item['docker_ip']}")
        for item in summary["conflicting"]:
            print(f"  CONFLICT {item['instance']} top-level={item['top_level']} "
                  f"credentials={item['credentials']}")
        if not args.apply:
            print("dry-run; pass --apply to write the top-level field")
        return 0

    _print_docker_ip_sources(docker_ip_allocator.docker_ip_sources(db["machine_labs"]))

    if args.apply:
        summary = docker_ip_allocator.seed_from_machine_labs(
            registry, db["machine_labs"], cfg.docker_ip,
        )
        print(f"seeded {summary['seeded']} claim(s), "
              f"skipped {summary['skipped']}")
        for conflict in summary["conflicts"]:
            print(f"  CONFLICT octet {conflict['octet']} {conflict['ip']}: "
                  f"held by {conflict['holder']}, duplicate {conflict['instance']}")
        return 0

    running = _running_ips(cfg.docker_network)
    report = docker_ip_allocator.reconcile(
        registry, db["machine_labs"], running_ips=running, prefix=cfg.docker_ip,
    )
    instances = client["tom_labs_instances_db"]["instances"]
    tunnel_prefix = ".".join(cfg.tunnel_cidr.split(".")[:2]) + "."
    report["orphan_host_routes"] = find_orphan_routes(
        parse_ip_routes(_host_routes()),
        labs=db["machine_labs"].find({}),
        instances=instances.find({}),
        challenges=db["challenge_instances"].find({}),
        registry=registry.find({"status": "claimed"}),
        running_ips=running,
        tunnel_prefix=tunnel_prefix,
    )
    _print_report(report)
    print("read-only; pass --apply to seed claims from machine_labs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
