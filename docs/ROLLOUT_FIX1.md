# FIX 1 — Secure WireGuard secret hand-off to lab containers

Status: code complete, tested. Not yet deployed (no push, no redeploy).

## What was broken

Two independent bugs made every lab deployed through the normal
`labsctl lab deploy` / `instance deploy` path come up **without a WireGuard
tunnel**, while the deploy still reported success:

1. The secrets file was created on the *labsctl* side with `tempfile.mkstemp()`
   and its path was passed as the 13th argument to `linkuser.sh`. No lab
   container ever had that path mounted, so `[ -r "$SECRETS_FILE" ]` always
   failed.
2. `linkuser.sh` read it with `SECRETS_FILE=$13`. In bash that is
   `${1}` followed by a literal `3` (i.e. `<username>3`), not positional 13.
   Even a correctly mounted file would have been ignored.

Both bugs were introduced with commit `2b1d1e2a` (2026-11-30) and existed from
birth. The legacy `labsctl deploy` path (used by `deploy_queue.php`) additionally
passed `LAB_PRIV_KEY` as an argv element, leaking it into `ps` /
`/proc/<pid>/cmdline`, and still used the old linkuser argument layout.

## Affected production labs (read-only count)

machine_labs with deploy/redeploy activity after `2b1d1e2a`:
**23** (one is the non-standard `deluhash1` test artifact). These labs have no
working tunnel and must be **redeployed after rollout** to pick one up.

## Changes

- New `src/secret_delivery.py`: secrets are streamed over **stdin** into a
  `0700` tmpfs directory (`/dev/shm/labs-secrets`) and a `0600` file inside it
  (`/dev/shm/labs-secrets/secrets`) with `subprocess` argv lists. Only the
  in-container path is ever on a command line. Every argv is recorded
  (secret-free) for assertions.
- `src/commands/lab.py` and `src/Lab.py`: both deploy paths now stage secrets
  via stdin, run `linkuser.sh` with an argv list, remove the file in `finally`,
  and pass the full tunnel CIDR as `${14}`.
- Both paths now **fail loudly** with `vpn_setup_failed: ...` when the private
  key or server public key is missing instead of silently skipping the tunnel.
- `_detect_vps_docker_ip` resolves the configured orchestrator, then this
  container's own hostname/identity; if neither resolves it fails the deploy
  loudly instead of guessing `docker_ip + "2"`.
- All five `linkuser.sh` templates: read `${13}`, `${14}`; `AllowedIPs` comes
  from the CIDR argument, never from the Docker IP; `TUNNEL_PREFIX` removed;
  endpoint fallbacks no longer `172.31.0.1`/`172.30.0.1`; `EXIT` trap removes
  the secrets file on success and failure.
- `src/config.py`: new `tunnel_cidr` property (explicit value, else derived
  `/16` from the legacy `tunnel_ip` prefix).
- Redaction (`src/base.py`, `labs/worker/labs_worker.py`) now strips bare
  44-char base64 WireGuard keys in addition to `*_KEY=`, password, and token
  assignments.
- `tests/test_fix1_secure_secret_delivery.py`: 15 real-runtime tests (stdin
  delivery + 0700 dir / 0600 file + key-free argv/inspect, all five templates produce
  `AllowedIPs = <cidr>` and remove the file, redaction, CIDR config).

## Rollout

1. Deploy the new code (the repo is volume-mounted live; restart the worker and
   MCP so long-running processes import the new modules).
2. Redeploy the 23 affected labs so each gets the `/dev/shm/labs-secrets`
   0700 directory (0600 file) and a `wg0` tunnel. A deploy that cannot get keys now fails with
   `vpn_setup_failed` instead of silently succeeding.
3. Verify a redeployed lab: inside the container
   `ip addr show wg0` shows `<tunnel_ip>/32`, and `wg show wg0` lists the peer.

## Rollback

Revert the FIX 1 commits (newest first), restart worker/MCP, redeploy. The
secrets file is tmpfs-only and disappears with the container; there is no
database migration to undo.

No secrets in this document.
