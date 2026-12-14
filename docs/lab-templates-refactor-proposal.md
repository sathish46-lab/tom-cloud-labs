# Lab Templates Refactor Proposal

**Status:** IMPLEMENTED (Phase 2) — all five templates source the shared block; both
deploy callers updated; harness extended. **Commits not yet made** (awaiting explicit
request). Remaining: optional full-image harness for n8n/minio/gui_essentials, and a
live fresh-deploy check.
**Scope:** `lab-templates/{essentials,docker_lab,n8n,minio,gui_essentials}` only.
**Non-goals:** copying labs-scripts into templates, numbered stage files, changing
secrets handling (SECRETS_FILE=${13} stays), changing WireGuard flow or callers
(`lab.py:717/728`, `Lab.py:468/476`), touching Dockerfiles/entry.sh/labslib.sh/wg
scripts.

---

## 1. Duplication report

Source files (all under `opt/labs-control-panel/lab-templates/`):

| Template | linkuser.sh lines | entry.sh lines |
|----------|------------------|----------------|
| essentials | 332 | 71 |
| docker_lab | 199 | 46 |
| n8n | 252 | 44 |
| minio | 120 | 55 |
| gui_essentials | 410 | 108 |
| **total** | **1313** | **324** |

Raw line-count output:
```
     332 opt/labs-control-panel/lab-templates/essentials/Data/scripts/linkuser.sh
     199 opt/labs-control-panel/lab-templates/docker_lab/Data/scripts/linkuser.sh
     252 opt/labs-control-panel/lab-templates/n8n/Data/scripts/linkuser.sh
     120 opt/labs-control-panel/lab-templates/minio/Data/scripts/linkuser.sh
     410 opt/labs-control-panel/lab-templates/gui_essentials/Data/scripts/linkuser.sh
      71 opt/labs-control-panel/lab-templates/essentials/Data/scripts/entry.sh
      46 opt/labs-control-panel/lab-templates/docker_lab/Data/scripts/entry.sh
      44 opt/labs-control-panel/lab-templates/n8n/Data/scripts/entry.sh
      55 opt/labs-control-panel/lab-templates/minio/Data/scripts/entry.sh
     108 opt/labs-control-panel/lab-templates/gui_essentials/Data/scripts/entry.sh
    1637 total
```

### 1.1 The ONLY block proposed for sharing: SSH + home

Every template does, in some order: create `$USER_HOME/.ssh`, write `authorized_keys`,
`chmod 700 .ssh`, `chmod 600 authorized_keys`, `chown -R $USER_NAME:$USER_NAME $USER_HOME`,
`chmod 755 $USER_HOME`. The five variants:

| Template | File:lines | `printf` for authorized_keys | `chown` form | `chmod 755` guarded by `if PUB_KEYS`? | `set -e`? | `|| true` on chown/chmod? |
|----------|-----------|------------------------------|--------------|--------------------------------------|-----------|---------------------------|
| essentials | `linkuser.sh:69-122` | `printf "%b" "$PUB_KEYS"` (no `\n`) | non-recursive `chown` THEN recursive `chown -R` (L120-121) | No — unconditional (L122) | Yes (L9) | `2>/dev/null \|\| true` on both chowns; `chmod 755` bare (committed) |
| docker_lab | `linkuser.sh:59-65` | `printf "%b" "$PUB_KEYS"` | single `chown -R` (L64) | No — unconditional (L65) | No | `2>&1 \|\| true` on chown; `chmod 755` bare (committed) |
| n8n | `linkuser.sh:64-70` | `printf "%b" "$PUB_KEYS"` | single `chown -R` (L69) | No — unconditional (L70) | No | `2>&1 \|\| true` on chown; `chmod 755` bare (committed) |
| minio | `linkuser.sh:54-65` | `printf "%b\n" "$PUB_KEYS"` (extra `\n`) | single `chown -R` (L64) | **Yes** — inside `if [ -n "$PUB_KEYS" ]` (L65) | No | `2>&1 \|\| true` on chown; `chmod 755` bare (committed) |
| gui_essentials | `linkuser.sh:88-94` | `printf "%b" "$PUB_KEYS"` | single `chown -R` (L93) | No — unconditional (L94) | Yes + ERR trap (L9-10) | `2>&1 \|\| true` on chown; `chmod 755` bare (committed) |

