# Rollout: B1/B2/B3/B5 ownership & access-control hardening

Applies commits (in this exact order, deployed together — oldest first;
revert newest first):

1. `cb624651` fix(labsctl): owner-gate lab subcommands; fail-closed CI username role (B2)
   - `opt/labs-control-panel/src/commands/lab.py`
   - `opt/labs-control-panel/src/lab_owner.py` (new shared gate)
   - `opt/labs-control-panel/tests/test_b2_lab_owner_gate.py`
2. `e767c894` fix(php): pass --user to labsctl lab callers; case-insensitive username uniqueness (B2/B3)
   - `labs/htdocs/src/api/labs/pause.php`
   - `labs/htdocs/src/api/labs/resume.php`
   - `labs/htdocs/src/scripts/deploy_queue.php`
   - `labs/htdocs/auth/signup.php`
   - `labs/htdocs/auth/finish-signup.php`
3. `4d02b600` fix(mcp): pass --user to lifecycle lab stop/start/remove/verify-restart (B2)
   - `opt/labs-control-panel/src/mcp/tools/lifecycle.py` (pure --user hunks only)
4. `b31bb3a9` fix(labsctl): guard instance and legacy hash/lab subcommands (B2 item 2)
   - `opt/labs-control-panel/src/commands/instance.py`
   - `opt/labs-control-panel/src/Lab.py`
   - `opt/labs-control-panel/src/Challenge.py`
5. `43d36a2a` chore(scripts): case-insensitive username unique-index migration (B3 item 3)
   - `scripts/migrate_username_unique_index.py` (new, read-only by default)
6. `44e4ebc2` fix(test): pause/resume lab-broken fixture carries owner username (B2 item 2)
   - `labs/workspace/tests/test_pause_resume_labbroken.php`
7. `88cff536` fix(mcp): IDOR + ownership hardening for domain routing and lab rename (a)
   - `opt/labs-control-panel/src/mcp/tools/account.py`
   - `opt/labs-control-panel/src/mcp/tools/lifecycle.py` (configure_lab_routing $in, rename_lab resolve_lab)
8. `f49d869e` fix(mcp): atomic deploy quota + renewal lifetime cap (c)
   - `opt/labs-control-panel/src/mcp/tools/lifecycle.py` (deploy lock, quota block, MCP_MAX cap)
9. `844daf7f` fix(mcp): registry classes + disable legacy domain/service tools (b)
   - `opt/labs-control-panel/src/mcp/registry.py`
10. `e2df49ab` fix(mcp): whoami/policy/admin gate + errors/help_content (d)
    - `opt/labs-control-panel/src/mcp/loader.py`
    - `opt/labs-control-panel/src/mcp/help_content.py`
    - `opt/labs-control-panel/src/mcp/tools/services.py`
    - `opt/labs-control-panel/src/mcp/errors.py` (new refuse() helper)
11. `6516b39a` fix(mcp): detached exec does not block on container process (e)
    - `opt/labs-control-panel/src/mcp/deps.py`
12. `a77616f9` fix(mcp/domains): P0 domain hardening (B5)
    - `opt/labs-control-panel/src/mcp/tools/domains.py`
    - `scripts/migrate_domain_unique_index.py` (new, read-only by default)
    - `opt/labs-control-panel/tests/test_b5_domains.py`
13. `ddc069ef` test(mcp): real fix tests (test_fix*, test_b1_quota, test_whoami_phase1)

## Deploy order (all commits together — do NOT partial-rollout)

The labsctl gate rejects any lifecycle call without `--user`. If the VPS gets
the labsctl commit before the PHP/MCP caller commits, pause/resume/deploy break.
Pull all commits at once, then restart the MCP process and the worker, then smoke test.

On the host (volume-mounted live at /var/www inside `Dev_lab`):

```
cd /var/www
git pull                       # fetch all commits
git log --oneline -14          # confirm cb624651..ddc069ef present
```

Then inside the container (the container runs from the mounted /var/www):

```
docker exec -w /var/www Dev_lab bash -lc '
  cd /opt/labs-control-panel
  PYTHONPATH=/opt/labs-control-panel python3 scripts/check_container_policy.py
'
```

## Restart MCP process + worker

The MCP server and RabbitMQ worker must be restarted so they load the new
labsctl gate and caller changes. Do this after the pull, before smoke tests:

```
# MCP server (systemd service name is labs-mcp; confirm with systemctl list-units)
docker exec Dev_lab bash -lc 'systemctl restart labs-mcp'
docker exec Dev_lab bash -lc 'systemctl restart labs-worker@1'   # adjust instance number as needed
# or, if managed by the container entrypoint/systemd:
docker exec Dev_lab bash -lc 'systemctl list-units | grep -iE "labs|mcp|worker"'
```

If systemd is not the init inside the container, restart whichever long-running
process hosts the MCP server (`src/router.py`/`labsctl.py` stream) and the
RabbitMQ worker (`labs/worker/labs_worker.py`).

