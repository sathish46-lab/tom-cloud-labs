"""
Container policy: single source of truth for docker-run flag validation.

Used by labsctl (commands/lab.py, Lab.py, Challenge.py). No MCP dependency.
Fail-closed: any parse error, unknown flag, or disallowed value → restricted.
"""

from __future__ import annotations

import shlex
from typing import Dict, Tuple, Any, Optional

# ── Allowlist constants ──────────────────────────────────────────────

# Standalone flags (no value) that are always safe.
ALLOWLIST_FLAGS = frozenset({"--detach", "docker", "run"})

# Flag names that take a value (two-token form: --flag value).
ALLOWLIST_FLAG_NAMES = frozenset({
    "--name", "--memory", "--cpus", "--ip", "--hostname", "--network",
    "-e", "--env", "--sysctl", "--cap-add", "--device", "--pids-limit",
    "--add-host",
})

# Per-flag value constraints: flag name → required value.
# If a flag is in this map, its value must match exactly.
ALLOWLIST_VALUES = {
    "--cap-add": "NET_ADMIN",
    "--device": "/dev/net/tun",
    "--sysctl": "net.ipv6.conf.all.disable_ipv6=1",
}

# Flags accepted in --flag=value form with any value.
ALLOWLIST_EQ_FLAGS = frozenset({
    "--name", "--memory", "--cpus", "--ip", "--hostname", "--add-host",
})


def _matches(value: str, real: str, *placeholders: str) -> bool:
    """
    True if value equals the real substituted value OR one of the canonical
    placeholder tokens the caller substitutes.

    Callers validate the command BEFORE DockerHelper applies ``.format()``,
    so constrained values may still be in ``{name}`` form. Accepting only the
    exact canonical placeholder (e.g. ``{network_name}``) keeps the check
    strict: a template cannot smuggle a different value through.
    """
    if value == real:
        return True
    for ph in placeholders:
        if value == ph:
            return True
    return False



def validate_docker_run(
    docker_run: str,
    *,
    network_name: str,
    storage_path: str,
    mount_target: str,
    vpn_domain: str,
    tunnel_gw: str,
    vps_docker_ip: str,
    image: str,
) -> Tuple[bool, str]:
    """
    Validate the FINAL docker run command string (after all placeholder
    substitution) against the allowlist.

    Returns (restricted: bool, reason: str). Fail-closed: on parse errors
    or any disallowed token/value, returns (True, reason).

    Value constraints (checked on substituted values; the canonical
    placeholder token for the same field is also accepted because callers
    validate before DockerHelper applies ``.format()``):
      * --network must equal network_name (or {network_name})
      * -v source must equal storage_path (or {storage}/{storage_path});
        dest must equal mount_target (or {mount_target})
      * -e / --env key must be VPS_DOCKER_IP with value vps_docker_ip
        (or {vps_docker_ip})
      * --cap-add must be NET_ADMIN
      * --device must be /dev/net/tun
      * --sysctl must be net.ipv6.conf.all.disable_ipv6=1
      * positional image must equal image (or {image})
    """
    if not docker_run:
        return False, ""
    if not isinstance(docker_run, str):
        return True, f"docker_run is not a string: {type(docker_run).__name__}"

    try:
        tokens = shlex.split(docker_run)
    except Exception as e:
        return True, f"docker_run unparseable: {e}"

    i = 0
    while i < len(tokens):
        tok = tokens[i]

        # Standalone safe flags
        if tok in ALLOWLIST_FLAGS:
            i += 1
            continue

        if tok in ("docker", "run"):
            i += 1
            continue

        # Two-token flag+value pairs
        if tok in ALLOWLIST_FLAG_NAMES and i + 1 < len(tokens):
            val = tokens[i + 1]
            if tok in ALLOWLIST_VALUES:
                if val != ALLOWLIST_VALUES[tok]:
                    return True, f"restricted value for {tok}: {val}"
            if tok == "--network" and not _matches(val, network_name, "{network_name}"):
                return True, f"restricted network: {val} (expected {network_name})"
            if tok in ("-e", "--env"):
                # Only -e VPS_DOCKER_IP=<value> is allowed
                if "=" not in val:
                    return True, f"restricted env: {val} (expected KEY=VALUE)"
                key, value = val.split("=", 1)
                if key != "VPS_DOCKER_IP":
                    return True, f"restricted env key: {key} (only VPS_DOCKER_IP allowed)"
                if not _matches(value, vps_docker_ip, "{vps_docker_ip}"):
                    return True, f"restricted env value: {value} (expected {vps_docker_ip})"
            i += 2
            continue

        # --flag=value form
        if tok.startswith("--") and "=" in tok:
            key, val = tok.split("=", 1)
            if key in ALLOWLIST_VALUES:
                if val != ALLOWLIST_VALUES[key]:
                    return True, f"restricted value for {key}: {val}"
                i += 1
                continue
            if key in ALLOWLIST_EQ_FLAGS:
                i += 1
                continue
            return True, f"restricted flag: {tok}"

        # -v {storage}:{mount_target} only — source must equal storage_path,
        # destination must equal mount_target.
        if tok == "-v" and i + 1 < len(tokens):
            mount_val = tokens[i + 1]
            if ":" not in mount_val:
                return True, f"restricted volume mount: {mount_val} (expected src:dest)"
            src, dest = mount_val.split(":", 1)
            if not _matches(src, storage_path, "{storage}", "{storage_path}"):
                return True, f"restricted volume source: {src} (expected {storage_path})"
            if not _matches(dest, mount_target, "{mount_target}"):
                return True, f"restricted volume dest: {dest} (expected {mount_target})"
            i += 2
            continue

        # Image positional argument (last token, does not start with -)
        if i == len(tokens) - 1 and not tok.startswith("-"):
            if not _matches(tok, image, "{image}"):
                return True, f"restricted image: {tok} (expected {image})"
            i += 1
            continue

        # --privileged is always restricted
        if tok == "--privileged":
            return True, "privileged mode not allowed"

        # Anything else starting with -- is restricted
        if tok.startswith("--"):
            return True, f"restricted flag: {tok}"

        # Placeholder tokens that weren't substituted are unsafe in final cmd
        if tok.startswith("{") and tok.endswith("}"):
            return True, f"unsubstituted placeholder: {tok}"

        # Any other token is restricted
        return True, f"restricted token: {tok}"

    return False, ""


__all__ = [
    "validate_docker_run",
    "ALLOWLIST_FLAGS",
    "ALLOWLIST_FLAG_NAMES",
    "ALLOWLIST_VALUES",
    "ALLOWLIST_EQ_FLAGS",
]
