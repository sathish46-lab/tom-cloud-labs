#!/usr/bin/env python3
"""Read-only dry-run (default) / apply a unique index on domains.domain.

A domain can exist only once in db.domains, across all users. Without
``--apply`` this only reports current duplicate domains and the state of any
existing unique index — no data is read into memory beyond one aggregation,
and nothing is written or deleted.

With ``--apply`` it refuses (exit 2) if any duplicate domain exists, so no
data is ever dropped or mutated. Only when the collection is clean does it
create the unique index ``domains.domain_unique``.
"""
import argparse
import sys

from src.config import Config
from pymongo import MongoClient, ASCENDING

INDEX_NAME = "domains.domain_unique"


def find_duplicates(db):
    pipeline = [
        {"$group": {
            "_id": "$domain",
            "count": {"$sum": 1},
            "docs": {"$push": {
                "_id": "$_id", "domain": "$domain",
                "user_id": "$user_id", "zone": "$zone",
            }},
        }},
        {"$match": {"count": {"$gt": 1}}},
        {"$sort": {"_id": 1}},
    ]
    return list(db.domains.aggregate(pipeline, allowDiskUse=False))


def existing_index(db):
    for info in db.domains.list_indexes():
        if info.get("name") == INDEX_NAME:
            return info
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true",
                    help="Create the index (refuses if duplicates exist).")
    args = ap.parse_args()

    cfg = Config()
    db = MongoClient(cfg.mongo_uri, serverSelectionTimeoutMS=4000)[cfg.main_db]

    dup_docs = find_duplicates(db)
    print(f"DB: {cfg.main_db}")
    print(f"Duplicate domain groups: {len(dup_docs)}")
    for g in dup_docs:
        print(f"  '{g['_id']}' -> {g['count']} docs:")
        for d in g["docs"]:
            print(f"    _id={d['_id']} domain={d['domain']!r} "
                  f"user_id={d.get('user_id')!r} zone={d.get('zone')!r}")

    idx = existing_index(db)
    print(f"Existing index '{INDEX_NAME}': {idx if idx else 'absent'}")

    if not dup_docs and not idx and args.apply:
        db.domains.create_index(
            [("domain", ASCENDING)],
            unique=True,
            name=INDEX_NAME,
        )
        print(f"Created index '{INDEX_NAME}'.")
        return 0

    if not dup_docs and idx:
        print("Index already present; nothing to do.")
        return 0

    if dup_docs and args.apply:
        print("Refusing to create the unique index: duplicate domains exist.")
        print("Resolve duplicates first (do not drop data), then re-run with --apply.")
        return 2

    if dup_docs and not args.apply:
        print("Re-run with --apply only after duplicates are resolved (apply will be refused).")
        return 0

    # No duplicates, no index, dry run.
    print("No duplicate domains; unique index absent. Re-run with --apply to create it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
