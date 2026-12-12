# Network isolation design (labs ↔ devices ↔ labs)

Status: **design only — nothing in this document is applied.** No iptables
changes, no container changes, no deploys were performed while preparing it.

This replaces the earlier "add a few `-A FORWARD` lines" proposal with a
deterministic, atomically rebuilt chain. The earlier per-rule diff must not be
used: repeated `-A` calls drift, duplicate and leave stale accepts behind.

## Read-only facts (2026-12-12)

```
$ docker network inspect devlab_frontend --format '{{json .Options}}'
{"com.docker.network.enable_ipv4":"true","com.docker.network.enable_ipv6":"false"}

$ docker network inspect devlab_frontend --format '{{.Driver}} {{.IPAM.Config}}'
bridge [{10.20.144.0/20 invalid Prefix 10.20.144.1 map[]}]

$ docker exec Dev_lab sysctl net.bridge.bridge-nf-call-iptables
net.bridge.bridge-nf-call-iptables = 1
```

- `com.docker.network.bridge.enable_icc` is **absent**, so Docker's default
  (`true`) applies: inter-container communication on the bridge is allowed.
- `net.bridge.bridge-nf-call-iptables = 1` means bridged IPv4 traffic is
  evaluated by the `FORWARD` chain.
- The live `FORWARD` policy is `ACCEPT`, with only a source-independent
  `-d 10.20.209.0/24 -i wg0 -j DROP` and accepts for `wg0→eth1`,
  `wg0→eth2`, `eth2→wg0`, `wg0→wg0` plus a rule for a bridge device that does
  not exist in this namespace. There is no `br→br` drop.

### Can two labs reach each other's Docker IP today?

**Yes.** Both labs are endpoints of the same `devlab_frontend` bridge
(`10.20.144.0/20`), so their traffic is switched at L2. `enable_icc` is not
disabled, so Docker does not add an isolation drop for peer bridge traffic,
and `FORWARD` (which bridged traffic traverses because
`bridge-nf-call-iptables=1`) has no blanket `br→br` rule and a policy of
`ACCEPT`. A lab can therefore reach another lab's `10.20.144.x` directly
(and, with the current wg0 rules, also through its tunnel address).

Disabling ICC (`com.docker.network.bridge.enable_icc=false`) is not a
sufficient fix by itself: it is network-wide (it would also block legitimate
inter-service traffic), it only affects newly created endpoints, and it does
not express ownership. It can be a defence-in-depth layer, not the policy.



## Interim live-state caveats (read-only, pre-rollout)

Live facts confirmed on the running `Dev_lab`/`devlab_frontend`:

- Labs can reach each other's Docker IP today, and reach the orchestrator at
  `10.20.144.2` (`Dev_lab`) directly: both are endpoints of the same
  `devlab_frontend` bridge (`10.20.144.0/20`) with `enable_icc` effectively
  `true` and no `br→br` isolation rule.
- The labsctl container (the orchestrator engine) runs inside `Dev_lab` on
  `127.0.0.1:27017` with `NET_ADMIN`/`NET_RAW` capabilities, so an escape
  from a lab through shared bridge adjacency reaches engine bookkeeping
  directly.

These are not design requirements; they are observations used to scope the
rollout blast radius. Until the isolation chain is deployed, the defensive
mitigations are:

1. **`enable_icc=false` on `devlab_frontend`** (defence-in-depth only — it is
   network-wide, applies to new endpoints, and does not express ownership; use
   it alongside per-owner policy, not instead of it).
2. **Per-owner Docker networks** so labs from different owners never share a
   bridge at L2.
3. **`net.ipv4.ping_group_range = 0 0`** sysctl so unprivileged tunnel
   clients lose `NET_RAW` for ICMP, shrinking the raw-socket attack surface
   on shared interfaces.


## Goals

1. A VPN client may reach only its own lab(s) and the platform endpoints it
   needs — never another tenant's lab.
2. A lab may reach its own gateway/services and, where the template requires
   it, its own VPN client — never another lab.
3. Policy is declarative and rebuilt as a unit, so a crash, partial apply or
   process restart cannot leave a half-applied ruleset.
4. The rules apply on `wg0 → devlab_frontend` (the real lab interface), not
   the `eth0` fallback that currently misidentifies the path.

## Chain layout

Use one chain, `LABS_ISOLATION`, jumped to from `FORWARD` **before** any
accept rules:

