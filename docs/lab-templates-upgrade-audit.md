# Lab Templates Upgrade — Audit & Plan

## 1. Scope

**IN:** essentials, docker_lab, gui_essentials, minio, n8n  
**OUT:** flask_ssti, sql_injection (challenge templates, live elsewhere — do not touch)

## 2. Premise (corrected)

`.agents/lab-template.md` was captured from `sathish46@essentials`. That container is
very likely the **selfmade.ninja production** build, not a Dev_lab deploy. The Dev_lab
repo templates are **not** an old baseline. Per `git log` they are newer in several ways
(secrets on tmpfs, redacted logs, volume-root storage, stable SSH host keys,
per-instance code-server). So lab-template.md is a **reference to learn from**, not
the target to copy.

Evidence legend used below:
- **VERIFIED**: read in this repo, with file:line.
- **LIVE**: observed in a running container.
- **UNVERIFIED**: claimed but never read or run. Do not rely on it.

## 3. Principles

1. Do not ship the labs-scripts repo into every lab. Dev_lab does not call
   `wgconfig.py`, `wgfree.py`, `wgkeys.py` or `run.sh` from its own `linkuser.sh`.
2. If a template needs a specific helper (for example `wait_tcp`, `labs_run_as`),
   port **that function** into the template's own `labslib.sh` and record the source
   commit in a comment.
3. Each template owns: Dockerfile, entry.sh, linkuser.sh,
   template-specific config.
4. One `linkuser.sh` per template. No 01-07 stage files. Small functions, idempotent,
   loud on failure.
5. No behavior removed without being listed here and approved.
6. One template at a time, one commit each.
   Order: essentials → docker_lab → n8n → minio → gui_essentials.
7. Home dir 755. `~/.ssh` 700. `authorized_keys` 600.
8. Secrets stay on the tmpfs file (`SECRETS_FILE=${13}`). Never move them back to argv.

## 4. Reference provenance

labs-scripts (read-only clone, outside this repo, deleted after inspection):
commit `851ee953a4025d421e9c5d2081a454a09ca43991`
("Merge branch 'fix/cs-runfile-per-instance' into 'master'").
Files: labslib.sh (420), wgconfig.py (289), wgfree.py (106), wgkeys.py (66),
run.sh (17), install.sh (16), brandcs.sh, restartcs.sh, en.json, pyproject.toml,
uv.lock.

The `sathish46` container's `/var/labsdata/scripts` matches the labs-scripts clone **only** — this comparison says nothing about Dev_lab.

## 5. How scripts reach a lab today (VERIFIED)

- `host_scripts_dir = templates_dir/<template>/Data/scripts`
  (`src/Lab.py:662`, `src/commands/lab.py:1145`).
- Each template Dockerfile does `COPY ./Data /var/labsdata`. None runs `install.sh`.
- At deploy, **both** callers (`src/Lab.py`, `src/commands/lab.py`) copy
  `lab-templates/__common/scripts` FIRST, then run
  `docker cp {host_scripts_dir}/. {instance_id}:/var/labsdata/scripts/` on top.
  `__common/scripts/common-ssh-home.sh` is the single shared SSH/home block that every
  `linkuser.sh` sources; a missing `__common/scripts` fails the deploy loudly.
- Files that exist in production but not here (`wgkeys.py`, `run.sh`, `install.sh`,
  `.venv`) come from a pipeline that is not in this repo. Not needed for Dev_lab.
- `templates_dir = /opt/labs-control-panel/lab-templates` (`config.json:3`,
  `src/config.py:148-149`, no env override), live-mounted into the container at
  `/var/www`. Template scripts reach a lab **only at deploy** via `docker cp`
  (`src/commands/lab.py:1147-1149`), so already-running labs keep the old script
  until redeployed.

## 6. Findings

### V1 — SSH path: FIXED on essentials
`lab.py:1202` now writes `authorized_keys` to `/home/{username}/.ssh`
(was writing to `/var/labsstorage/home/{md5(email)}/.ssh`, which sshd never reads).
LIVE check on essentials (sathish47): `.ssh` 700, `authorized_keys` 600, login works.

**Open:** the same live check showed the home dir as **750**, not 755, although
`linkuser.sh:122` has `chmod 755 "$USER_HOME"`. So "already done" is **false**.
See I1 below.

TODO: verify on one `/home/{user}`-mount template (docker_lab or n8n) after its upgrade.

