#!/usr/bin/env python3
"""
FIX 1: WireGuard secrets are handed to lab containers without ever touching
argv, a shell string, or the container's non-tmpfs filesystem.

Real runtime only:
  * an actual throwaway container receives secrets over stdin into
    /dev/shm/labs-secrets (mode 0600) and the private key is absent from both
    the recorded command list and `docker inspect` Args;
  * all five shipped linkuser.sh templates, run for real, read ${13}/${14},
    write `AllowedIPs = <TUNNEL_CIDR>` and remove the secrets file at exit;
  * redaction strips bare 44-char WG keys and LAB_PRIV_KEY= values.

Run inside Dev_lab:
  docker exec -w /opt/labs-control-panel Dev_lab \
    python3 tests/test_fix1_secure_secret_delivery.py
"""

import base64
import json
import os
import subprocess
import sys
import unittest
import uuid

sys.path.insert(0, "/opt/labs-control-panel")

from src import secret_delivery
from src.base import redact_secrets
from src.config import Config

TEMPLATES = ("essentials", "gui_essentials", "docker_lab", "minio", "n8n")
SCRIPT_DIR = "/opt/labs-control-panel/lab-templates/{}/Data/scripts/linkuser.sh"
TUNNEL_CIDR = "172.31.7.0/16"
TUNNEL_IP = "172.31.0.5"
VPS_IP = "10.20.144.2"
PRIV_KEY = base64.b64encode(b"x" * 32).decode()


def _docker(*args, **kwargs):
    return subprocess.run(["docker", *args], capture_output=True, text=True, **kwargs)


class SecureSecretDeliveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name = f"labs_fix1_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        r = _docker("run", "-d", "--name", cls.name, "alpine:latest", "sleep", "600")
        if r.returncode != 0:
            raise RuntimeError(f"could not start throwaway container: {r.stderr}")
        secret_delivery.reset_executed()

    @classmethod
    def tearDownClass(cls):
        _docker("rm", "-f", cls.name)

    def _exec(self, *args, **kwargs):
        return _docker("exec", self.name, *args, **kwargs)

    # ── delivery ────────────────────────────────────────────────
    def test_stdin_delivery_is_tmpfs_0700_dir_0600_file_and_key_free(self):
        content = (
            f"CODE_PASS=CodePass123\n"
            f"LAB_PRIV_KEY={PRIV_KEY}\n"
            f"SU_PASS=SuPass123\n"
            f"VNC_PASS=VncPass123\n"
        )
        w = secret_delivery.write_container_secrets(self.name, content)
        self.assertEqual(w.returncode, 0, w.stderr)

        dmode = self._exec("stat", "-c", "%a", secret_delivery.SECRETS_DIR)
        self.assertEqual(dmode.stdout.strip(), "700", dmode.stderr)
        mode = self._exec("stat", "-c", "%a", secret_delivery.SECRETS_PATH)
        self.assertEqual(mode.stdout.strip(), "600", mode.stderr)

        read = self._exec("cat", secret_delivery.SECRETS_PATH)
        self.assertIn(PRIV_KEY, read.stdout)
        self.assertIn("CODE_PASS=CodePass123", read.stdout)

        # Recorded commands (write + inspect) must never carry the key.
        for cmd in secret_delivery.executed_commands():
            self.assertNotIn(PRIV_KEY, " ".join(cmd))
        inspected = _docker("inspect", "--format", "{{json .Args}}", self.name)
        self.assertNotIn(PRIV_KEY, inspected.stdout)

        rm = secret_delivery.remove_container_secrets(self.name)
        self.assertEqual(rm.returncode, 0, rm.stderr)
        gone = self._exec("test", "-e", secret_delivery.SECRETS_PATH)
        self.assertNotEqual(gone.returncode, 0, "secrets file must be removed")
        dirgone = self._exec("test", "-e", secret_delivery.SECRETS_DIR)
        self.assertNotEqual(dirgone.returncode, 0, "secrets directory must be removed")

    def test_linkuser_argv_has_cidr_and_no_secret(self):
        argv = secret_delivery.linkuser_argv(
            self.name, "/tmp/linkuser.sh",
            username="alice", docker_ip="10.20.144.9",
            tunnel_ip=TUNNEL_IP, server_pub_key="SERVERPUB",
            user_email="alice@example.com", vps_docker_ip=VPS_IP,
            tunnel_cidr=TUNNEL_CIDR,
        )
        self.assertEqual(argv[16], secret_delivery.SECRETS_PATH)
        self.assertEqual(argv[17], TUNNEL_CIDR)
        self.assertEqual(argv[13], VPS_IP)
        self.assertNotIn(PRIV_KEY, " ".join(argv))

    # ── redaction ───────────────────────────────────────────────
    def test_redaction_catches_bare_and_assigned_keys(self):
        assigned = redact_secrets(f"LAB_PRIV_KEY={PRIV_KEY}")
        self.assertNotIn(PRIV_KEY, assigned)
        self.assertIn("<redacted>", assigned)

        bare = redact_secrets(f"key is {PRIV_KEY} ok")
        self.assertNotIn(PRIV_KEY, bare)
        self.assertIn("<redacted-wg-key>", bare)


