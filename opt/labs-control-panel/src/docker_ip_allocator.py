"""Atomic Docker-IP claims, independent of the tunnel octet.

The claim is a single ``find_one_and_update`` on ``docker_ip_registry`` so two
concurrent deploys can never win the same address. If the pool is empty the
caller gets ``None`` and must fail the deploy loudly.
"""
import time

from src.ip_allocator import parse_network_containers


def seed_pool(collection, prefix, low=3, high=254):
    have = {row.get("octet") for row in collection.find({}, {"octet": 1})}
    missing = [
        {"octet": octet, "ip": f"{prefix}{octet}", "status": "available"}
        for octet in range(low, high + 1)
        if octet not in have
    ]
    if missing:
        try:
            collection.insert_many(missing, ordered=False)
        except Exception:
            pass


def claim(collection, prefix, instance_id, username, prev_ip="",
          network_text="", low=3, high=254, attempts=5):
    if not prefix:
        return None
    collection.create_index("octet", unique=True, background=True)
    seed_pool(collection, prefix, low, high)

    used = {octet for _name, octet in parse_network_containers(network_text)}

    prev = str(prev_ip or "")
    if prev.startswith(prefix):
        try:
            prev_octet = int(prev[len(prefix):])
        except ValueError:
            prev_octet = None
        if prev_octet is not None:
            row = collection.find_one_and_update(
                {
                    "ip": prev,
                    "octet": prev_octet,
                    "$or": [
                        {"status": {"$in": ["available", "reserved"]}},
                        {"status": "claimed", "instance_hash": instance_id},
                    ],
                },
                {"$set": {
                    "status": "claimed",
                    "instance_hash": instance_id,
                    "user": username,
                    "claimed_at": time.time(),
                }},
                return_document=True,
            )
            if row is not None:
                return row.get("ip") or prev

    for _attempt in range(attempts):
        row = collection.find_one_and_update(
            {"status": "available", "octet": {"$nin": sorted(used)}},
            {"$set": {
                "status": "claimed",
                "instance_hash": instance_id,
                "user": username,
                "claimed_at": time.time(),
            }},
            sort=[("octet", 1)],
            return_document=True,
        )
        if row is not None:
            return row.get("ip")
        # Another deploy may have topped the pool up after our seed; retry.
        seed_pool(collection, prefix, low, high)
    return None
