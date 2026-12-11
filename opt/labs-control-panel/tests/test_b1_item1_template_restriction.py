"""
Tests for B1 item 1: Container policy template restriction.

Validation lives in src.container_policy.validate_docker_run — a single
allowlist that every labsctl deploy/start/resume path funnels through:
  commands/lab.py (LabCmd), Lab.py (legacy deploy), Challenge.py.

Rule-based: parse docker_run, deny unless every flag/value is in the
allowlist (--cap-add=NET_ADMIN, --device=/dev/net/tun, --sysctl
net.ipv6.conf.all.disable_ipv6=1, -v storage:mount_target, -e
VPS_DOCKER_IP=..., --network <configured>). Both the placeholder-bearing
template (what LabCmd validates) and the fully substituted command are
accepted; a template cannot smuggle a different value via a placeholder.

Non-admin users are refused with {reason: "template_restricted"}; admin and
superuser override.

Run inside the Dev_lab container:
  docker exec -e PYTHONPATH=/opt/labs-control-panel \
    -w /opt/labs-control-panel Dev_lab \
    python3 tests/test_b1_item1_template_restriction.py
"""

import sys
import json
import os
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, "/opt/labs-control-panel")

from src.config import Config
from src.container_policy import validate_docker_run


# ── Helpers ──────────────────────────────────────────────────────────

REAL_CONFIG = Config()  # loads /opt/labs-control-panel/config.json inside container
REAL_DOCKER_RUN = REAL_CONFIG.get("docker_run", "")
TEMPLATES_DIR = REAL_CONFIG.get("templates_dir", "/opt/labs-control-panel/lab-templates")

NETWORK = REAL_CONFIG.get("docker_network_name", "bridge")
STORAGE = "/var/tomlabs/storage/hash/home/user1"
MOUNT_TARGET = "/home/user1"
VPN_DOMAIN = REAL_CONFIG.get("vpn_domain", "vpn.dev.tomweb.in")
TUNNEL_GW = "172.31.0.1"
VPS_DOCKER_IP = "10.20.144.2"

# A fully allowlisted command with placeholders, mirroring the global config.
VALID_CMD = (
    "docker run --detach --name {lab_name} --memory='{memory}' --cpus='{cpus}' "
    "--network {network_name} --ip {ip} --cap-add=NET_ADMIN "
    "--device=/dev/net/tun --sysctl net.ipv6.conf.all.disable_ipv6=1 "
    "-v {storage}:{mount_target} --hostname {host_name} "
    "-e VPS_DOCKER_IP={vps_docker_ip} {image}"
)


def validate(cmd, image="essentials:lab", network=NETWORK,
             storage=STORAGE, mount_target=MOUNT_TARGET,
             vpn_domain=VPN_DOMAIN, tunnel_gw=TUNNEL_GW,
             vps_docker_ip=VPS_DOCKER_IP):
    """Call validate_docker_run with realistic server values."""
    return validate_docker_run(
        cmd,
        network_name=network,
        storage_path=storage,
        mount_target=mount_target,
        vpn_domain=vpn_domain,
        tunnel_gw=tunnel_gw,
        vps_docker_ip=vps_docker_ip,
        image=image,
    )


def load_real_template(template_name):
    """Load a real template config.json from lab-templates/."""
    path = os.path.join(TEMPLATES_DIR, template_name, "config.json")
    with open(path) as f:
        return json.load(f)


def real_template_cmd(template_name):
    """Return (placeholder-bearing docker_run, image) for a real template."""
    spec = load_real_template(template_name)
    docker_run = spec.get("docker_run", REAL_DOCKER_RUN)
    if not isinstance(docker_run, str):
        docker_run = ""
    if "--add-host" not in docker_run:
        docker_run = docker_run.replace(
            "--cap-add=NET_ADMIN",
            f"--add-host {VPN_DOMAIN}:{TUNNEL_GW} --cap-add=NET_ADMIN",
        )
    return docker_run, f"{template_name}:lab"


