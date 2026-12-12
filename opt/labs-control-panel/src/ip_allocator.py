"""Pure helpers for deterministic, collision-checked IP allocation.

The tunnel IP always comes from ``ip_registry``; the Docker IP is allocated
independently on the lab network. Keeping these helpers free of Docker/Mongo
calls makes the selection rules testable without touching live state.
"""
import ipaddress
import re

_CONTAINER_RE = re.compile(r"(\S+)\s+(\d{1,3}(?:\.\d{1,3}){3})/\d+")

# Docker reserves the gateway (.1) and the orchestrator (.2) on each bridge.
RESERVED_OCTETS = (1, 2)


def validate_tunnel_ip(ip, cidr):
    """Return ``ip`` if it is inside ``cidr``, else raise ValueError."""
    if not ip:
        raise ValueError(f"no tunnel IP given for {cidr}")
    addr = ipaddress.ip_address(str(ip))
    network = ipaddress.ip_network(str(cidr), strict=False)
    if addr not in network:
        raise ValueError(f"tunnel IP {ip} is outside {cidr}")
    return str(addr)


def parse_network_containers(text):
    """Parse ``docker network inspect`` output into [(name, last_octet)]."""
    entries = []
    for name, addr in _CONTAINER_RE.findall(text or ""):
        try:
            entries.append((name, int(addr.rsplit(".", 1)[1])))
        except (ValueError, IndexError):
            continue
    return entries


def used_octets_from_network(text):
    used = set(RESERVED_OCTETS)
    used.update(octet for _name, octet in parse_network_containers(text))
    return used


def choose_free_octet(used, low=3, high=254):
    for octet in range(low, high + 1):
        if octet not in used:
            return octet
    return None


def allocate_docker_ip(prefix, network_text, instance_id, prev_ip=""):
    """Pick a Docker IP on ``prefix`` without looking at the tunnel octet.

    ``prev_ip`` is reused (sticky) when it is on this prefix and either still
    free or already owned by ``instance_id``. Returns None when exhausted.
    """
    if not prefix:
        return None
    entries = parse_network_containers(network_text)
    used = set(RESERVED_OCTETS)
    used.update(octet for _name, octet in entries)

    prev = str(prev_ip or "")
    if prev.startswith(prefix):
        try:
            prev_octet = int(prev[len(prefix):])
        except ValueError:
            prev_octet = None
        if prev_octet is not None:
            owner = next((name for name, octet in entries if octet == prev_octet), None)
            if prev_octet not in used or owner == instance_id:
                return prev

    octet = choose_free_octet(used)
    return f"{prefix}{octet}" if octet is not None else None