### V2 — install.sh / production image — ANSWERED

Two build contexts:

1. **Dev_lab container** — root `Dockerfile` (ubuntu:24.04). Does NOT build lab templates.
2. **Lab template images** — each from `lab-templates/<name>/Dockerfile`. None run `install.sh`. All `COPY ./Data /var/labsdata`.

**host_scripts_dir** — defined at `src/Lab.py:662` and `src/commands/lab.py:1145` as:
```python
host_scripts_dir = os.path.join(self.cfg.templates_dir, template_name, "Data", "scripts")
```
It is populated by `COPY ./Data /var/labsdata` in each template's Dockerfile. It contains
`entry.sh`, `linkuser.sh`, `unregister.sh` (template-owned) plus `wgconfig.py`,
`wgfree.sh` (old simple versions). At deploy time, `src/commands/lab.py:1147-1149`
runs `docker cp {host_scripts_dir}/. {instance_id}:/var/labsdata/scripts/` to copy
the template's scripts into the running container.

**The extra runtime files** (`wgkeys.py`, `run.sh`, `install.sh`, `.venv`, etc. seen
in `/var/labsdata/scripts/` of running containers) are NOT supplied by any current
Dockerfile or by `lab.py`'s `docker cp` (which only copies host_scripts_dir). Their
origin is not visible in this repo — likely a separate CI job or baked into a base
image from `commons/labs-scripts`.

**Files searched:** root `Dockerfile`, all 5 template `Dockerfile`s, `.gitlab-ci.yml`
(CI job builds root `Dockerfile` only), `src/commands/lab.py:1147-1149` (docker cp
at deploy time), `src/Lab.py` (no docker cp of scripts).
`templates_dir` resolves to `/opt/labs-control-panel/lab-templates` via `config.json:3`
and `src/config.py:148-149`; there is no `os.environ` override for it.

## 7. Callers of wgconfig / wgfree — exact arguments today vs expected

### wgconfig.py callers (today: argv = `[tunnel_ip]` only)

| Caller | File:Line | Current invocation |
|--------|-----------|-------------------|
| `LabCmd._deploy` | `src/commands/lab.py:728-730` | `python3 {wg_script} {tunnel_ip}` |
| `Lab.deploy` | `src/Lab.py:476-478` | `python3 {wg_script} {tunnel_ip}` |

### wgfree.sh callers (today: argv = `[tunnel_ip]` only)

| Caller | File:Line | Current invocation |
|--------|-----------|-------------------|
| `LabCmd._deploy` | `src/commands/lab.py:717` | `bash {wgfree_script} {tunnel_ip}` |
| `Lab.deploy` | `src/Lab.py:468` | `bash {wgfree_script} {tunnel_ip}` |

**Decision D2:** These callers stay as-is. Dev_lab uses its **own** 74-line
`wgconfig.py` and 23-line `wgfree.sh` in each template's `Data/scripts/`. They take
`tunnel_ip` as argv[1] and work correctly. The labs-scripts 13-arg `wgconfig.py` and
its argv contract are **NOT adopted**. No caller changes needed.

## 8. Open investigations (read-only, answer before any edit)

### I1. Why is home 750 after deploy? (RESOLVED — LIVE; correction: 750 never blocked sshd)
**Correction:** the live V1 check on essentials (sathish47) showed `.ssh` 700,
`authorized_keys` 600, and **SSH key login worked** — even though home was 750. All
templates set `StrictModes no`, so sshd does not require 755 on home for key login.
**750 never blocked sshd.** The real issue: the deployed `linkuser.sh` had no
`chmod 755 "$USER_HOME"` line (stale script from an older template checkout), and
Ubuntu's `useradd -m` creates home with default mode 750. Without the explicit
`chmod 755`, sshd traversal depends on `StrictModes no`; if StrictModes is ever
re-enabled, a 750 home breaks key login. All five templates now carry `chmod 755` on
`$USER_HOME` after `chown -R`, with no `|| true`, committed per template.