def make_mock_db(role="user", fail_lookup=False):
    """Build a mock DB. fail_lookup=True makes users.find_one raise."""
    db = MagicMock()
    if fail_lookup:
        db.users.find_one.side_effect = Exception("DB connection lost")
    else:
        db.users.find_one.return_value = {"role": role}
    return db


def make_cmd(db=None, cfg=None):
    """Create a LabCmd instance with mocked db/cfg, bypassing __init__."""
    from src.commands.lab import LabCmd
    cmd = LabCmd.__new__(LabCmd)
    cmd.db = db if db is not None else make_mock_db("user")
    cmd.mongo_client = None
    if cfg is None:
        cfg = MagicMock()
        cfg.templates_dir = TEMPLATES_DIR
        cfg.docker_network = NETWORK
        cfg.docker_ip = "10.20.144.2"
        cfg.tunnels_ip = "172.31.0.2"
        cfg.vpn_domain = VPN_DOMAIN
        cfg.code_domain = "tomweb.shop"
        cfg.orchestrator_container = "labs_frontend"
        cfg.docker_run = REAL_DOCKER_RUN
        cfg.get = lambda k, default=None: {
            "docker_run": REAL_DOCKER_RUN,
            "templates_dir": TEMPLATES_DIR,
        }.get(k, default)
    cmd.cfg = cfg
    return cmd


def make_lab_data(template_name="essentials", status="stopped", username="user1", role="user"):
    return {
        "instance_hash": "a" * 32,
        "username": username,
        "email": f"{username}@example.com",
        "user_id": username,
        "role": role,
        "status": status,
        "template_name": template_name,
        "lab_type": template_name,
    }


# ── Core validation ──────────────────────────────────────────────────

