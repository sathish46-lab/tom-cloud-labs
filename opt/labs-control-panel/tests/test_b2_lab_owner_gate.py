"""
B2: labsctl owner re-check for lab deploy/stop/pause/resume/remove/start/info/shell.

Runs the REAL labsctl CLI (subprocess) against a throwaway local mongod, so
the ownership check itself is never mocked and production is never touched.

Asserts:
  * a non-owner (role=user) and a missing --user are refused exactly like
    "lab not found" (same output, same exit code);
  * the owner is allowed, and a DB role of superuser is allowed;
  * allow and deny are distinguishable (deny => not-found, allow => passes
    the gate and proceeds to the next check);
  * a case-insensitive username ambiguity fail-closes the role lookup to "user";
  * a background system actor (LABSCTL_SYSTEM_ACTOR, set only by the job's
    own code path) is checked against the DB role and is accepted only when
    admin/superuser.

Deny paths run before any docker/routing side effect. Allow is exercised via
start/info (read-only / container-not-found before docker), pause/resume
(exit 3 at the container-state check) and deploy (fails at the missing
template before docker), so nothing is started or stopped.

Run inside the Dev_lab container:
  docker exec -w /opt/labs-control-panel Dev_lab \
    python3 tests/test_b2_lab_owner_gate.py
"""

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, "/opt/labs-control-panel")

from pymongo import MongoClient
from tests.mongo_guard import assert_local_mongo, mongo_host