### I2. `/.labsconfig` — WHO WRITES / WHO READS
**WRITER:** `src/Lab.py:787` calls `self._write_labsconfig()` which writes `/.labsconfig`
at line 1035: `f"'echo {payload} | base64 -d > /.labsconfig && "` followed by
`chmod 600 /.labsconfig && chown root:root /.labsconfig"` at lines 1036.
**READER:** Only `labslib.sh:31` has `LABS_CONFIG_FILE:=/.labsconfig` and
`wait_for_labsconfig()` at line 113. But labslib.sh is NOT sourced by entry.sh or
linkuser.sh in Dev_lab. Nothing in Dev_lab's entry.sh or linkuser.sh reads
`/.labsconfig`.
**grep results for `labsconfig` across the repo:**
- `opt/labs-control-panel/src/Lab.py:787` — writes `/.labsconfig` (`_write_labsconfig()`)
- `opt/labs-control-panel/src/Lab.py:989` — `_write_labsconfig()` method definition
- `opt/labs-control-panel/src/Lab.py:1035` — `f"'echo {payload} | base64 -d > /.labsconfig && "`
- `opt/labs-control-panel/src/Lab.py:1036` — `chmod 600 /.labsconfig && chown root:root /.labsconfig"`
- `opt/labs-control-panel/src/Lab.py:1040` — `self.log("Injected /.labsconfig ...", ...)`
- `opt/labs-control-panel/src/Lab.py:1042` — `self.log("WARNING: /.labsconfig injection failed ...", ...)`
- `labs/htdocs/src/api/learnAI/tools/read_file.php:35` — `['/etc/shadow', '/etc/gshadow', '/.labsconfig']` (**deny-list** for blocked paths, NOT a reader of `/.labsconfig`)
- `labs/htdocs/src/lab-templates/` — no `labsconfig` references (empty grep result)
**Decision:** `wait_for_labsconfig` is NOT needed in Dev_lab's entry.sh. entry.sh
doesn't read `/.labsconfig`. Lab.py writes it but nobody in the lab reads it via
labslib.sh.

### I3. Old wgconfig.py role — callers stay as-is
Dev_lab's own `wgconfig.py` (74 lines) in each template's `Data/scripts/` takes
`tunnel_ip` as argv[1] and generates WireGuard keys + runs `wg set`. Callers:
- `lab.py:728-730`: `python3 {wg_script} {tunnel_ip}` where wg_script = template's
  own wgconfig.py
- `Lab.py:476-478`: same pattern
These callers are NOT dead code — they run during deploy when no existing WireGuard
keys exist (`lab.py:726-734`, `Lab.py:474-482`). They pass only `tunnel_ip` which
Dev_lab's own wgconfig.py accepts. The labs-scripts 13-arg `wgconfig.py` is NOT
called by Dev_lab. No caller changes needed.

### I4. V1 authorized_keys path fix — per template

| Template | linkuser.sh path | Writes authorized_keys to `/home/$USER_NAME/.ssh`? | Has `chmod 755 "$USER_HOME"`? |
|----------|-------------------|---------------------------------------------------|-------------------------------|
| essentials | line 69: `USER_HOME="/home/$USER_NAME"` | YES (line 115) | YES (line 122) ✓ |
| docker_lab | line 59: `USER_HOME="/home/$USER_NAME"` | YES (line 61) | YES (line 65) ✓ |
| n8n | line 64: `USER_HOME="/home/$USER_NAME"` | YES (line 66) | YES (line 70) ✓ |
| minio | line 55: `USER_SSH_DIR="/home/$USER_NAME/.ssh"` | YES (line 59) | NO — no `chmod 755 "$USER_HOME"` ✗ |
| gui_essentials | line 88: `USER_HOME="/home/$USER_NAME"` | YES (line 90) | YES (line 94) ✓ |

> **Phase 2 update:** each inline SSH/home block above is replaced with
> `source "$(dirname "$0")/common-ssh-home.sh"` (shared block in
> `lab-templates/__common/scripts/`). The line numbers describe the pre-refactor state.

### I5. Script ownership after deploy — RESOLVED (LIVE)
`/var/labsdata/scripts` and `linkuser.sh` are **root:root 755** on the deployed lab
container. `docker cp` at deploy copies host_scripts_dir into the container; the
running Dev_lab mounts `opt/labs-control-panel` live, so template scripts are sourced
from the current working tree and deployed root-owned.

## 9. Permissions: target state

| Path | Mode | Owner | Notes |
|------|------|-------|-------|
| `/var/labsdata/scripts` | 755 | root:root | Never writable by uid 1000 |
| `*.sh` there | 755 | root:root | Executable |
| `*.py`, json, toml, lock there | 644 | root:root | Not executable via bit (run via `run.sh`) |
| User home `/home/{user}` | 755 | {user}:{user} | Set AFTER any chown |
| `~/.ssh` | 700 | {user}:{user} | |
| `~/.ssh/authorized_keys` | 600 | {user}:{user} | |
| `/.labsconfig` | 600 | root | Report current mode/owner; recommend 600 root |