```
-F LABS_ISOLATION
-A LABS_ISOLATION -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
# 1. per-lab destination allows (tunnel IP -> that lab's docker IP)
# 2. source-aware owner policy (ipset, see below)
# 3. platform endpoints a lab may need (DNS, gateway services)
# 4. final isolation
-A LABS_ISOLATION -i wg0 -o wg0 -j DROP
-A LABS_ISOLATION -i wg0 -o devlab_frontend -j DROP
-A LABS_ISOLATION -i devlab_frontend -o wg0 -j DROP
-A LABS_ISOLATION -j RETURN
```

`FORWARD` gets exactly one jump: `-I FORWARD 1 -j LABS_ISOLATION`. The chain
is rebuilt with a single `iptables-restore --noflush` payload that contains
`*filter` and the complete `LABS_ISOLATION` definition; `--noflush` preserves
unrelated chains (Docker's, WireGuard's), and the single restore call is the
atomic swap. Never append rules one at a time.

## Source-aware policy: two options

### A. ipset per owner (precise, recommended)

`ipset` sets keyed by owner (e.g. `owner_<user_id>`) contain that owner's lab
tunnel IPs and device tunnel IPs. Rules:

```
-A LABS_ISOLATION -m set --match-set owner_<id> src \
                  -m set --match-set owner_<id> dst -j ACCEPT
```

Ownership is resolved from `machine_labs`/`ip_registry` at rebuild time, so a
lab move or a new device only changes set membership, not the ruleset.

Tradeoffs:
- two sets per owner (`src` and `dst` lookups share the same set; a single
  set is enough), plus one `ipset` entry per address;
- set updates are separate kernel transactions (`ipset add/del`) and must be
  serialised with the restore; stale sets must be removed on user deletion;
- `ipset` must be present in the namespace that owns `FORWARD` (it is on
  modern kernels; verify before rollout);
- more moving parts than static subnets, but the only option that actually
  encodes "same owner".

### B. Split lab/device ranges (simple, coarse)

Reserve disjoint tunnel subranges, e.g. labs in `172.31.0.0/17` and user
devices in `172.31.128.0/17`, then write static `-s <device-range> -d
<lab-range>` / `-d <device-range>` rules. No ipset, trivial to audit.

Tradeoffs:
- it cannot distinguish two labs of the same or different owners inside the
  lab range; all labs in a range can reach each other unless paired with
  per-lab `/32` accepts and a final drop;
- requires changing the allocator (and migrating existing addresses) to keep
  the split forever;
- coarse and brittle if a lab or device is re-IPed across the boundary.

Use B only as a stopgap; A is the target.

Per-lab destination allows are still required in both options: for each
running lab, `-i wg0 -d <tunnel_ip>/32 -j ACCEPT` (and the reverse only for
established/related), so a client reaches its lab but not a peer's.

## `detect_bridge` fix

Current behaviour (`BaseOrchestrator.detect_bridge`) tries the Docker bridge
name, then `br-<id>`, and finally falls back to `eth0`. In this deployment the
labs are on `devlab_frontend` = `eth2` (`10.20.144.2/20`); `eth0` is
`tomweb_services`, so routes and rules built for `eth0` are dead or point at
the wrong path.

Fix: resolve the interface that owns the Docker network's gateway/subnet
(`docker network inspect … .IPAM.Config[0].Gateway`, then match it with
`ip -o -4 addr show`); prefer `com.docker.network.bridge.name` when present.
If neither resolves, **fail the operation loudly** — never guess `eth0`.
Add a unit test that a network whose gateway is on `eth2` resolves to `eth2`,
and that an unresolvable network raises instead of returning `eth0`.

## Reapply at container/start boundaries

The chain is derived state and must be rebuilt whenever the inputs change:

- on boot, after `wg0` and the Docker network exist (systemd ordering:
  `network.target docker.service wg-quick@wg0.service` → isolation unit);
- after `docker network create`/recreate or a daemon restart (Docker
  re-inserts its own `FORWARD` jumps; our `-I FORWARD 1` must be re-asserted);
- on lab deploy/remove (destination `/32` allows and set membership change);
- periodically (or on Docker events) as a reconcile safety net.

The rebuild script is idempotent: it flushes and repopulates
`LABS_ISOLATION`, re-asserts the single `FORWARD` jump, and exits non-zero if
`iptables-restore` fails. It must never fall back to appending individual
rules.

## Verification (read-only, before any apply)

1. `iptables -S LABS_ISOLATION` after a dry-run restore in a throwaway
   netns — expected chain shape above, no duplicates.
2. `ipset list` shows exactly the current owners/addresses.
3. With two throwaway labs on a throwaway bridge: same-owner reachable,
   cross-owner dropped; VPN client reaches its lab only.
4. Confirm `detect_bridge` returns `eth2` for `devlab_frontend` in `Dev_lab`.

Do not run verification against the production `devlab_frontend` network or
existing labs.
