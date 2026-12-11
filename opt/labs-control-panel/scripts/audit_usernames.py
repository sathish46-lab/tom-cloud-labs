#!/usr/bin/env python3
"""
audit_usernames.py — READ-ONLY identity/username audit.

Section A — suspect usernames. Flags a user when its `username` is:
  * purely numeric (e.g. "1001"), or
  * equal to ANOTHER user's `user_id` (as a string), or
  * equal to ANOTHER user's `email`.

Section B — duplicate identity keys (two accounts that would be treated as the
same owner, or that collide at registration):
  * duplicate `user_id`
  * duplicate `email` (case-folded)
  * duplicate `username`

Section C — unique indexes on `users`: prints every index and states whether a
unique index exists on `user_id` and on `email`.

It never writes. Connection is taken from Config (env/config), which is never
printed. Run on the server (inside the Dev_lab container):
  PYTHONPATH=/opt/labs-control-panel python3 /opt/labs-control-panel/scripts/audit_usernames.py
"""

import sys

sys.path.insert(0, "/opt/labs-control-panel")

from src.config import Config


def _summary(u):
    return {"user_id": u.get("user_id"), "username": u.get("username"), "email": u.get("email")}


def find_suspects(users):
    """Return [(username, email, user_id, reasons)] for suspect accounts.

    Pure function: given the `users` documents, no I/O.
    """
    by_id = {}
    by_email = {}
    for u in users:
        uid = u.get("user_id")
        if uid is not None:
            by_id.setdefault(str(uid), []).append(u)
        email = u.get("email")
        if email:
            by_email.setdefault(str(email), []).append(u)

    suspects = []
    for u in users:
        username = u.get("username")
        if username is None:
            continue
        name = str(username)
        reasons = []
        if name.isdigit():
            reasons.append("numeric username")
        for other in by_id.get(name, []):
            if other is not u:
                reasons.append(f"collides with another user_id={name}")
                break
        for other in by_email.get(name, []):
            if other is not u:
                reasons.append(f"collides with another email={name}")
                break
        if reasons:
            suspects.append((name, u.get("email"), u.get("user_id"), "; ".join(reasons)))
    return suspects


def _group_duplicates(users, keyfn):
    groups = {}
    for u in users:
        key = keyfn(u)
        if key is None:
            continue
        groups.setdefault(key, []).append(u)
    return {key: members for key, members in groups.items() if len(members) > 1}


def find_duplicates(users):
    """Return {field: {normalized_value: [member_summary, ...]}} for duplicates.

    Pure function: given the `users` documents, no I/O.
    """
    return {
        "user_id": _group_duplicates(
            users, lambda u: None if u.get("user_id") is None else str(u["user_id"])
        ),
        "email": _group_duplicates(
            users,
            lambda u: (str(u["email"]).strip().lower() if u.get("email") else None),
        ),
        "username": _group_duplicates(
            users, lambda u: None if u.get("username") is None else str(u["username"])
        ),
    }


def unique_index_field(index_info, field):
    """Return the index name that uniquely constrains `field`, else None."""
    for name, spec in (index_info or {}).items():
        keys = spec.get("key") or []
        fields = [k[0] if isinstance(k, (list, tuple)) else k for k in keys]
        if field in fields and spec.get("unique"):
            return name
    return None


def main():
    cfg = Config()
    try:
        import pymongo

        db = pymongo.MongoClient(cfg.mongo_uri, serverSelectionTimeoutMS=6000)[cfg.main_db]
        users = list(db.users.find({}, {"user_id": 1, "username": 1, "email": 1}))
    except Exception as exc:  # read-only diagnostic: report, do not raise
        print(f"ERROR: cannot read users: {exc}")
        return 2

    suspects = find_suspects(users)
    print(f"Scanned {len(users)} users. Suspect usernames: {len(suspects)}")
    for name, email, uid, why in suspects:
        print(f"  username={name!r} email={email!r} user_id={uid!r} -> {why}")

    dups = find_duplicates(users)
    label = {"user_id": "user_id", "email": "email (case-folded)", "username": "username"}
    for field in ("user_id", "email", "username"):
        groups = dups[field]
        print(f"Duplicate {label[field]}: {len(groups)}")
        for value, members in groups.items():
            print(f"  {value!r} x{len(members)}:")
            for m in members:
                print(f"    {_summary(m)}")

    try:
        info = db.users.index_information()
    except Exception as exc:  # index listing can be restricted
        print(f"users indexes: unavailable ({exc})")
        return 0

    print("users indexes:")
    for name, spec in info.items():
        print(f"  {name}: key={spec.get('key')} unique={bool(spec.get('unique'))}")

    for field in ("user_id", "email"):
        hit = unique_index_field(info, field)
        print(f"unique index on {field}: {'YES (' + hit + ')' if hit else 'NO'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