Never `chmod -R 777`, never `chown -R` on `/var/labsdata/scripts` to 1000.

Verify inside a deployed lab:
```sh
find /var/labsdata/scripts -maxdepth 1 -printf '%m %u:%g %p\n' | sort -k3
stat -c '%a %U:%G %n' /.labsconfig /home/*/ /home/*/.ssh /home/*/.ssh/authorized_keys
```

## 10. Reported, NOT fixed here (belong to labs-scripts / dashboard)

- `wgconfig.py` `.format(password=...)` on `<lab>.yaml` vs `restartcs.sh`'s
  `<lab>-<instance_id>.yaml`; breaks on literal `{}` in YAML.
- `brandcs.sh` sed replacement breaks on `/` or `&` in password.

- `/.labsconfig` holds `sudo_password` in plaintext: check file permissions.
- minio base `ubuntu:24.10` is EOL. Needs an LTS base. Separate decision.
- **Secrets on argv:** `wgconfig.py` reads `cs_password` from `sys.argv[7]` and
  `sudo_password` from `sys.argv[12]`. `wgfree.py` reads `PHPSESSID` from
  `sys.argv[3]`. These secrets pass through the process table and command
  history. The old `SECRETS_FILE` tmpfs approach (read `${13}` in linkuser.sh)
  avoided this. Moving secrets back to argv is a regression — flagged for review,
  not fixed here.

## 11. Dev_lab vs labs-scripts, item by item

Real Dev_lab `linkuser.sh` (13621 bytes, 332 lines) vs labs-scripts runtime
(linkuser.sh **never read** — column marked UNVERIFIED):

| Item | Dev_lab repo (`lab-templates/essentials/Data/scripts/linkuser.sh`) | labs-scripts runtime (`/var/labsdata/scripts/linkuser.sh`) | Recommendation |
|------|-----------|-----------------------------|---------------|
| Secrets delivery | `SECRETS_FILE=${13}` tmpfs file, sourced via `. "$SECRETS_FILE"` (lines 18-26, 28) | UNVERIFIED | **KEEP Dev_lab** |
| Home directory | `USER_HOME="/home/$USER_NAME"` (line 69) | UNVERIFIED | **KEEP Dev_lab** |
| `chmod 755` on home | Already present (line 122) but live result was 750 (see I1) | UNVERIFIED | **KEEP Dev_lab** (but see I1) |
| `chmod 700` on `.ssh`, `600` on `authorized_keys` | Already present (lines 116-117) | UNVERIFIED | **KEEP Dev_lab** |
| Startup script contract | Creates `/home/$USER_NAME/init.sh` + `tomlabs-init` sudoers (lines 79-85) | UNVERIFIED | **KEEP Dev_lab** |
| Persistent `/usr/local` + `/var/spool/cron` | Symlink to `/var/labsstorage/` (lines 94-113) | UNVERIFIED | **KEEP Dev_lab** |
| WireGuard | Inline bash with `LAB_PRIV_KEY` + `SERVER_PUBKEY` (lines 152-193) | UNVERIFIED | **KEEP Dev_lab** |
| Apache/Traefik routing | Extensive symlinking of htdocs/htconfig/sites-available/sites-enabled/mods-enabled (lines 196-284) | UNVERIFIED | **KEEP Dev_lab** |
| Code-server | Config on-demand (lines 290-306), starts via `ensure-codeserver` | UNVERIFIED | **KEEP Dev_lab** |
| Firewall | iptables rules blocking 172.30.0.2, allowing loopback/DNS/WireGuard (lines 323-331) | UNVERIFIED | **KEEP Dev_lab** |
| `set -e` | Present (line 9) | UNVERIFIED | **KEEP Dev_lab** |

Real Dev_lab `entry.sh` (2896 bytes) vs labs-scripts runtime (1379 bytes).
Size table: linkuser.sh Dev_lab 13621 vs sathish46 runtime 7497; entry.sh Dev_lab
2896 vs sathish46 runtime 1379.

