"""Uniqueness guarantees for tunnel IP allocation.

The allocator claims ``ip_registry`` rows with an atomic
``find_one_and_update``; a unique index on ``ip_addr`` is the safety net for
any future writer. ``machine_labs.internal_ip`` must also be unique so two
labs can never share a tunnel IP.

``plan()`` is read-only and is the default path (dry-run).
"""
import ipaddress


def _expected_numeric(ip):
    try:
        octets = [int(part) for part in str(ip).split(".")]
    except ValueError:
        return None
    if len(octets) != 4:
        return None
    return octets[2] * 256 + octets[3]


def _pick_keeper(rows, ip):
    expected = _expected_numeric(ip)
    for row in rows:
        if expected is not None and row.get("ip_numeric") == expected:
            return row
    for row in rows:
        if row.get("status") == "reserved":
            return row
    return rows[0]


def _duplicate_ips(db):
    groups = {}
    for row in db["ip_registry"].find(
        {}, {"ip_addr": 1, "ip_numeric": 1, "status": 1}
    ):
        ip = row.get("ip_addr")
        if ip:
            groups.setdefault(ip, []).append(row)

    duplicates = []
    for ip, rows in sorted(groups.items()):
        if len(rows) < 2:
            continue
        keeper = _pick_keeper(rows, ip)
        duplicates.append({
            "ip": ip,
            "keep_id": keeper["_id"],
            "delete_ids": [r["_id"] for r in rows if r["_id"] != keeper["_id"]],
        })
    return duplicates


def _duplicate_internal_ips(db):
    counts = {}
    for row in db["machine_labs"].find(
        {"internal_ip": {"$exists": True}}, {"internal_ip": 1}
    ):
        value = row.get("internal_ip")
        if isinstance(value, str) and value:
            counts[value] = counts.get(value, 0) + 1
    return sorted(ip for ip, count in counts.items() if count > 1)


def plan(db):
    duplicates = _duplicate_ips(db)
    return {
        "ip_duplicates": duplicates,
        "total_delete": sum(len(d["delete_ids"]) for d in duplicates),
        "internal_ip_duplicates": _duplicate_internal_ips(db),
        "existing_indexes": sorted(
            i["name"] for i in db["ip_registry"].list_indexes()
        ),
        "planned_indexes": [
            {"collection": "ip_registry", "name": "uniq_ip_addr",
             "keys": [("ip_addr", 1)], "unique": True},
            {"collection": "machine_labs", "name": "uniq_internal_ip",
             "keys": [("internal_ip", 1)], "unique": True,
             "partialFilterExpression": {"internal_ip": {"$type": "string"}}},
        ],
    }


def apply(db, planned):
    """Delete duplicate registry rows, then create the unique indexes."""
    if planned.get("internal_ip_duplicates"):
        raise RuntimeError("resolve machine_labs.internal_ip duplicates first")

    deleted = 0
    for dup in planned.get("ip_duplicates", []):
        if dup.get("delete_ids"):
            result = db["ip_registry"].delete_many(
                {"_id": {"$in": dup["delete_ids"]}}
            )
            deleted += result.deleted_count

    db["ip_registry"].create_index("ip_addr", unique=True, name="uniq_ip_addr")
    db["machine_labs"].create_index(
        "internal_ip", unique=True, name="uniq_internal_ip",
        partialFilterExpression={"internal_ip": {"$type": "string"}},
    )
    return deleted
