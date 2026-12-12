# Rollout — FIX 2 (IP allocation: tunnel + Docker)

## Rollout ordering (must be respected)

The `docker_ip_registry` is authoritative for new deploys; a lab's top-level
`machine_labs.docker_ip` is only a record of its existing claim. Run the
read-only commands in this order, then apply before deploying any lab:

```
# 1. Inspect: claims, drift, orphan host routes, and where docker_ip is stored
docker exec -w /opt/labs-control-panel Dev_lab \
  python3 scripts/reconcile_docker_ips.py

# 2. Seed registry claims from existing labs (writes claims only)
docker exec -w /opt/labs-control-panel Dev_lab \
  python3 scripts/reconcile_docker_ips.py --apply

# 3. Dry-run the credentials-only -> top-level backfill (no writes)
docker exec -w /opt/labs-control-panel Dev_lab \
  python3 scripts/reconcile_docker_ips.py --backfill-docker-ip

# 4. Apply the backfill (never deletes, never overwrites a top-level value)
docker exec -w /opt/labs-control-panel Dev_lab \
  python3 scripts/reconcile_docker_ips.py --backfill-docker-ip --apply
```

Deploys now fail loudly if `docker_ip_registry` is empty while
`machine_labs` already contains `docker_ip` values; seed the registry with
step 2 first. `init-services.sh` rebuilds host routes from the same stored
field (with `credentials.docker_ip` as a fallback) and logs a count/warning
for every lab that has no Docker IP.

## Phase 1 (committed)

- **No more guessed tunnel IPs.** `lab.py` (`_deploy`) refuses to deploy when
  `ip_registry` is unavailable instead of falling back to
  `md5(instance_id) % 200 + 21`.
- **CIDR guard.** Reused or freshly claimed IPs must be inside
  `Config.tunnel_cidr`.
- **Docker IP is decoupled from the tunnel octet** (legacy `Lab.py` too).
- **Uniqueness migration (dry-run by default).**

## Phase 2 (this change)

- **`tunnels_ip` typo fixed.** `_resume` (`lab.py:1827`) and `_start`
  (`lab.py:1905`) now use the real `Config.tunnel_ip`; previously both raised
  `AttributeError` on the template-restriction path. Tested against the real
  `Config` object.
- **Docker IP is stored and claimed atomically.** `Lab.py` now writes
  top-level `docker_ip` + `internal_ip` to `machine_labs`, and claims the
  Docker IP through `docker_ip_registry` (`src/docker_ip_allocator.py`) with a
  single `find_one_and_update` + retry. Parallel claims never share an address
  (concurrency test).
- **Migration modes.** `scripts/migrate_ip_uniqueness.py` is still read-only by
  default. It now reports, for every duplicate row, the `machine_labs` /
  `instances` references and a repair target, plus duplicate `docker_ip`
  groups.
  - `--apply --repair` (preferred): rewrites `ip_addr` from `ip_numeric`,
    reassigns duplicate `docker_ip` values to free octets, never deletes.
  - `--apply --allow-delete`: prints a warning, deletes duplicate
    `ip_registry` rows, then creates indexes.
  - Indexes: `ip_registry.uniq_ip_addr`, `machine_labs.uniq_internal_ip`,
    `machine_labs.uniq_docker_ip` (both unique + partial on string values, so
    missing/null docs are ignored).

## Current dry-run findings (not applied)

- 10 duplicate `172.31.98.2-11` rows: **unreferenced** (`machine_labs=0`,
  `instances=0`), all `available`. Their `ip_numeric` values collide with the
  existing `172.31.32.100-109`, so **repair cannot resolve them** (target
  already in use). They are safe to remove with `--allow-delete`.
- 1 duplicate Docker IP: `10.20.144.15` on two running labs; repair reassigns
  one to `10.20.144.3`.
- No duplicate `internal_ip`.

```
python3 scripts/migrate_ip_uniqueness.py                    # dry-run
python3 scripts/migrate_ip_uniqueness.py --apply --repair   # preferred
python3 scripts/migrate_ip_uniqueness.py --apply --allow-delete
```

## Verify

```
docker exec -w /opt/labs-control-panel Dev_lab python3 tests/test_fix2_ip_allocation.py
docker exec -w /opt/labs-control-panel Dev_lab python3 tests/test_fix1_secure_secret_delivery.py
docker exec -w /var/www Dev_lab ./run_tests.sh php
```

## Rollback

- Revert the Phase 2 commit.
- Drop applied indexes:
  `db.ip_registry.dropIndex("uniq_ip_addr")`,
  `db.machine_labs.dropIndex("uniq_internal_ip")`,
  `db.machine_labs.dropIndex("uniq_docker_ip")`.
- `--allow-delete` only removes duplicate **available** rows that no
  `machine_labs`/`instances` record references (the dry-run proves this).
- `--repair` rewrites addresses; keep a DB snapshot before running it.

## Follow-ups

- `Challenge.py` allocator (`10.20.0.x`) still scans-then-inserts (racy).
- Remaining `tunnel_gw`/`tunnel_subnet` `/16` assumptions.
- Redeploy the 23 labs deployed after `2b1d1e2a` once FIX 2 is complete.
