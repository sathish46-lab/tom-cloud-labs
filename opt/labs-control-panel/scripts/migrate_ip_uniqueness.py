#!/usr/bin/env python3
"""Dry-run (default) IP uniqueness migration.

    python3 scripts/migrate_ip_uniqueness.py
    python3 scripts/migrate_ip_uniqueness.py --apply --repair
    python3 scripts/migrate_ip_uniqueness.py --apply --allow-delete

``--repair`` (preferred) rewrites duplicate ``ip_addr`` values from their
``ip_numeric`` and never deletes. ``--allow-delete`` removes the extra rows and
prints a warning. Both require ``--apply``; running with neither is read-only.
"""
import argparse
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

import pymongo

from src import ip_registry_migration
from src.config import Config


def _print_plan(result):
    print(f"duplicate ip_addr groups: {len(result['ip_duplicates'])}")
    for dup in result["ip_duplicates"]:
        refs = dup["references"]
        print(f"  {dup['ip']}: keep {dup['keep_id']} "
              f"delete {len(dup['delete_ids'])} refs={refs}")
        for rep in dup["repairs"]:
            state = "target-in-use" if rep["target_in_use"] else "repairable"
            print(f"    repair {rep['id']} numeric={rep['ip_numeric']} "
                  f"-> {rep['to']} ({state})")
    print(f"rows deletable: {result['total_delete']}")
    print("duplicate internal_ip values: "
          f"{result['internal_ip_duplicates'] or 'none'}")
    print(f"duplicate docker_ip groups: {len(result['docker_ip_duplicates'])}")
    for dup in result["docker_ip_duplicates"]:
        print(f"  {dup['ip']}: keep {dup['keep_id']} "
              f"reassign {len(dup['duplicate_ids'])}")
    for rep in result["docker_repairs"]:
        print(f"    docker repair {rep['id']} -> {rep['to']}")
    print(f"existing ip_registry indexes: {result['existing_indexes']}")
    for index in result["planned_indexes"]:
        print(f"plan: {index['collection']}.{index['name']} "
              f"{index['keys']} unique={index['unique']}")


def _docker_network_in_use(network, ip):
    """Read-only live check: is `ip` already an endpoint on `network`?"""
    try:
        out = subprocess.run(
            ["docker", "network", "inspect", network, "--format",
             "{{range .Containers}}{{.IPv4Address}} {{end}}"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception:
        return False
    return f"{ip}/" in out.stdout


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--repair", action="store_true",
                        help="rewrite duplicate ip_addr from ip_numeric")
    parser.add_argument("--allow-delete", action="store_true",
                        help="delete duplicate ip_registry rows")
    args = parser.parse_args()

    cfg = Config()
    client = pymongo.MongoClient(cfg.mongo_uri, serverSelectionTimeoutMS=3000)
    db = client[cfg.main_db]
    instances_db = client["tom_labs_instances_db"]

    result = ip_registry_migration.plan(
        db, instances_db=instances_db,
        cidr=cfg.tunnel_cidr, docker_prefix=cfg.docker_ip,
    )
    _print_plan(result)

    if not args.apply:
        print("dry-run only; pass --apply with --repair or --allow-delete")
        return 0
    if args.repair and args.allow_delete:
        print("choose exactly one mode: --repair or --allow-delete")
        return 2
    if not args.repair and not args.allow_delete:
        print("--apply requires --repair (preferred) or --allow-delete")
        return 2

    if args.repair:
        repaired, skipped = ip_registry_migration.apply_repair(
            db, result,
            docker_network_in_use=lambda ip: _docker_network_in_use(cfg.docker_network, ip),
        )
        print(f"repaired {repaired} row(s) without deleting")
        for item in skipped:
            print(f"  skipped {item}")
    else:
        print("WARNING: --allow-delete removes duplicate ip_registry rows; "
              "prefer --repair")
        deleted = ip_registry_migration.apply_delete(db, result)
        print(f"deleted {deleted} duplicate row(s)")

    residual = ip_registry_migration.create_indexes(db, cfg.docker_ip)
    if residual:
        print(f"indexes NOT created (resolve first): {residual}")
        return 1
    print("unique indexes created")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
