#!/usr/bin/env python3
"""
check_container_policy.py — Validate every lab template's docker_run against
the container policy allowlist, using the REAL server config.

Run on the server (inside Dev_lab container):
  docker exec -e PYTHONPATH=/opt/labs-control-panel Dev_lab \
    python3 /opt/labs-control-panel/scripts/check_container_policy.py

Prints a per-template PASS/RESTRICTED table and changes nothing.
"""

import json
import os
import sys

sys.path.insert(0, "/opt/labs-control-panel")

from src.config import Config
from src.container_policy import validate_docker_run
from src.tiers import is_admin_or_superuser


def check_single(template, role):
    """
    Verdict for one template + actor role, as JSON (used by the PHP early hint).

    Template-level restriction comes from the SAME shared policy as labsctl;
    the role override uses the SAME tier function. Prints a dict with
    `allowed` (bool) so PHP never keeps its own flag allowlist.
    """
    cfg = Config()
    templates_dir = cfg.templates_dir
    docker_run_global = cfg.get("docker_run", "")

    cfg_path = os.path.join(templates_dir, template, "config.json")
    if not os.path.exists(cfg_path):
        # Unknown template: labsctl will reject it later; do not block here.
        return {"template": template, "error": "template_not_found", "allowed": True}

    with open(cfg_path) as f:
        spec = json.load(f)

    docker_run = spec.get("docker_run", docker_run_global)
    if not isinstance(docker_run, str):
        docker_run = ""
    if "--add-host" not in docker_run:
        docker_run = docker_run.replace(
            "--cap-add=NET_ADMIN",
            "--add-host {vpn_domain}:{tunnel_gw} --cap-add=NET_ADMIN",
        )

    network_name = cfg.docker_network
    restricted, reason = validate_docker_run(
        docker_run,
        network_name=network_name,
        storage_path="",
        mount_target=(spec.get("storage") or {}).get("mount_target", ""),
        vpn_domain=cfg.vpn_domain,
        tunnel_gw=f"{cfg.tunnel_ip}1",
        vps_docker_ip=f"{cfg.docker_ip}2",
        image=f"{template}:lab",
    )
    allowed = (not restricted) or is_admin_or_superuser(role or "user")
    return {
        "template": template,
        "restricted": bool(restricted),
        "reason": reason,
        "role": role or "user",
        "allowed": bool(allowed),
    }