Proposed ONE shared behavior (file `lab-templates/__common/scripts/common-ssh-home.sh`):

```
mkdir -p "$USER_HOME/.ssh"
printf "%b" "$PUB_KEYS" > "$USER_HOME/.ssh/authorized_keys"
chmod 700 "$USER_HOME/.ssh"
chmod 600 "$USER_HOME/.ssh/authorized_keys"
chown -R "$USER_NAME":"$USER_NAME" "$USER_HOME" 2>&1 || true
chmod 755 "$USER_HOME"
```

Per-template deltas to adopt it:
- essentials: drop the extra non-recursive `chown` (L120), keep recursive `chown -R`; drop `set -e` or keep but ensure sourced block doesn't abort (the shared block uses `|| true` so it's safe under `set -e`). `chmod 755` already bare.
- docker_lab: adopt verbatim (already matches).
- n8n: adopt verbatim (already matches).
- minio: move `chmod 755` OUT of the `if PUB_KEYS` guard so it runs unconditionally; switch `printf "%b\n"` to `printf "%b"` (drop trailing newline so authorized_keys matches the other templates).
- gui_essentials: adopt verbatim (already matches); the `set -e`/ERR trap is safe because the shared block never fails (all commands have `|| true` or are `mkdir`/`chmod` on paths that exist).

### 1.2 Blocks NOT proposed for sharing

| Block | Reason (2 lines) |
|-------|------------------|
| User creation (`useradd`, `chpasswd`, uid-1000 cleanup) | essentials removes any uid-1000 user; docker_lab/n8n/minio remove only `ubuntu`; gui_essentials removes `kasm-user`/`kasm-default-profile` and adds `video` group. `chpasswd` source differs: `SYSTEM_PASS` (essentials/docker_lab/n8n) vs `$CODE_PASS` (minio) vs wrapped `2>/dev/null || true` (gui_essentials). Too behavior-divergent to share safely. |
| WireGuard (`/etc/wireguard/wg0.conf`, `wg-quick up`) | minio gates on `LAB_PRIV_KEY` only and omits `SERVER_PUBKEY` check; essentials does pre-cleanup + `exit 1` on failure; n8n skips cleanup; others intermediate. Caller contract (`lab.py:728`, `Lab.py:476`) is explicitly out of scope. |
| Apache / storage symlinks (`htdocs`/`htconfig`, `/var/www`, sites-available) | n8n uses `n8n_data` instead (no Apache symlinks); minio does none. essentials/gui_essentials do a full mods-enabled restore; docker_lab is abbreviated. Guarded by `ENABLE_APACHE` in gui_essentials only. |
| code-server config (`/home/$USER/.config/code-server/config.yaml`) | gui_essentials uses `$VNC_PASSWORD` as the code-server password; the others use `$CODE_PASS`. entry.sh also derives code-server password from kasmpasswd in gui_essentials. Credential source differs, so not safe to share. |

---

## 2. Shared file path — settled

**Path:** `opt/labs-control-panel/lab-templates/__common/scripts/common-ssh-home.sh`

**Why double underscore:** every "list templates" enumerator (`commands/lab.py:410`,
`Lab.py:1282`, `commands/system.py:92`) filters `not d.startswith("__")`. A single
`_common` would be listed as a bogus template and fail `build` (no Dockerfile /
`config.json`). The `__` prefix is the existing convention for non-template dirs and
stays out of every enumerator without touching them (`plan.py:43` also skips dirs
with no `config.json`).