## Post-deploy smoke tests (run right after restart)

Use a throwaway normal user (not superuser), e.g. via the canonical test bootstrap:

```
# B2 owner gate — real labsctl CLI, no mocks
docker exec -w /opt/labs-control-panel Dev_lab python3 tests/test_b2_lab_owner_gate.py
# expect: Ran 14 tests ... OK

# B1 template restriction regression
docker exec -w /opt/labs-control-panel Dev_lab python3 tests/test_b1_item1_template_restriction.py
# expect: Ran 23 tests ... OK

# B3 username isolation / validation / audit
docker exec -w /opt/labs-control-panel Dev_lab python3 tests/test_b3_numeric_username_isolation.py
docker exec -w /opt/labs-control-panel Dev_lab python3 tests/test_b3_username_validation.py
docker exec -w /opt/labs-control-panel Dev_lab python3 tests/test_b3_audit_usernames.py
# expect: all OK

# B5 domains — throwaway mongod, no access-control mocks
docker exec -w /opt/labs-control-panel Dev_lab python3 tests/test_b5_domains.py
# expect: Ran 12 tests ... OK
```

Manual smoke with a throwaway normal user (deploy essentials OK / docker_lab refused / pause+resume OK / stop OK / MCP deploy_lab OK). Verify via the app UI and CLI that:
- normal user can deploy `essentials` and `pause`/`resume`/`stop` their own lab
- normal user CANNOT deploy `docker_lab` (restricted, admin-only)
- normal user CANNOT pause/stop/resume another user's lab (returns "Lab not found")
- MCP `deploy_lab` succeeds for the caller's own lab

## Unknown caller check (run on the VPS, read-only)

```
crontab -l; sudo crontab -l; ls /etc/cron.d
systemctl list-timers --all | head -30
sudo grep -rn "labsctl" /etc/cron* /etc/systemd /usr/local/bin /opt 2>/dev/null | grep -v "/opt/labs-control-panel/src"
```

Any hit that calls a lifecycle command (`lab/instance deploy|stop|start|remove|pause|resume`) without `--user` will now silently fail ("Lab not found"). Fix those callers to pass `--user`.

Known repo hits (debug/tool, not production):
- `labs/workspace/tools/trace_deploy.py:706` calls `sudo labsctl lab remove --hash=...` without `--user`.

## Rollback

Revert in reverse order (newest first):

```
git revert ddc069ef a77616f9 6516b39a e2df49ab 844daf7f f49d869e 88cff536 44e4ebc2 43d36a2a b31bb3a9 4d02b600 e767c894 cb624651 --no-edit
git push   # only if you have explicitly been asked to push
```

Then restart MCP + worker again. Rollback restores the pre-gate behaviour
(any caller without --user is accepted by labsctl).

## Sudoers / LABSCTL_SYSTEM_ACTOR (read-only, from repo)

Dockerfile: `www-data ALL=(ALL) NOPASSWD: /usr/bin/python3 /opt/labs-control-panel/labsctl.py *`
and `.../labsctl *` — **no SETENV, no env_keep**. www-data cannot inject
`LABSCTL_SYSTEM_ACTOR` via sudo; the system-actor identity is only settable by
root-owned background jobs. Confirm on the VPS: `sudo -l -U www-data` and
`/etc/sudoers.d/labs-www-data` must not grant SETENV or env_keep for labsctl.

## Username unique index (users.username — not auto-applied)

`scripts/migrate_username_unique_index.py --apply` is refused while the
`fixtest` duplicate exists (read-only dry-run confirmed). Delete or rename the
test duplicate (after checking they own nothing), take a Mongo backup, then run
`--apply`. Until then `username` is not unique in the database. No secrets in
this document.

## Domain unique index (domains.domain — not auto-applied)

`scripts/migrate_domain_unique_index.py --apply` creates a unique index on
`domains.domain` (global, across all users). Read-only default lists duplicate
domains; `--apply` refuses (exit 2) if duplicates exist — never deletes data.
Dry-run first, take a Mongo backup, then run `--apply`.

## add_domain behaviour (B5)

- Platform-zone domain: `domain` must be `<single DNS label>.<active zone>`
  with `zone` an active `db.platform_zones` row; otherwise refused with the
  same message as "zone not operated by this install". Auto-verified, counts
  against the domain limit.
- Owned domain (no zone): must resolve to the platform IP via an A record at
  add time (connect_info().ingress.ipv4); refused outright if not.
- Global uniqueness: a domain can exist only once across all users; duplicate
  `add_domain` answered identically as "already registered" with no hint about
  the other owner.
- Subdomain takeover: a user may not register a subdomain of, or a parent of,
  another user's custom domain unless they own the parent.
- `delete_domain`: single atomic `$pull` clearing the domain from both
  `domains` and `routing_saved` on every affected lab.

No secrets in this document.
