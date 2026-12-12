#!/usr/bin/env python3
"""Dry-run (default) or --apply the IP uniqueness migration.

    python3 scripts/migrate_ip_uniqueness.py            # report only
    python3 scripts/migrate_ip_uniqueness.py --apply    # delete extras + index
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

import pymongo

from src import ip_registry_migration
from src.config import Config


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    cfg = Config()
    db = pymongo.MongoClient(
        cfg.mongo_uri, serverSelectionTimeoutMS=3000
    )[cfg.main_db]

    result = ip_registry_migration.plan(db)

    print(f"duplicate ip_addr groups: {len(result['ip_duplicates'])}")
    for dup in result["ip_duplicates"]:
        print(f"  {dup['ip']}: keep {dup['keep_id']} "
              f"delete {len(dup['delete_ids'])}")
    print(f"rows to delete: {result['total_delete']}")
    print("duplicate internal_ip values: "
          f"{result['internal_ip_duplicates'] or 'none'}")
    print(f"existing ip_registry indexes: {result['existing_indexes']}")
    for index in result["planned_indexes"]:
        print(f"plan: {index['collection']}.{index['name']} "
              f"{index['keys']} unique={index['unique']}")

    if not args.apply:
        print("dry-run only; pass --apply to delete extras and create indexes")
        return 0

    if result["internal_ip_duplicates"]:
        print("refusing to apply: resolve internal_ip duplicates first")
        return 1

    deleted = ip_registry_migration.apply(db, result)
    print(f"deleted {deleted} duplicate rows; unique indexes created")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