class TestContainerPolicy(unittest.TestCase):

    def test_valid_placeholder_cmd_allowed(self):
        """The allowlisted template command (with placeholders) is allowed."""
        restricted, reason = validate(VALID_CMD)
        self.assertFalse(restricted, f"Expected allowed, got: {reason}")
        print("PASS: valid placeholder command allowed")

    def test_valid_substituted_cmd_allowed(self):
        """The same command fully substituted is allowed."""
        subst = VALID_CMD.format(
            lab_name="a" * 32, memory="512m", cpus="0.2", network_name=NETWORK,
            ip="10.20.144.5", storage=STORAGE, mount_target=MOUNT_TARGET,
            host_name="essentials.a.tomweb.shop", vps_docker_ip=VPS_DOCKER_IP,
            image="essentials:lab",
        )
        restricted, reason = validate(subst, image="essentials:lab")
        self.assertFalse(restricted, f"Expected allowed, got: {reason}")
        print("PASS: valid substituted command allowed")

    def test_all_real_templates_policy(self):
        """Real templates: admin-only ones restricted, the rest allowed."""
        admin_only = {"docker_lab"}
        checked = 0
        for tmpl in sorted(os.listdir(TEMPLATES_DIR)):
            if not os.path.exists(os.path.join(TEMPLATES_DIR, tmpl, "config.json")):
                continue
            checked += 1
            cmd, image = real_template_cmd(tmpl)
            restricted, reason = validate(cmd, image=image)
            if tmpl in admin_only:
                self.assertTrue(
                    restricted, f"{tmpl} is admin-only and must be restricted for a normal user"
                )
            else:
                self.assertFalse(restricted, f"{tmpl} should be allowed, got: {reason}")
        self.assertGreater(checked, 0)
        print(f"PASS: all {checked} real templates match policy (admin-only: {sorted(admin_only)})")

    def test_docker_lab_real_config_restricted(self):
        """docker_lab ships --privileged (DinD needs it) → restricted for normal users."""
        cmd, image = real_template_cmd("docker_lab")
        self.assertIn("--privileged", cmd)
        restricted, reason = validate(cmd, image=image)
        self.assertTrue(restricted)
        self.assertIn("privileged", reason)
        print("PASS: real docker_lab config restricted (admin-only)")

    def test_empty_and_none_allowed(self):
        """Empty / None docker_run → allowed (nothing to restrict)."""
        for cmd in ("", None):
            restricted, reason = validate(cmd)
            self.assertFalse(restricted, f"{cmd!r} should be allowed, got: {reason}")
        print("PASS: empty/None allowed")

    def test_non_string_refused(self):
        """Non-string docker_run → refused (fail closed)."""
        restricted, reason = validate(123)
        self.assertTrue(restricted)
        print("PASS: non-string docker_run refused")

    def test_unparsable_refused(self):
        """Unbalanced quotes → refused (fail closed)."""
        restricted, reason = validate('docker run --detach --name "unclosed')
        self.assertTrue(restricted)
        self.assertIn("unparseable", reason)
        print("PASS: unparsable command refused")

    # ---- Adversarial flag forms ----

    def _insert(self, extra):
        """Insert an extra token right after `docker run`."""
        return VALID_CMD.replace("docker run ", f"docker run {extra} ", 1)

    def test_adversarial_flags_denied(self):
        """A wide matrix of dangerous flag forms is refused."""
        cases = [
            "--privileged",
            "--privileged=true",
            "--net host",
            "--net=host",
            "--network=host",
            "--pid host",
            "--pid=host",
            "--ipc host",
            "--ipc=host",
            "--volume /:/host",
            "-v /:/host",
            "-v /var/run/docker.sock:/var/run/docker.sock",
            "--mount type=bind,source=/etc,target=/etc",
            "--cap-add ALL",
            "--cap-add=SYS_ADMIN",
            "--device /dev/sda",
            "--device=/dev/sda",
            "--security-opt seccomp=unconfined",
            "-u root",
            "--user 0",
            "--user=0",
            "--userns host",
            "--uts host",
            "--cgroupns host",
        ]
        for extra in cases:
            restricted, reason = validate(self._insert(extra))
            self.assertTrue(restricted, f"{extra!r} should be restricted but was allowed")
        print(f"PASS: {len(cases)} adversarial flag forms denied")

    def test_extra_capability_denied(self):
        """Adding a second capability beyond NET_ADMIN is refused."""
        cmd = self._insert("--cap-add net_admin --cap-add sys_ptrace")
        restricted, reason = validate(cmd)
        self.assertTrue(restricted)
        print("PASS: extra capability denied")

    def test_wrong_value_constraints_denied(self):
        """Correct flag names with attacker-controlled values are refused."""
        # Wrong network
        bad = VALID_CMD.replace("--network {network_name}", "--network attacker_net")
        self.assertTrue(validate(bad)[0])
        # Correct network placeholder token is fine; a different placeholder is not
        bad2 = VALID_CMD.replace("--network {network_name}", "--network {lab_name}")
        self.assertTrue(validate(bad2)[0])
        # Wrong volume source
        bad3 = VALID_CMD.replace("-v {storage}:{mount_target}", "-v /host/secret:{mount_target}")
        self.assertTrue(validate(bad3)[0])
        # Wrong env value
        bad4 = VALID_CMD.replace("VPS_DOCKER_IP={vps_docker_ip}", "VPS_DOCKER_IP=1.2.3.4")
        self.assertTrue(validate(bad4)[0])
        # Wrong env key
        bad5 = VALID_CMD.replace("VPS_DOCKER_IP=", "EVIL_KEY=")
        self.assertTrue(validate(bad5)[0])
        # Wrong image
        bad6 = VALID_CMD.replace("{image}", "evil:latest")
        self.assertTrue(validate(bad6, image="essentials:lab")[0])
        print("PASS: wrong value constraints denied")


# ── _check_template_restriction (role gate) ──────────────────────────

