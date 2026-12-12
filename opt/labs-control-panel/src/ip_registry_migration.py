"""Uniqueness + repair planning for tunnel and Docker IP allocation.

Dry-run by default. ``apply_repair`` rewrites addresses from the stored
numeric value and never deletes; deletion is a separate, explicitly requested
mode (``apply_delete``) guarded by the CLI's ``--allow-delete`` flag.
"""
import ipaddress
import time


def _numeric_to_ip(numeric, cidr):
    if numeric is None:
        return None
    try:
        network = ipaddress.ip_network(str(cidr), strict=False)
        return str(network.network_address + int(numeric))
    except (TypeError, ValueError, ipaddress.AddressValueError):
        return None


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


def _references(db, instances_db, ip):
    refs = {
        "machine_labs": db["machine_labs"].count_documents(
            {"$or": [
                {"internal_ip": ip},
                {"credentials.tunnel_ip": ip},
                {"docker_ip": ip},
            ]}
        )
    }
    if instances_db is not None:
        refs["instances"] = instances_db["instances"].count_documents(
            {"$or": [
                {"internal_ip": ip},
                {"tunnel_ip": ip},
                {"docker_ip": ip},
            ]}
        )
    return refs


def _ip_duplicates(db, instances_db, cidr):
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
        extras = [r for r in rows if r["_id"] != keeper["_id"]]
        references = _references(db, instances_db, ip)
        repairs = []
        for row in extras:
            target = _numeric_to_ip(row.get("ip_numeric"), cidr)
            in_use = bool(target) and db["ip_registry"].count_documents(
                {"ip_addr": target, "_id": {"$ne": row["_id"]}}
            ) > 0
            repairs.append({
                "id": row["_id"],
                "ip_numeric": row.get("ip_numeric"),
                "to": target,
                "target_in_use": in_use,
                "references": references,
            })
        duplicates.append({
            "ip": ip,
            "keep_id": keeper["_id"],
            "delete_ids": [r["_id"] for r in extras],
            "references": references,
            "repairs": repairs,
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


def _docker_groups(db, prefix):
    groups = {}
    for row in db["machine_labs"].find(
        {"docker_ip": {"$type": "string"}},
        {"docker_ip": 1, "status": 1, "instance_hash": 1, "username": 1},
    ):
        ip = row.get("docker_ip")
        if not ip or (prefix and not str(ip).startswith(prefix)):
            continue
        groups.setdefault(ip, []).append(row)
    return groups


def _duplicate_docker_ips(db, prefix):
    duplicates = []
    for ip, rows in sorted(_docker_groups(db, prefix).items()):
        if len(rows) < 2:
            continue
        rows.sort(key=lambda r: (r.get("status") != "running", str(r.get("_id"))))
        duplicates.append({
            "ip": ip,
            "keep_id": rows[0]["_id"],
            "duplicate_ids": [r["_id"] for r in rows[1:]],
            "instance_hashes": [r.get("instance_hash") for r in rows[1:]],
        })
    return duplicates


def _plan_docker_repairs(db, duplicates, prefix):
    if not prefix or not duplicates:
        return []
    used = {1, 2}
    for row in db["machine_labs"].find(
        {"docker_ip": {"$type": "string"}}, {"docker_ip": 1}
    ):
        ip = row.get("docker_ip")
        if ip and str(ip).startswith(prefix):
            try:
                used.add(int(str(ip)[len(prefix):]))
            except ValueError:
                pass
    for row in db["docker_ip_registry"].find(
        {"status": {"$in": ["claimed", "reserved"]}}, {"octet": 1}
    ):
        if row.get("octet") is not None:
            try:
                used.add(int(row["octet"]))
            except (TypeError, ValueError):
                pass

    repairs = []
    nxt = 3
    for dup in duplicates:
        for oid in dup["duplicate_ids"]:
            while nxt in used:
                nxt += 1
            if nxt > 254:
                repairs.append({"id": oid, "to": None})
                continue
            repairs.append({
                "id": oid,
                "to": f"{prefix}{nxt}",
                "keep_id": dup.get("keep_id"),
                "ip": dup.get("ip"),
            })
            used.add(nxt)
            nxt += 1
    return repairs


def plan(db, instances_db=None, cidr="172.31.0.0/16", docker_prefix=""):
    duplicates = _ip_duplicates(db, instances_db, cidr)
    docker_duplicates = _duplicate_docker_ips(db, docker_prefix)
    return {
        "ip_duplicates": duplicates,
        "total_delete": sum(len(d["delete_ids"]) for d in duplicates),
        "internal_ip_duplicates": _duplicate_internal_ips(db),
        "docker_ip_duplicates": docker_duplicates,
        "docker_repairs": _plan_docker_repairs(db, docker_duplicates, docker_prefix),
        "existing_indexes": sorted(
            i["name"] for i in db["ip_registry"].list_indexes()
        ),
        "planned_indexes": [
            {"collection": "ip_registry", "name": "uniq_ip_addr",
             "keys": [("ip_addr", 1)], "unique": True},
            {"collection": "machine_labs", "name": "uniq_internal_ip",
             "keys": [("internal_ip", 1)], "unique": True,
             "partialFilterExpression": {"internal_ip": {"$type": "string"}}},
            {"collection": "machine_labs", "name": "uniq_docker_ip",
             "keys": [("docker_ip", 1)], "unique": True,
             "partialFilterExpression": {"docker_ip": {"$type": "string"}}},
        ],
    }


def apply_repair(db, planned, docker_network_in_use=None):
    """Rewrite addresses from their numeric value; never deletes.

    Every target is re-checked against live state at apply time so a plan that
    has gone stale (another deploy won the address) can never double-assign.
    ``docker_network_in_use(ip)`` must inspect the live Docker network.
    """
    repaired = 0
    skipped = []
    for dup in planned.get("ip_duplicates", []):
        for rep in dup.get("repairs", []):
            if not rep.get("to"):
                skipped.append((dup["ip"], rep["id"], "no ip_numeric"))
                continue
            in_use = db["ip_registry"].count_documents(
                {"ip_addr": rep["to"], "_id": {"$ne": rep["id"]}}
            ) > 0
            if in_use:
                skipped.append((dup["ip"], rep["id"], f"target {rep['to']} in use"))
                continue
            result = db["ip_registry"].update_one(
                {"_id": rep["id"]}, {"$set": {"ip_addr": rep["to"]}}
            )
            repaired += result.modified_count

    for rep in planned.get("docker_repairs", []):
        if not rep.get("to"):
            skipped.append(("docker_ip", rep["id"], "no free octet"))
            continue
        lab_has_ip = db["machine_labs"].count_documents(
            {"docker_ip": rep["to"], "_id": {"$ne": rep["id"]}}
        ) > 0
        if lab_has_ip:
            skipped.append(("docker_ip", rep["id"], f"target {rep['to']} already in machine_labs"))
            continue
        if docker_network_in_use is not None and docker_network_in_use(rep["to"]):
            skipped.append(("docker_ip", rep["id"], f"target {rep['to']} in use on Docker network"))
            continue
        doc = db["machine_labs"].find_one(
            {"_id": rep["id"]},
            {"instance_hash": 1, "username": 1, "docker_ip": 1},
        ) or {}
        db["machine_labs"].update_one(
            {"_id": rep["id"]},
            {"$set": {"docker_ip": rep["to"], "credentials.docker_ip": rep["to"]}},
        )
        try:
            octet = int(str(rep["to"]).rsplit(".", 1)[1])
        except (ValueError, IndexError):
            octet = None
        if octet is not None:
            db["docker_ip_registry"].update_one(
                {"octet": octet},
                {"$set": {
                    "ip": rep["to"],
                    "status": "claimed",
                    "instance_hash": doc.get("instance_hash", ""),
                    "user": doc.get("username", ""),
                    "claimed_at": time.time(),
                }},
                upsert=True,
            )
        keep_id = rep.get("keep_id")
        old_ip = rep.get("ip")
        if keep_id and old_ip and old_ip != rep["to"] and doc.get("docker_ip") == old_ip:
            keep = db["machine_labs"].find_one(
                {"_id": keep_id}, {"instance_hash": 1, "username": 1}
            )
            try:
                old_octet = int(str(old_ip).rsplit(".", 1)[1])
            except (ValueError, IndexError):
                old_octet = None
            if keep and old_octet is not None:
                db["docker_ip_registry"].update_one(
                    {"octet": old_octet},
                    {"$set": {
                        "ip": old_ip,
                        "status": "claimed",
                        "instance_hash": keep.get("instance_hash", ""),
                        "user": keep.get("username", ""),
                        "claimed_at": time.time(),
                    }},
                    upsert=True,
                )
        repaired += 1
    return repaired, skipped


def apply_delete(db, planned):
    """Delete duplicate ip_registry rows (explicit --allow-delete only)."""
    deleted = 0
    for dup in planned.get("ip_duplicates", []):
        if dup.get("delete_ids"):
            result = db["ip_registry"].delete_many(
                {"_id": {"$in": dup["delete_ids"]}}
            )
            deleted += result.deleted_count
    return deleted


def _ip_addr_duplicate_count(db):
    seen = set()
    duplicates = 0
    for row in db["ip_registry"].find({}, {"ip_addr": 1}):
        ip = row.get("ip_addr")
        if not ip:
            continue
        if ip in seen:
            duplicates += 1
        else:
            seen.add(ip)
    return duplicates


def create_indexes(db, docker_prefix=""):
    """Create indexes that are currently satisfiable; report the rest."""
    residual = {}

    if _ip_addr_duplicate_count(db):
        residual["ip_addr"] = "duplicates remain"
    else:
        db["ip_registry"].create_index(
            "ip_addr", unique=True, name="uniq_ip_addr"
        )

    if _duplicate_internal_ips(db):
        residual["internal_ip"] = "duplicates remain"
    else:
        db["machine_labs"].create_index(
            "internal_ip", unique=True, name="uniq_internal_ip",
            partialFilterExpression={"internal_ip": {"$type": "string"}},
        )

    if _duplicate_docker_ips(db, docker_prefix):
        residual["docker_ip"] = "duplicates remain"
    else:
        db["machine_labs"].create_index(
            "docker_ip", unique=True, name="uniq_docker_ip",
            partialFilterExpression={"docker_ip": {"$type": "string"}},
        )

    return residual