def main():
    cfg = Config()
    templates_dir = cfg.templates_dir
    docker_run_global = cfg.get("docker_run", "")

    # Templates that need privileged/extra capabilities and are therefore
    # intentionally admin-only. RESTRICTED is the correct, expected verdict.
    ADMIN_ONLY = {"docker_lab"}

    # Real server values from the live config
    network_name = cfg.docker_network
    docker_ip = cfg.docker_ip
    vpn_domain = cfg.vpn_domain
    tunnels_ip = cfg.tunnel_ip

    print(f"Config loaded: {templates_dir}/config.json")
    print(f"  docker_network = {network_name!r}")
    print(f"  docker_ip      = {docker_ip!r}")
    print(f"  vpn_domain     = {vpn_domain!r}")
    print(f"  global docker_run = {docker_run_global!r}")
    print()

    results = []
    for tmpl in sorted(os.listdir(templates_dir)):
        cfg_path = os.path.join(templates_dir, tmpl, "config.json")
        if not os.path.exists(cfg_path):
            continue

        with open(cfg_path) as f:
            spec = json.load(f)

        # Template docker_run overrides global config
        docker_run = spec.get("docker_run", docker_run_global)
        if not isinstance(docker_run, str):
            docker_run = ""

        # Build a realistic substituted mapping for value checks
        storage_path = f"/var/tomlabs/storage/samplehash/home/testuser"
        mount_target = spec.get("storage", {}).get("mount_target", "/var/labsstorage")
        mount_target = mount_target.replace("{user}", "testuser")
        vps_docker_ip = f"{docker_ip}2"
        image = f"{tmpl}:lab"
        vpn_domain = cfg.vpn_domain
        tunnel_gw = f"{tunnels_ip}1"
        host_name = f"{tmpl}.instance_id.{cfg.code_domain}"

        mapping = {
            "lab_name": f"instance_{tmpl}",
            "memory": str(spec.get("resources", {}).get("memory", "512m")),
            "cpus": str(spec.get("resources", {}).get("cpus", "0.2")),
            "pids": str(spec.get("resources", {}).get("pids_limit", 100)),
            "storage": storage_path,
            "storage_path": storage_path,
            "storage_host_path": f"/var/tomlabs/storage/samplehash",
            "mount_target": mount_target,
            "user": "testuser",
            "image": image,
            "ip": f"{docker_ip}5",
            "vps_docker_ip": vps_docker_ip,
            "tunnel_gw": tunnel_gw,
            "vpn_domain": vpn_domain,
            "host_name": host_name,
            "network_name": network_name,
        }

        # Apply --add-host override (same as labsctl _build_run_cmd)
        if "--add-host" not in docker_run:
            docker_run = docker_run.replace(
                "--cap-add=NET_ADMIN",
                f"--add-host {mapping['vpn_domain']}:{mapping['tunnel_gw']} --cap-add=NET_ADMIN",
            )

        # Form 1: placeholder-bearing template — what LabCmd validates before
        # DockerHelper applies .format(). This is the production path.
        restricted_ph, reason_ph = validate_docker_run(
            docker_run,
            network_name=network_name,
            storage_path=storage_path,
            mount_target=mount_target,
            vpn_domain=vpn_domain,
            tunnel_gw=tunnel_gw,
            vps_docker_ip=vps_docker_ip,
            image=image,
        )

        # Form 2: fully substituted command — what Challenge/Lab validate.
        substituted = docker_run
        try:
            substituted = docker_run.format(**mapping)
        except KeyError:
            pass  # unsubstituted placeholders will be flagged as restricted
        restricted_sub, reason_sub = validate_docker_run(
            substituted,
            network_name=network_name,
            storage_path=storage_path,
            mount_target=mount_target,
            vpn_domain=vpn_domain,
            tunnel_gw=tunnel_gw,
            vps_docker_ip=vps_docker_ip,
            image=image,
        )

        restricted = restricted_ph or restricted_sub
        if restricted_ph:
            reason = f"[template] {reason_ph}"
        elif restricted_sub:
            reason = f"[substituted] {reason_sub}"
        else:
            reason = ""

        status = "RESTRICTED" if restricted else "PASS"
        results.append((tmpl, status, reason, docker_run))

    print(f"{'Template':<30} {'Status':<12} Reason")
    print("-" * 100)
    for tmpl, status, reason, _cmd in results:
        expected = (tmpl in ADMIN_ONLY)
        note = " (admin-only, expected)" if (status == "RESTRICTED" and expected) else ""
        if status == "PASS":
            note = " (expected)" if expected is False else ""
        print(f"{tmpl:<30} {status:<12} {reason}{note}")

    print()
    unexpected = [
        (t, s, r) for (t, s, r, _c) in results
        if (s == "RESTRICTED") != (t in ADMIN_ONLY)
    ]
    if unexpected:
        print("MISMATCH: templates whose verdict differs from expectation:")
        for t, s, r in unexpected:
            print(f"  {t}: {s} — {r}")
        sys.exit(1)
    print("All templates match policy expectations "
          f"(admin-only restricted: {sorted(ADMIN_ONLY)}).")


if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--template" in argv:
        tpl = argv[argv.index("--template") + 1]
        role = argv[argv.index("--role") + 1] if "--role" in argv else "user"
        try:
            verdict = check_single(tpl, role)
        except Exception as exc:  # never block a deploy on the early hint
            verdict = {"template": tpl, "error": str(exc), "allowed": True}
        print(json.dumps(verdict))
        sys.exit(0)
    main()