class TestRestrictionGate(unittest.TestCase):

    PRIV_CMD = "docker run --privileged --detach --name x {image}"

    def _mapping(self):
        return {
            "storage": STORAGE,
            "mount_target": MOUNT_TARGET,
            "vpn_domain": VPN_DOMAIN,
            "tunnel_gw": TUNNEL_GW,
            "vps_docker_ip": VPS_DOCKER_IP,
            "image": "docker_lab:lab",
        }

    def test_normal_user_refused(self):
        """Normal user + restricted command → refused with structured payload."""
        cmd = make_cmd(db=make_mock_db("user"))
        with patch.object(cmd, "_fail_deploy") as mock_fail:
            result = cmd._check_template_restriction(
                "i" * 32, "docker_lab", self.PRIV_CMD, "user1", self._mapping()
            )
        self.assertTrue(result)
        mock_fail.assert_called_once()
        msg = json.loads(mock_fail.call_args[0][1])
        self.assertEqual(msg["reason"], "template_restricted")
        self.assertEqual(msg["template"], "docker_lab")
        self.assertEqual(msg["decided_by"], "template_policy")
        self.assertFalse(msg["success"])
        self.assertIn("privileged", msg["detail"])
        print("PASS: normal user refused on restricted command")

    def test_admin_and_superuser_allowed(self):
        """Admin and superuser override the restriction."""
        for role in ("admin", "superuser"):
            cmd = make_cmd(db=make_mock_db(role))
            with patch.object(cmd, "_fail_deploy") as mock_fail:
                result = cmd._check_template_restriction(
                    "i" * 32, "docker_lab", self.PRIV_CMD, f"{role}1", self._mapping()
                )
            self.assertFalse(result)
            mock_fail.assert_not_called()
        print("PASS: admin and superuser allowed to override")

    def test_failed_role_lookup_refused(self):
        """Role lookup throwing → treated as normal user → refused."""
        cmd = make_cmd(db=make_mock_db(fail_lookup=True))
        with patch.object(cmd, "_fail_deploy") as mock_fail:
            result = cmd._check_template_restriction(
                "i" * 32, "weird", self.PRIV_CMD, "user1", self._mapping()
            )
        self.assertTrue(result)
        mock_fail.assert_called_once()
        print("PASS: failed role lookup refused (fail closed)")

    def test_db_none_refused(self):
        """No DB → role defaults to user → refused."""
        cmd = make_cmd(db=None)
        with patch.object(cmd, "_fail_deploy") as mock_fail:
            result = cmd._check_template_restriction(
                "i" * 32, "weird", self.PRIV_CMD, "user1", self._mapping()
            )
        self.assertTrue(result)
        mock_fail.assert_called_once()
        print("PASS: db=None refused (fail closed)")

    def test_allowed_command_skips_role_lookup(self):
        """An allowlisted command never performs a role lookup (fast path)."""
        cmd = make_cmd(db=make_mock_db("user"))
        with patch.object(cmd, "_lookup_user_role") as mock_role, \
             patch.object(cmd, "_fail_deploy") as mock_fail:
            result = cmd._check_template_restriction(
                "i" * 32, "essentials", VALID_CMD, "user1", self._mapping()
            )
        self.assertFalse(result)
        mock_role.assert_not_called()
        mock_fail.assert_not_called()
        print("PASS: allowed command skips role lookup")


# ── _build_run_cmd consistency ───────────────────────────────────────

class TestBuildRunCmd(unittest.TestCase):

    def test_consistent_deploy_vs_restart(self):
        """_build_run_cmd produces the same command for deploy and restart."""
        cmd = make_cmd()
        spec = load_real_template("docker_lab")
        mapping = {
            "lab_name": "instance_abc", "memory": "2g", "cpus": "0.5", "pids": 100,
            "storage": STORAGE, "storage_path": STORAGE,
            "storage_host_path": "/var/tomlabs/storage/hash",
            "mount_target": MOUNT_TARGET, "user": "user1",
            "image": "docker_lab:lab", "ip": "10.20.144.5",
            "vps_docker_ip": VPS_DOCKER_IP, "tunnel_gw": TUNNEL_GW,
            "vpn_domain": VPN_DOMAIN,
            "host_name": "dockerlab.instance_abc.tomweb.shop",
            "network_name": NETWORK,
        }
        c1 = cmd._build_run_cmd(spec, dict(mapping))
        c2 = cmd._build_run_cmd(spec, dict(mapping))
        self.assertEqual(c1, c2)
        # docker_lab is admin-only: its real template needs --privileged for DinD.
        self.assertIn("--privileged", c1)
        print("PASS: _build_run_cmd consistent; docker_lab carries --privileged (admin-only)")


