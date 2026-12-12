"""Secure delivery of lab credentials to a running lab container.

Secrets never touch argv, shell=True, or the container's non-tmpfs
filesystem. They are streamed over stdin into a 0700 directory on tmpfs and
a 0600 file inside it, then removed by the caller and by linkuser.sh.

Every command executed here is recorded (secrets free by construction)
so callers/tests can assert that no private key ever appears in argv.
"""
import subprocess

SECRETS_DIR = "/dev/shm/labs-secrets"
SECRETS_PATH = SECRETS_DIR + "/secrets"
_WRITE_SH = 'umask 077; mkdir -p "$1"; chmod 700 "$1"; cat > "$2"'
_REMOVE_SH = 'rm -f "$1"; rmdir "$2" 2>/dev/null || true'

_EXECUTED = []


def executed_commands():
    return [list(cmd) for cmd in _EXECUTED]


def reset_executed():
    del _EXECUTED[:]


def _run(argv, **kwargs):
    _EXECUTED.append([str(a) for a in argv])
    return subprocess.run(argv, **kwargs)


def write_container_secrets(instance_id, content):
    """Stream `content` into a 0600 file in a 0700 tmpfs directory."""
    return _run(
        ["docker", "exec", "-i", instance_id, "sh", "-c", _WRITE_SH, "_",
         SECRETS_DIR, SECRETS_PATH],
        input=content,
        capture_output=True,
        text=True,
    )


def remove_container_secrets(instance_id):
    return _run(
        ["docker", "exec", instance_id, "sh", "-c", _REMOVE_SH, "_",
         SECRETS_PATH, SECRETS_DIR],
        capture_output=True,
        text=True,
    )


def linkuser_argv(instance_id, link_script, *, username, pub_keys="",
                  docker_ip, tunnel_ip, server_pub_key, user_email,
                  vps_docker_ip, tunnel_cidr, n8n_domain=""):
    """Build the argv for linkuser.sh. $13 is the in-container secrets path,
    $14 is the full tunnel CIDR, so no secret ever rides on argv."""
    return [
        "docker", "exec", instance_id, link_script,
        username, pub_keys, docker_ip, "", "",
        tunnel_ip, server_pub_key, user_email, n8n_domain,
        vps_docker_ip, "", "", SECRETS_PATH, tunnel_cidr,
    ]


def run_linkuser(argv):
    return _run(argv, capture_output=True, text=True)
