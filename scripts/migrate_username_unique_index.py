#!/usr/bin/env python3
"""Read-only dry-run (default) / apply a case-insensitive unique index on users.username.

Users are identified case-insensitively (e.g. 'Fixtest' and 'fixtest' collide).
Without ``--apply`` this only reports current duplicates and the state of any
existing username index — no data is read into memory beyond one aggregation,
and nothing is written.

With ``--apply`` it refuses (exit 2) if any case-insensitive duplicate exists,
so no data is ever dropped or mutated. Only when the collection is clean does
it create a partial unique index ``username_ci_unique`` (collation strength 2,
locale en, strings only) so case-variant signups cannot collide.
"""
import argparse
import sys

from src.config import Config
from pymongo import MongoClient, ASCENDING

INDEX_NAME = "username_ci_unique"
PARTIAL_FILTER = {"username": {"$type": "string"}}


def find_duplicates(db):
    pipeline = [
        {"$match": {"username": {"$type": "string"}}},
        {"$group": {
            "_id": {"$toLower": "$username"},
            "count": {"$sum": 1},
            "users": {"$push": {"_id": "$_id", "username": "$username", "role": "$role"}},
        }},
        {"$match": {"count": {"$gt": 1}}},
        {"$sort": {"_id": 1}},
    ]
    return list(db.users.aggregate(pipeline, allowDiskUse=False))


def existing_index(db):
    for info in db.users.list_indexes():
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
    print(f"Case-insensitive duplicate username groups: {len(dup_docs)}")
    for g in dup_docs:
        print(f"  '{g['_id']}' -> {g['count']} users:")
        for u in g["users"]:
            print(f"    _id={u['_id']} username={u['username']!r} role={u.get('role')!r}")

    idx = existing_index(db)
    print(f"Existing index '{INDEX_NAME}': {idx if idx else 'absent'}")

    if not dup_docs and not idx and args.apply:
        db.users.create_index(
            [("username", ASCENDING)],
            unique=True,
            name=INDEX_NAME,
            collation={"locale": "en", "strength": 2},
            partialFilterExpression=PARTIAL_FILTER,
        )
        print(f"Created index '{INDEX_NAME}'.")
        return 0

    if not dup_docs and idx:
        print("Index already present; nothing to do.")
        return 0

    if dup_docs and args.apply:
        print("Refusing to create the unique index: duplicate usernames exist.")
        print("Resolve duplicates first (do not drop data), then re-run with --apply.")
        return 2

    if dup_docs and not args.apply:
        print("Re-run with --apply only after duplicates are resolved (apply will be refused).")
        return 0

    print("Nothing to apply (duplicates present). Use --apply once clean.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