LABSCTL = "/opt/labs-control-panel/labsctl.py"
HASH = "a" * 32
OWNER = "owner_test"
OTHER = "other_test"
ADMIN = "admin_test"
AMBIG_A = "Ambiguous"
AMBIG_B = "ambiguous"
ACTIONS = ("deploy", "stop", "pause", "resume", "remove")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class LabOwnerGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="labsctl_b2_")
        cls.dbpath = os.path.join(cls.dir, "db")
        cls.logpath = os.path.join(cls.dir, "mongod.log")
        os.makedirs(cls.dbpath)
        cls.port = _free_port()
        cls.uri = f"mongodb://127.0.0.1:{cls.port}"
        print(f"DB host: {mongo_host(cls.uri)}")
        assert_local_mongo(cls.uri)
        subprocess.run(
            [
                "mongod",
                "--dbpath", cls.dbpath,
                "--port", str(cls.port),
                "--bind_ip", "127.0.0.1",
                "--nounixsocket",
                "--fork",
                "--logpath", cls.logpath,
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        cls.client = MongoClient(cls.uri, serverSelectionTimeoutMS=6000)
        cls._wait_ready()
        cls.db = cls.client["tom_labs_db"]  # Config.main_db default
        cls.inst_db = cls.client["tom_labs_instances_db"]
        cls._reset()

    @classmethod
    def _wait_ready(cls):
        for _ in range(50):
            try:
                cls.client.admin.command("ping")
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("mongod did not start")

    @classmethod
    def _reset(cls):
        cls.db.users.delete_many({})
        cls.db.machine_labs.delete_many({})
        cls.inst_db.instances.delete_many({})
        cls.db.users.insert_many([
            {"username": OWNER, "email": "owner@example.com", "role": "user"},
            {"username": OTHER, "email": "other@example.com", "role": "user"},
            {"username": ADMIN, "email": "admin@example.com", "role": "superuser"},
        ])
        cls.db.machine_labs.insert_one({
            "instance_hash": HASH,
            "username": OWNER,
            "email": "owner@example.com",
            "status": "running",
            "credentials": {},
            # no template_name / lab_type: deploy fails safely before docker
        })
        cls.inst_db.instances.insert_one({
            "instance_hash": HASH,
            "username": OWNER,
            "email": "owner@example.com",
            "status": "running",
            "deploy": {},
        })

    @classmethod
    def tearDownClass(cls):
        try:
            cls.client.close()
        except Exception:
            pass
        try:
            subprocess.run(
                ["mongod", "--dbpath", cls.dbpath, "--shutdown"],
                capture_output=True, text=True, timeout=30,
            )
        except Exception:
            pass
        shutil.rmtree(cls.dir, ignore_errors=True)

    def run_labsctl(self, action, user=None, hash_=HASH, command="lab", extra_env=None):
        args = [sys.executable, LABSCTL, command, action, f"--hash={hash_}"]
        if user is not None:
            args.append(f"--user={user}")
        env = dict(os.environ)
        env["MCP_MONGO_URI"] = self.uri
        env["PYTHONPATH"] = "/opt/labs-control-panel"
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            args, capture_output=True, text=True, env=env, timeout=90,
        )
        return proc.returncode, (proc.stdout + proc.stderr)

    # ── refusal is identical to "lab not found" ──
    def test_refusal_matches_not_found(self):
        for action in ACTIONS:
            with self.subTest(action=action, case="wrong user"):
                denied = self.run_labsctl(action, OTHER)
            with self.subTest(action=action, case="missing user"):
                missing = self.run_labsctl(action, None)
            with self.subTest(action=action, case="doc absent"):
                self.db.machine_labs.delete_one({"instance_hash": HASH})
                absent = self.run_labsctl(action, OWNER)
                self._reset()

            self.assertNotEqual(denied[0], 0, f"{action}: wrong user must be refused")
            self.assertEqual(denied, absent, f"{action}: refusal differs from not-found")
            self.assertEqual(missing, absent, f"{action}: missing --user differs from not-found")
            self.assertIn("Lab not found", denied[1], f"{action}: {denied[1]!r}")

    # ── legacy flat commands are also refused ──
    def test_legacy_stop_refusal_matches_not_found(self):
        for user in (OTHER, None):
            with self.subTest(case=user):
                rc, out = self.run_labsctl("stop", user, command="stop")
            self.assertNotEqual(rc, 0, f"legacy stop must be refused ({user!r})")
            self.assertIn("Lab not found", out)

    # ── start/info pass the gate without touching docker ──
    def test_start_allow_owner(self):
        rc, out = self.run_labsctl("start", OWNER)
        self.assertEqual(rc, 0, f"start owner should pass the gate: {out!r}")
        self.assertIn("Container not found", out)
        self.assertNotIn("Lab not found", out)

    def test_start_deny_wrong_user(self):
        rc, out = self.run_labsctl("start", OTHER)
        self.assertEqual(rc, 1, out)
        self.assertIn("Lab not found", out)

    def test_info_allow_owner(self):
        rc, out = self.run_labsctl("info", OWNER)
        self.assertEqual(rc, 0, f"info owner should pass the gate: {out!r}")
        self.assertIn(HASH, out)
        self.assertNotIn("Lab not found", out)

    def test_info_deny_wrong_user(self):
        rc, out = self.run_labsctl("info", OTHER)
        self.assertEqual(rc, 1, out)
        self.assertIn("Lab not found", out)

    def test_shell_deny_wrong_user(self):
        rc, out = self.run_labsctl("shell", OTHER)
        self.assertEqual(rc, 1, out)
        self.assertIn("Lab not found", out)

    # ── owner allowed via pause/resume/deploy (unchanged behaviour) ──
    def test_owner_allowed_pause_resume(self):
        for action in ("pause", "resume"):
            rc, out = self.run_labsctl(action, OWNER)
            self.assertEqual(rc, 3, f"{action} owner should pass the gate then exit 3: {out!r}")
            self.assertNotIn("Lab not found", out)

    def test_owner_allowed_deploy(self):
        rc, out = self.run_labsctl("deploy", OWNER)
        self.assertIn("Missing template_name/lab_type", out,
                      f"deploy owner should pass the gate: {out!r}")
        self.assertNotIn("Lab not found", out)

    # ── DB-verified admin allowed ──
    def test_admin_allowed(self):
        rc, out = self.run_labsctl("pause", ADMIN)
        self.assertEqual(rc, 3, f"admin pause should pass the gate: {out!r}")
        self.assertNotIn("Lab not found", out)

        rc, out = self.run_labsctl("deploy", ADMIN)
        self.assertIn("Missing template_name/lab_type", out,
                      f"admin deploy should pass the gate: {out!r}")
        self.assertNotIn("Lab not found", out)

    # ── role comes from the DB, not from a flag ──
    def test_unknown_user_is_denied(self):
        rc, out = self.run_labsctl("pause", "no_such_user")
        self.assertEqual(rc, 1, out)
        self.assertIn("Lab not found", out)

    # ── case-insensitive username ambiguity fail-closes to "user" ──
    def test_role_ambiguity_fail_closed(self):
        self.db.users.insert_many([
            {"username": AMBIG_A, "email": "a@example.com", "role": "superuser"},
            {"username": AMBIG_B, "email": "b@example.com", "role": "superuser"},
        ])
        try:
            # Ambiguous is NOT the owner of HASH; even though both variants are
            # superusers, the role lookup must fail closed to "user".
            rc, out = self.run_labsctl("stop", AMBIG_A)
            self.assertEqual(rc, 1, f"ambiguous actor must be denied: {out!r}")
            self.assertIn("Lab not found", out)
        finally:
            self.db.users.delete_many({"username": {"$in": [AMBIG_A, AMBIG_B]}})

    # ── background system actor: env-only, DB-role-checked ──
    def test_system_actor_env_only(self):
        # No --user and no env: denied.
        rc, out = self.run_labsctl("info", None)
        self.assertEqual(rc, 1, out)
        self.assertIn("Lab not found", out)

        # Non-admin env actor: denied.
        rc, out = self.run_labsctl("info", None, extra_env={"LABSCTL_SYSTEM_ACTOR": OTHER})
        self.assertEqual(rc, 1, out)
        self.assertIn("Lab not found", out)

        # Unknown env actor: denied.
        rc, out = self.run_labsctl("info", None, extra_env={"LABSCTL_SYSTEM_ACTOR": "ghost"})
        self.assertEqual(rc, 1, out)
        self.assertIn("Lab not found", out)

        # Admin env actor: allowed (read-only info, no docker side effect).
        rc, out = self.run_labsctl("info", None, extra_env={"LABSCTL_SYSTEM_ACTOR": ADMIN})
        self.assertEqual(rc, 0, f"admin system actor should pass the gate: {out!r}")
        self.assertIn(HASH, out)
        self.assertNotIn("Lab not found", out)

    # ── instance subcommands are gated too ──
    def test_instance_stop_deny(self):
        for user in (OTHER, None):
            rc, out = self.run_labsctl("stop", user, command="instance")
            self.assertNotEqual(rc, 0, f"instance stop must be refused ({user!r})")
            self.assertIn("Instance not found", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