**Deploy path (IMPLEMENTED).** Both callers now copy the shared dir first, then the
template's scripts on top, and fail the deploy loudly if the shared dir is missing:
- `src/Lab.py` (~662-668)
- `src/commands/lab.py` (~1145-1154)

```
host_scripts_dir = os.path.join(self.cfg.templates_dir, template_name, "Data", "scripts")
shared_scripts_dir = os.path.join(self.cfg.templates_dir, "__common", "scripts")
if not os.path.isdir(shared_scripts_dir):
    self._fail_deploy(instance_id, f"FATAL: shared scripts dir missing: {shared_scripts_dir}")
    return
self.run(f"docker exec {instance_id} mkdir -p /var/labsdata/scripts")
self.run(f"docker cp {shared_scripts_dir}/. {instance_id}:/var/labsdata/scripts/")
if os.path.isdir(host_scripts_dir):
    self.run(f"docker cp {host_scripts_dir}/. {instance_id}:/var/labsdata/scripts/")
    self.run(f"docker exec {instance_id} find /var/labsdata/scripts -name '*.sh' -exec chmod +x {{}} +")
```

**Deviation from the earlier draft:** the fail-loud path uses `self._fail_deploy(...)`
+ `return` (the established error pattern in `deploy()`), not `raise RuntimeError`.
`mkdir -p /var/labsdata/scripts` moved out of the `if os.path.isdir(host_scripts_dir)`
guard so the shared copy always has a target. `templates_dir` is unchanged:
`/opt/labs-control-panel/lab-templates` (`config.json:3`, `src/config.py:148-149`, no
env override), live-mounted at `/var/www`.

Each of the five templates now sources `common-ssh-home.sh` (via `.`) in place of its
inline SSH/home block, located with `$(dirname "$0")/common-ssh-home.sh` and a
fail-loud `[ ! -f ]` guard. Production invokes
`docker exec <id> /var/labsdata/scripts/linkuser.sh` directly (verified in
`secret_delivery.linkuser_argv`), so `$(dirname "$0")` resolves to
`/var/labsdata/scripts` — where the shared file is copied. `source` (not execute)
keeps `chown`/`chmod`/`mkdir` and the `trap`/`set -e` state in the caller.

---

## 3. Risk list (revised for single-block sharing)

| Risk | Details |
|------|---------|
| sourced vs executed | Common block must be `source`d so `chown`/`chmod`/`mkdir` affect the caller. Executing as subshell loses filesystem changes and `trap`/`set -e` state. |
| `set -e` interplay | essentials and gui_essentials use `set -e`; the shared block uses `|| true` on `chown`, so it never aborts. `mkdir`, `printf`, `chmod` on existing paths don't fail. Safe. |
| `printf "%b"` vs `printf "%b\n"` | minio adds a trailing `\n` to authorized_keys; others don't. Adopting `printf "%b"` changes minio's authorized_keys by one byte. Behavior-identical check must allow this one-byte difference OR keep minio's variant local. |
| `chmod 755` guard | minio scopes `chmod 755` inside `if PUB_KEYS`; shared behavior runs unconditionally. For minio this is a behavior change (chmod runs even without keys) but matches security intent (sshd must traverse home regardless). |
| `chown` redundancy | essentials does non-recursive + recursive; shared does recursive only. Equivalent end state (recursive covers non-recursive). |

---

## 4. Test harness (implemented under tests/linkuser/)

**Harness:** builds the REAL template image, runs it detached, stubs
`wg-quick`/`iptables`/`service`/`systemctl`/`a2ensite` (log argv to `/tmp/cmdtrace.log`),
then replicates the deploy layout — copies `__common/scripts` FIRST then the template's
`Data/scripts` on top into `/var/labsdata/scripts` — runs
`bash /var/labsdata/scripts/linkuser.sh` with fake args + a tmpfs secrets file, and
dumps `cmdtrace.log`, `snapshot.log` (stat/find/sha256/sshd_config/wg0.conf/code-server)
and stdout to `tests/linkuser/out/<template>/`. The in-container `apt-get` for
`passwd` is skipped when `chpasswd` already exists (avoids a network hang).