class RealLinkuserTemplatesTest(unittest.TestCase):
    """Run the shipped linkuser.sh scripts for real in a throwaway Ubuntu.

    They fail later at wg-quick/sudo/apache (not installed), which is fine:
    the WG config is written before that and the EXIT trap must still fire.
    """

    @classmethod
    def setUpClass(cls):
        cls.name = f"labs_fix1_lu_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        r = _docker("run", "-d", "--name", cls.name, "ubuntu:22.04", "sleep", "900")
        if r.returncode != 0:
            raise RuntimeError(f"could not start throwaway container: {r.stderr}")
        _docker(
            "exec", cls.name, "bash", "-c",
            "mkdir -p /etc/sudoers.d /etc/ssh /etc/apache2/sites-available "
            "/var/www/html /etc/wireguard && touch /etc/ssh/sshd_config && "
            "printf '#!/bin/sh\\nexit 0\\n' > /usr/local/bin/systemctl && "
            "chmod +x /usr/local/bin/systemctl",
        )
        for t in TEMPLATES:
            cp = _docker("cp", SCRIPT_DIR.format(t), f"{cls.name}:/tmp/{t}.sh")
            if cp.returncode != 0:
                raise RuntimeError(f"docker cp failed for {t}: {cp.stderr}")

    @classmethod
    def tearDownClass(cls):
        _docker("rm", "-f", cls.name)

    def _run_template(self, template, vps_ip=VPS_IP):
        content = (
            f"CODE_PASS=CodePass123\n"
            f"LAB_PRIV_KEY={PRIV_KEY}\n"
            f"SU_PASS=SuPass123\n"
            f"VNC_PASS=\n"
        )
        secret_delivery.write_container_secrets(self.name, content)
        username = "labuser" + template.replace("_", "")[:8]
        run = _docker(
            "exec", self.name, "bash", "-c",
            f"timeout 30 bash /tmp/{template}.sh {username} '' 10.20.144.9 '' '' "
            f"{TUNNEL_IP} SERVERPUB test@example.com '' {vps_ip} '' '' "
            f"{secret_delivery.SECRETS_PATH} {TUNNEL_CIDR}",
        )
        # Non-zero/timeout is expected (wg-quick/sudo/apache absent).
        self.assertIn(run.returncode, (0, 1, 2, 124, 127), run.stderr)

        conf = _docker("exec", self.name, "cat", "/etc/wireguard/wg0.conf")
        self.assertEqual(conf.returncode, 0, f"{template}: no wg0.conf\n{run.stderr}")
        self.assertIn(f"AllowedIPs = {TUNNEL_CIDR}", conf.stdout)
        self.assertIn(f"Endpoint = {vps_ip}:51820", conf.stdout)
        self.assertIn(f"Address = {TUNNEL_IP}/32", conf.stdout)
        self.assertNotIn("TUNNEL_PREFIX", conf.stdout)
        # Positional 10 must be the 10th arg, not <arg1> + "0".
        self.assertNotIn(f"Endpoint = {username}0:", conf.stdout)

        present = _docker("exec", self.name, "test", "-e", secret_delivery.SECRETS_PATH)
        self.assertNotEqual(present.returncode, 0, f"{template}: secrets file survived")
        dirpresent = _docker("exec", self.name, "test", "-e", secret_delivery.SECRETS_DIR)
        self.assertNotEqual(dirpresent.returncode, 0, f"{template}: secrets directory survived")

        _docker("exec", self.name, "rm", "-f", "/etc/wireguard/wg0.conf")
        return conf.stdout

    def test_essentials(self):
        self._run_template("essentials")

    def test_gui_essentials(self):
        self._run_template("gui_essentials")

    def test_docker_lab(self):
        self._run_template("docker_lab")

    def test_minio(self):
        self._run_template("minio")

    def test_n8n(self):
        self._run_template("n8n")

    def test_vps_docker_ip_is_tenth_argument(self):
        distinctive = "10.99.99.99"
        for template in TEMPLATES:
            conf = self._run_template(template, vps_ip=distinctive)
            self.assertIn(f"Endpoint = {distinctive}:51820", conf, template)


class TunnelCidrConfigTest(unittest.TestCase):
    def setUp(self):
        self.cfg = Config()
        self.original = self.cfg._data

    def tearDown(self):
        self.cfg._data = self.original

    def test_derived_from_legacy_prefix(self):
        self.cfg._data = {"tunnel_ip": "172.40.9."}
        self.assertEqual(self.cfg.tunnel_cidr, "172.40.0.0/16")

    def test_explicit_override(self):
        self.cfg._data = {"tunnel_cidr": "172.31.4.0/22"}
        self.assertEqual(self.cfg.tunnel_cidr, "172.31.4.0/22")

    def test_noncanonical_override_is_canonicalised(self):
        self.cfg._data = {"tunnel_cidr": "172.31.4.9/22"}
        self.assertEqual(self.cfg.tunnel_cidr, "172.31.4.0/22")

    def test_live_style_values_canonicalise_to_slash16(self):
        self.cfg._data = {
            "tunnel_ip": "172.31.0.",
            "docker_ip": "10.20.144.",
            "orchestrator_container": "Dev_lab",
        }
        self.assertEqual(self.cfg.tunnel_cidr, "172.31.0.0/16")

    def test_config_example_derives_canonical_cidr(self):
        path = "/opt/labs-control-panel/config.example.json"
        with open(path) as f:
            self.cfg._data = json.load(f)
        self.assertEqual(self.cfg.tunnel_cidr, "172.30.0.0/16")


class NoVpnTemplateTest(unittest.TestCase):
    def _spec(self, name):
        path = f"/opt/labs-control-panel/lab-templates/{name}/config.json"
        with open(path) as f:
            return json.load(f)

    def test_challenge_templates_do_not_require_vpn(self):
        from src.commands.lab import vpn_required
        for name in ("sql_injection", "flask_server_side_injection"):
            self.assertFalse(vpn_required(self._spec(name)), name)

    def test_vpn_templates_require_vpn(self):
        from src.commands.lab import vpn_required
        for name in ("essentials", "docker_lab", "gui_essentials", "minio", "n8n"):
            self.assertTrue(vpn_required(self._spec(name)), name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
