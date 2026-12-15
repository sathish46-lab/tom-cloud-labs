"""Atomic Docker-IP claims, independent of the tunnel octet.

The claim is a single ``find_one_and_update`` on ``docker_ip_registry`` so two
concurrent deploys can never win the same address. If the pool is empty the
caller gets ``None`` and must fail the deploy loudly.
"""
import time

from src.ip_allocator import parse_network_containers


class RegistryNotSeeded(RuntimeError):
    """The registry is empty even though labs already hold Docker IPs."""


def require_seeded(collection, machine_labs):
    """Refuse to allocate into an empty registry when claims already exist.

    An empty registry is only safe on a truly fresh install. If machine_labs
    already has docker_ip values, allocating from scratch would hand out an
    address another lab owns; seed the registry first.
    """
    if collection.count_documents({}) != 0:
        return
    if machine_labs.find_one({"docker_ip": {"$type": "string"}}, {"_id": 1}):
        raise RegistryNotSeeded(
            "docker_ip_registry is empty while machine_labs already has "
            "docker_ip values; run scripts/reconcile_docker_ips.py --apply "
            "before deploying"
        )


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


def release(collection, instance_id, ip=""):
    """Return a claimed address to the pool (idempotent)."""
    if not instance_id and not ip:
        return 0
    query = {"status": "claimed"}
    if instance_id:
        query["instance_hash"] = instance_id
    if ip:
        query["ip"] = ip
    result = collection.update_many(
        query,
        {"$set": {
            "status": "available",
            "instance_hash": "",
            "user": "",
            "claimed_at": 0,
        }},
    )
    return result.modified_count


def seed_from_machine_labs(collection, machine_labs, prefix,
                           low=3, high=254):
    """Mark registry rows claimed by every lab that already has docker_ip.

    Returns ``{"seeded", "skipped", "conflicts"}``. A conflict is two labs
    holding the same address; the first one keeps the claim and the duplicate
    is reported (never silently overwritten). The caller decides what to do.
    """
    summary = {"seeded": 0, "skipped": 0, "conflicts": []}
    if not prefix:
        return summary
    seed_pool(collection, prefix, low, high)
    for lab in machine_labs.find(
        {"docker_ip": {"$type": "string"}},
        {"docker_ip": 1, "instance_hash": 1, "username": 1},
    ):
        ip = lab.get("docker_ip") or ""
        if not ip.startswith(prefix):
            summary["skipped"] += 1
            continue
        try:
            octet = int(ip[len(prefix):])
        except ValueError:
            summary["skipped"] += 1
            continue
        if not low <= octet <= high:
            summary["skipped"] += 1
            continue
        instance = lab.get("instance_hash") or ""
        existing = collection.find_one({"octet": octet})
        holder = (existing or {}).get("instance_hash") or ""
        if existing and existing.get("status") == "claimed" and holder and holder != instance:
            summary["conflicts"].append({
                "octet": octet, "ip": ip,
                "holder": holder, "instance": instance,
            })
            continue
        collection.update_one(
            {"octet": octet},
            {"$set": {
                "ip": ip,
                "status": "claimed",
                "instance_hash": instance,
                "user": lab.get("username", ""),
                "claimed_at": time.time(),
            }},
            upsert=True,
        )
        summary["seeded"] += 1
    return summary


def reconcile(collection, machine_labs, running_ips=None, prefix="",
              low=3, high=254):
    """Read-only comparison of registry, machine_labs and running containers."""
    running = set(running_ips or [])
    registry = {}
    for row in collection.find({}):
        if row.get("octet") is not None:
            registry[row["octet"]] = row

    labs_by_octet = {}
    for lab in machine_labs.find(
        {"docker_ip": {"$type": "string"}},
        {"docker_ip": 1, "instance_hash": 1, "username": 1, "status": 1},
    ):
        ip = lab.get("docker_ip") or ""
        if prefix and not ip.startswith(prefix):
            continue
        try:
            octet = int(ip[len(prefix):])
        except ValueError:
            continue
        if not low <= octet <= high:
            continue
        labs_by_octet.setdefault(octet, []).append(lab)

    duplicate_labs = [
        {"octet": octet, "ip": rows[0].get("docker_ip"),
         "instances": [r.get("instance_hash") for r in rows]}
        for octet, rows in labs_by_octet.items() if len(rows) > 1
    ]

    labs_missing_claim = []
    claims_without_lab = []
    ip_drift = []
    for octet, rows in labs_by_octet.items():
        row = registry.get(octet) or {}
        for lab in rows:
            if row.get("status") != "claimed" or row.get("instance_hash") != lab.get("instance_hash"):
                labs_missing_claim.append({
                    "octet": octet, "instance": lab.get("instance_hash"),
                    "docker_ip": lab.get("docker_ip"),
                    "registry_status": row.get("status"),
                    "registry_instance": row.get("instance_hash"),
                })
            elif row.get("ip") and row.get("ip") != lab.get("docker_ip"):
                ip_drift.append({
                    "octet": octet, "instance": lab.get("instance_hash"),
                    "machine_labs": lab.get("docker_ip"), "registry": row.get("ip"),
                })

    for octet, row in registry.items():
        if row.get("status") != "claimed":
            continue
        if octet not in labs_by_octet:
            claims_without_lab.append({
                "octet": octet, "ip": row.get("ip"),
                "instance": row.get("instance_hash"),
            })
        elif not any(
            lab.get("instance_hash") == row.get("instance_hash")
            for lab in labs_by_octet[octet]
        ):
            claims_without_lab.append({
                "octet": octet, "ip": row.get("ip"),
                "instance": row.get("instance_hash"),
            })

    claimed_ips = {
        row.get("ip") for row in registry.values()
        if row.get("status") == "claimed" and row.get("ip")
    }
    claims_not_running = sorted(
        ip for ip in claimed_ips if running and ip not in running
    )
    running_unclaimed = sorted(
        ip for ip in running
        if ip.startswith(prefix) and ip not in claimed_ips
    )
    return {
        "labs_missing_claim": labs_missing_claim,
        "claims_without_lab": claims_without_lab,
        "duplicate_labs": duplicate_labs,
        "ip_drift": ip_drift,
        "claims_not_running": claims_not_running,
        "running_unclaimed": running_unclaimed,
    }


