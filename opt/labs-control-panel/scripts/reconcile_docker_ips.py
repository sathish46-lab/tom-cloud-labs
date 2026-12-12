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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true",
                        help="seed claims from machine_labs (writes registry)")
    args = parser.parse_args()

    cfg = Config()
    client = pymongo.MongoClient(cfg.mongo_uri, serverSelectionTimeoutMS=3000)
    db = client[cfg.main_db]
    registry = db["docker_ip_registry"]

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

    report = docker_ip_allocator.reconcile(
        registry, db["machine_labs"], running_ips=_running_ips(cfg.docker_network),
        prefix=cfg.docker_ip,
    )
    _print_report(report)
    print("read-only; pass --apply to seed claims from machine_labs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