Harness files:
- `tests/linkuser/run.sh` — as above.
- `tests/linkuser/README.md` — usage, stubs, what to compare.
- `tests/linkuser/baseline/docker_lab/` — deterministic baseline.

**Scope of runs:** full harness for `docker_lab` (baseline diff empty before AND after
the refactor). `essentials` was verified by direct exec against its real image
(`. common-ssh-home.sh` sourced; home 755 / `.ssh` 700 / keys 600). `n8n`, `minio`,
`gui_essentials` were verified with `bash -n` + the shared-block runtime proof (their
base images/toolchains are not local; full builds need network).

---

## 5. Step order, status, and rollback

Order completed (each template verified before the next):
- [x] **docker_lab** — full harness identical to baseline.
- [x] **n8n** — sources shared block; `bash -n` + shared-block proof.
- [x] **essentials** — sources shared block; real-image direct-exec proof (755/700/600).
- [x] **gui_essentials** — sources shared block (`set -e`+ERR trap safe); `bash -n`.
- [x] **minio** — shared block unconditional; `chmod 755` moved out of the `PUB_KEYS`
  guard; `printf "%b\n"`→`"%b"`; `bash -n` + review.

**Commits: not made yet** (awaiting explicit request). Planned: one file per commit —
`__common` file; `Lab.py`; `commands/lab.py` (staging ONLY the deploy hunk, leaving the
pre-existing unrelated `ssh_dir` md5→`/home/<user>` edit unstaged); then one per
template `linkuser.sh`. Never `git amend`/`git push` without explicit request.

Exit criteria per template (all met):
- `bash -n` passes on refactored `linkuser.sh`.
- Behavior-identical vs baseline (harness for docker_lab; direct-exec for essentials).
- `chmod 755` remains after `chown`, no `|| true` on that line.
- `SECRETS_FILE=${13}` tmpfs handling unchanged.
- No Dockerfile/entry.sh/labslib.sh/wg script edited.

---

## 6. Validation status

- [x] `bash -n` on all five refactored `linkuser.sh` + `common-ssh-home.sh`.
- [x] Refactor is behavior-identical for `docker_lab` (harness `diff -r` empty).
- [x] `essentials` real-image: shared block sourced (`COMMON_SSH_HOME=...` → `.` →
  `chmod 700/600/755`); home 755 / `.ssh` 700 / keys 600; empty-key case safe (0 bytes).
- [x] `chmod 755` after `chown`, no `|| true` on that line; `SECRETS_FILE=${13}` tmpfs
  handling unchanged; no Dockerfile/entry.sh/labslib.sh/wg script edited.
- [ ] `shellcheck` (not installed in this environment).
- [ ] Full-image harness for `n8n`, `minio`, `gui_essentials` (needs network builds).
- [ ] Live fresh deploy: SSH key login works + `sudo -u www-data ls /home/<user>/htdocs`.

---

## Correction to I1 (docs/lab-templates-upgrade-audit.md)

The earlier claim "home 750 blocked sshd; key login failed" is wrong. The live V1
check on essentials (sathish47) showed `.ssh` 700, `authorized_keys` 600, **login
works** — even though home was 750. `StrictModes no` is set in all templates, so sshd
does not require 755 on home for key login. The `chmod 755` fix is still correct
(defense in depth + `StrictModes yes` compatibility), but I1's root-cause claim that
"750 blocked sshd" is incorrect; 750 never blocked sshd because `StrictModes no`.
Update I1 accordingly: the fix keeps home 755 after deploy so sshd traversal works
regardless of StrictModes setting, and so `chown -R` (which doesn't change mode) is
followed by an explicit mode set.