| Item | Dev_lab repo | labs-scripts runtime | Recommendation |
|------|-----------|-----------------------------|---------------|
| `/home` symlink to `/var/labsstorage/home` | Present (lines 9-14) | UNVERIFIED | **KEEP Dev_lab** |
| SSH host key generation | From `/var/labsstorage/.ssh_host`, regenerated per boot (lines 23-48) | Not present | **KEEP Dev_lab** |
| WireGuard startup | If `wg0.conf` exists, start with retry loop (lines 52-69) | Not present | **KEEP Dev_lab** |
| `/.labsconfig` wait | Not present — `src/Lab.py:787` writes it via `_write_labsconfig()`; `entry.sh` doesn't read it | UNVERIFIED | **SKIP** — `entry.sh` doesn't read `/.labsconfig` |

## 12. Essentials plan (small change set)

Each item with file:line and reason.

**Item 12.1 — Fix home permission so it stays 755 after deploy.**
- File: `lab-templates/essentials/Data/scripts/linkuser.sh:120-122`
- Reason: `chmod 755 "$USER_HOME"` at line 122 runs AFTER `chown -R "$USER_NAME":"$USER_NAME" "$USER_HOME"` at line 121. chown does not change mode. After linkuser.sh completes, home SHOULD be 755. Root cause of the earlier 750 was a stale deployed script without the chmod line (see I1). Fixed and committed: `5cf784cf`.

**Item 12.2 — Dockerfile: add only packages that scripts actually use.**
- File: `lab-templates/essentials/Dockerfile`
- Reason: V4 table shows essentials already has jq, curl, wget, ca-certificates,
  python3, wireguard-tools. Add nothing unless I4/I5 shows otherwise.

**Item 12.3 — Port helpers only if I2 shows a real `/.labsconfig` race.**
- File: `lab-templates/essentials/Data/scripts/labslib.sh` (create if needed)
- Reason: I2 confirmed `wait_for_labsconfig` is NOT needed. Item 12.3 is cancelled.

## 13. Other templates

After I4, list per template: V1 fix holds yes/no, home mode, packages to add.
Apply the same small change list one template at a time.

| Template | V1 fix holds? | Home mode | Packages to add |
|----------|---------------|-----------|-----------------|
| essentials | YES | 755 (line 122, committed `5cf784cf`) | None (already has jq, curl, wget, ca-certificates, python3, wireguard-tools) |
| docker_lab | YES | 755 (line 65, committed `ad73492b`) | None |
| n8n | YES | 755 (line 70, committed `e4e97738`) | None |
| minio | YES | 755 (line 65, committed `99aef11b`, base commit `5b3a87c0`) | None |
| gui_essentials | YES | 755 (line 94, committed `38902f20`) | None |

## 14. Validation (per template)

- `shellcheck` and `bash -n` on changed bash scripts (`dash -n` for `#!/bin/sh`).
- `docker build` succeeds. Tag the old image first for rollback.
- Run `entry.sh` and `linkuser.sh` twice. Must be idempotent.
- Fresh deploy: SSH key login works; home 755, .ssh 700, authorized_keys 600.
- Section 9 verification commands match the table.
- Redeploy on sathish47's lab.
- If I2 adds `wait_for_labsconfig`: start entry.sh before `/.labsconfig` exists.

## 15. Progress

- [x] Step 0 discovery
- [x] V1 (essentials) fixed
- [x] Premise corrected (Dev_lab is not the old baseline)
- [x] I1-I5 answered
- [x] essentials (`5cf784cf`)
- [x] docker_lab (`ad73492b`)
- [x] n8n (`e4e97738`)
- [x] minio (`99aef11b`, base `5b3a87c0`)
- [x] gui_essentials (`38902f20`)

### Phase 2 — shared SSH/home block (IMPLEMENTED, not committed)
- [x] `lab-templates/__common/scripts/common-ssh-home.sh` created (single shared block)
- [x] both deploy callers copy `__common/scripts` first + fail loud if missing
- [x] all five `linkuser.sh` source the shared block (inline block removed)
- [x] docker_lab harness identical; essentials real-image direct-exec proof
- [x] `bash -n` on all five + shared file
- [ ] commits (one file each; awaiting explicit request)
- [ ] full-image harness for n8n / minio / gui_essentials (needs network builds)
- [ ] live fresh-deploy verification (SSH login + www-data traversal)

**Phase 1 complete.** All five templates have `chmod 755` on `$USER_HOME` after `chown -R`, no `|| true`, one commit each. **Phase 2 implemented in the working tree.** Awaiting direction to commit.