# Rollout — FIX 2 Phase 1 (tunnel/docker IP allocation)

## What changed

- **No more guessed tunnel IPs.** `lab.py` (`_deploy`) refuses to deploy when
  `ip_registry` is unavailable (`FATAL: IP registry unavailable ...`) instead of
  falling back to `md5(instance_id) % 200 + 21`. The fallback could hand out an
  IP already owned by another lab and hardcoded `172.31.0.x`.
- **CIDR guard.** The chosen IP (reused or freshly claimed) is validated against
  `Config.tunnel_cidr`; anything outside fails the deploy loudly.
- **Docker IP is decoupled from the tunnel octet.** Legacy `Lab.py` now uses
  `lab_data['internal_ip']` as the tunnel IP (no `last_octet` reconstruction)
  and picks the Docker IP from the lab network via `src/ip_allocator.py`
  (sticky reuse of the stored `docker_ip`, otherwise first free octet).
- **Uniqueness migration (dry-run by default).**
  `scripts/migrate_ip_uniqueness.py` reports duplicate `ip_registry.ip_addr`
  rows and the planned indexes. `--apply` deletes the extra rows and creates
  `ip_registry.uniq_ip_addr` (unique) and `machine_labs.uniq_internal_ip`
  (unique, partial on string values).

## Current dry-run output

```
duplicate ip_addr groups: 10     # 172.31.98.2 .. .11 (duplicate seeded rows)
rows to delete: 10
duplicate internal_ip values: none
plan: ip_registry.uniq_ip_addr [('ip_addr', 1)] unique=True
plan: machine_labs.uniq_internal_ip [('internal_ip', 1)] unique=True
```

The keeper row for each pair is the one whose `ip_numeric` matches the address
(`172.31.32.100-109` already own the colliding `ip_numeric` values, so the
mis-seeded `172.31.98.x` extras go).

## Apply

```
docker exec -w /opt/labs-control-panel Dev_lab \
  python3 scripts/migrate_ip_uniqueness.py --apply
```

The unique indexes are a safety net for future writers; the allocator already
claims rows atomically with `find_one_and_update`.

## Verify

```
docker exec -w /opt/labs-control-panel Dev_lab python3 tests/test_fix2_ip_allocation.py
docker exec -w /opt/labs-control-panel Dev_lab python3 tests/test_fix1_secure_secret_delivery.py
```

## Rollback

- Revert the Phase 1 commit(s).
- Drop the indexes if applied:
  `db.ip_registry.dropIndex("uniq_ip_addr")`,
  `db.machine_labs.dropIndex("uniq_internal_ip")`.
- Applying the migration deletes 10 duplicate **available** rows; they hold no
  lab assignment (`allocated_to`/`reserved_to` empty), so no lab is affected.

## Follow-ups (Phase 2)

- Challenge allocator (`Challenge.py`, `10.20.0.x`) still scans-then-inserts
  (racy) and does not use `ip_registry`.
- Remaining hardcoded tunnel gateway/subnet strings in `lab.py`/`Lab.py`
  (`tunnel_gw`, `tunnel_subnet`) still assume the `/16` layout.
- `self.cfg.tunnels_ip` typo at `lab.py:1838,1916` raises `AttributeError`.
- Redeploy the 23 labs that were deployed after `2b1d1e2a` once the full FIX 2
  lands.