def docker_ip_sources(machine_labs):
    """Count where each lab keeps its Docker IP (top-level vs credentials)."""
    summary = {
        "top_level": 0,
        "credentials_only": 0,
        "missing": 0,
        "conflicting": 0,
        "credentials_only_labs": [],
        "missing_labs": [],
        "conflicting_labs": [],
    }
    for lab in machine_labs.find({}, {
        "instance_hash": 1, "internal_ip": 1, "docker_ip": 1,
        "credentials.tunnel_ip": 1, "credentials.docker_ip": 1,
    }):
        creds = lab.get("credentials") or {}
        tunnel = lab.get("internal_ip") or creds.get("tunnel_ip")
        if not tunnel:
            continue
        top = lab.get("docker_ip")
        top = top if isinstance(top, str) and top else ""
        cred = creds.get("docker_ip")
        cred = cred if isinstance(cred, str) and cred else ""
        if top:
            summary["top_level"] += 1
            if cred and cred != top:
                summary["conflicting"] += 1
                summary["conflicting_labs"].append({
                    "instance": lab.get("instance_hash"),
                    "tunnel": tunnel, "top_level": top, "credentials": cred,
                })
        elif cred:
            summary["credentials_only"] += 1
            summary["credentials_only_labs"].append({
                "instance": lab.get("instance_hash"),
                "tunnel": tunnel, "docker_ip": cred,
            })
        else:
            summary["missing"] += 1
            summary["missing_labs"].append({
                "instance": lab.get("instance_hash"), "tunnel": tunnel,
            })
    return summary


def backfill_top_level_docker_ip(machine_labs, dry_run=True):
    """Copy credentials.docker_ip to the top-level field when it is absent.

    Never overwrites an existing top-level value and never deletes anything.
    """
    summary = {"candidates": [], "backfilled": 0, "conflicting": []}
    for lab in machine_labs.find(
        {"credentials.docker_ip": {"$type": "string"}},
        {"instance_hash": 1, "docker_ip": 1, "credentials.docker_ip": 1},
    ):
        cred = (lab.get("credentials") or {}).get("docker_ip") or ""
        if not cred:
            continue
        top = lab.get("docker_ip")
        if isinstance(top, str) and top:
            if top != cred:
                summary["conflicting"].append({
                    "instance": lab.get("instance_hash"),
                    "top_level": top, "credentials": cred,
                })
            continue
        summary["candidates"].append({
            "instance": lab.get("instance_hash"), "docker_ip": cred,
        })
        if not dry_run:
            result = machine_labs.update_one(
                {
                    "_id": lab["_id"],
                    "$or": [
                        {"docker_ip": {"$exists": False}},
                        {"docker_ip": ""},
                        {"docker_ip": None},
                    ],
                },
                {"$set": {"docker_ip": cred}},
            )
            summary["backfilled"] += result.modified_count
    return summary


def claim(collection, prefix, instance_id, username, prev_ip="",
          network_text="", low=3, high=254, attempts=5):
    if not prefix:
        return None
    collection.create_index("octet", unique=True, background=True)
    seed_pool(collection, prefix, low, high)

    entries = parse_network_containers(network_text)
    used = {octet for _name, octet in entries}
    owners = {octet: name for name, octet in entries}

    prev = str(prev_ip or "")
    if prev.startswith(prefix):
        try:
            prev_octet = int(prev[len(prefix):])
        except ValueError:
            prev_octet = None
        # Never reuse an address a different live container currently holds;
        # fall through to a fresh, collision-free allocation instead.
        if prev_octet is not None and prev_octet in used and owners.get(prev_octet) != instance_id:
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