# ── Integration through _deploy / _start / _resume ───────────────────

class TestDeployStartResumeIntegration(unittest.TestCase):

    PRIV_CMD = (
        "docker run --privileged --detach --name {lab_name} --memory='{memory}' "
        "--cpus='{cpus}' --pids-limit {pids} --network {network_name} --ip {ip} "
        "--add-host {vpn_domain}:{tunnel_gw} --cap-add=NET_ADMIN "
        "--device=/dev/net/tun --sysctl net.ipv6.conf.all.disable_ipv6=1 "
        "-v {storage}:{mount_target} --hostname {host_name} {image}"
    )

    def _make_args(self, hash_val="a" * 32, user="user1"):
        args = MagicMock()
        args.hash = hash_val
        args.user = user
        return args

    def _restricted_calls(self, mock_fail):
        return [c for c in mock_fail.call_args_list if "template_restricted" in str(c)]

    # ---- _deploy ----

    def test_deploy_privileged_refused_normal_user(self):
        cmd = make_cmd(db=make_mock_db("user"))
        lab_data = make_lab_data(template_name="docker_lab", username="user1", role="user")
        cmd.db.machine_labs.find_one.return_value = None
        cmd.db.__getitem__.side_effect = lambda k: MagicMock() if k == "machine_labs" else None

        with patch.object(cmd, "_require_hash", return_value="a" * 32), \
             patch.object(cmd, "_get_deploy_data", return_value=lab_data), \
             patch.object(cmd, "_cleanup_stale_docker_ips"), \
             patch.object(cmd, "_build_run_cmd", return_value=self.PRIV_CMD), \
             patch.object(cmd, "run", return_value=(0, "privkey|pubkey")), \
             patch.object(cmd, "_fail_deploy", side_effect=SystemExit) as mock_fail:
            try:
                cmd._deploy(self._make_args(user="user1"))
            except SystemExit:
                pass

        calls = self._restricted_calls(mock_fail)
        self.assertEqual(len(calls), 1)
        msg = json.loads(calls[0][0][1])
        self.assertEqual(msg["reason"], "template_restricted")
        self.assertEqual(msg["template"], "docker_lab")
        print("PASS: _deploy refuses --privileged for normal user")

    def test_deploy_privileged_allowed_admin(self):
        cmd = make_cmd(db=make_mock_db("admin"))
        lab_data = make_lab_data(template_name="docker_lab", username="admin1", role="admin")
        cmd.db.machine_labs.find_one.return_value = None
        cmd.db.__getitem__.side_effect = lambda k: MagicMock() if k == "machine_labs" else None

        with patch.object(cmd, "_require_hash", return_value="a" * 32), \
             patch.object(cmd, "_get_deploy_data", return_value=lab_data), \
             patch.object(cmd, "_cleanup_stale_docker_ips"), \
             patch.object(cmd, "_build_run_cmd", return_value=self.PRIV_CMD), \
             patch.object(cmd, "run", return_value=(0, "privkey|pubkey")), \
             patch.object(cmd, "_run_container", return_value="Success"), \
             patch.object(cmd, "_fail_deploy", side_effect=SystemExit) as mock_fail:
            try:
                cmd._deploy(self._make_args(user="admin1"))
            except SystemExit:
                pass

        self.assertEqual(len(self._restricted_calls(mock_fail)), 0)
        print("PASS: _deploy allows --privileged for admin")

    def test_deploy_allowed_normal_user(self):
        cmd = make_cmd(db=make_mock_db("user"))
        lab_data = make_lab_data(template_name="docker_lab", username="user1", role="user")
        cmd.db.machine_labs.find_one.return_value = None
        cmd.db.__getitem__.side_effect = lambda k: MagicMock() if k == "machine_labs" else None

        with patch.object(cmd, "_require_hash", return_value="a" * 32), \
             patch.object(cmd, "_get_deploy_data", return_value=lab_data), \
             patch.object(cmd, "_cleanup_stale_docker_ips"), \
             patch.object(cmd, "_build_run_cmd", return_value=VALID_CMD), \
             patch.object(cmd, "run", return_value=(0, "privkey|pubkey")), \
             patch.object(cmd, "_run_container", return_value="Success"), \
             patch.object(cmd, "_fail_deploy", side_effect=SystemExit) as mock_fail:
            try:
                cmd._deploy(self._make_args(user="user1"))
            except SystemExit:
                pass

        self.assertEqual(len(self._restricted_calls(mock_fail)), 0)
        print("PASS: _deploy allows allowlisted command for normal user")

    # ---- _start ----

    def test_start_privileged_refused_normal_user(self):
        cmd = make_cmd(db=make_mock_db("user"))
        lab_data = make_lab_data(template_name="docker_lab", username="user1", status="paused")
        with patch.object(cmd, "_require_hash", return_value="a" * 32), \
             patch.object(cmd, "_get_deploy_data", return_value=lab_data), \
             patch.object(cmd, "docker_exists", return_value=True), \
             patch.object(cmd, "_build_run_cmd", return_value=self.PRIV_CMD), \
             patch.object(cmd, "_fail_deploy") as mock_fail:
            try:
                cmd._start(self._make_args(user="user1"))
            except SystemExit:
                pass
        calls = self._restricted_calls(mock_fail)
        self.assertEqual(len(calls), 1)
        print("PASS: _start refuses --privileged for normal user")

    def test_start_allowed_normal_user(self):
        cmd = make_cmd(db=make_mock_db("user"))
        lab_data = make_lab_data(template_name="essentials", username="user1")
        with patch.object(cmd, "_require_hash", return_value="a" * 32), \
             patch.object(cmd, "_get_deploy_data", return_value=lab_data), \
             patch.object(cmd, "docker_exists", return_value=True), \
             patch.object(cmd, "_build_run_cmd", return_value=VALID_CMD), \
             patch.object(cmd, "run", return_value=(0, "")), \
             patch.object(cmd, "_fail_deploy") as mock_fail:
            cmd._start(self._make_args(user="user1"))
        self.assertEqual(len(self._restricted_calls(mock_fail)), 0)
        print("PASS: _start allows allowlisted command for normal user")

    # ---- _resume ----

    def test_resume_privileged_refused_normal_user(self):
        cmd = make_cmd(db=make_mock_db("user"))
        lab_data = make_lab_data(template_name="docker_lab", username="user1", status="paused")
        with patch.object(cmd, "_require_hash", return_value="a" * 32), \
             patch.object(cmd, "_get_deploy_data", return_value=lab_data), \
             patch.object(cmd, "_build_run_cmd", return_value=self.PRIV_CMD), \
             patch.object(cmd, "_fail_deploy") as mock_fail:
            try:
                cmd._resume(self._make_args(user="user1"))
            except SystemExit:
                pass
        calls = self._restricted_calls(mock_fail)
        self.assertEqual(len(calls), 1)
        print("PASS: _resume refuses --privileged for normal user")

    def test_resume_allowed_normal_user(self):
        cmd = make_cmd(db=make_mock_db("user"))
        lab_data = make_lab_data(template_name="essentials", username="user1", status="paused")
        with patch.object(cmd, "_require_hash", return_value="a" * 32), \
             patch.object(cmd, "_get_deploy_data", return_value=lab_data), \
             patch.object(cmd, "_build_run_cmd", return_value=VALID_CMD), \
             patch.object(cmd, "_container_state", return_value="paused"), \
             patch.object(cmd, "run", return_value=(0, "")), \
             patch.object(cmd, "_fail_deploy") as mock_fail:
            cmd._resume(self._make_args(user="user1"))
        self.assertEqual(len(self._restricted_calls(mock_fail)), 0)
        print("PASS: _resume allows allowlisted command for normal user")


if __name__ == "__main__":
    unittest.main(verbosity=2)
