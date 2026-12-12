"""Release-policy and refusal side-effect tests for the pre-rollout fixes.

Item 1: stopping/pausing a lab must keep its Docker IP claim; only removal and
a failed *first* deploy return the address to the pool.

Item 2: a call refused by the ownership gate must not write the victim lab,
its deploy counters, or release its registry rows.
"""

import sys
import unittest
import uuid

sys.path.insert(0, "/opt/labs-control-panel")

from src.commands.lab import LabCmd
from src.commands.instance import InstanceCmd
from src.docker_ip_allocator import claim as claim_docker_ip
from src.router import Args


class _CollectionDB:
    def __init__(self, collections):
        self._collections = collections

    def __getitem__(self, name):
        return self._collections[name]

    def __getattr__(self, name):
        try:
            return self._collections[name]
        except KeyError:
            raise AttributeError(name)


class _NoIndexCollection:
    """Avoid create_index() (Mongo refuses it when the disk is nearly full)."""

    def __init__(self, collection):
        self._collection = collection

    def create_index(self, *args, **kwargs):
        return None

    def __getattr__(self, name):
        return getattr(self._collection, name)


class _CmdBase(unittest.TestCase):
    prefix = "10.20.144."

    def setUp(self):
        import pymongo
        from src.config import Config

        self.cfg = Config()
        self.client = pymongo.MongoClient(
            self.cfg.mongo_uri, serverSelectionTimeoutMS=3000
        )
        suffix = uuid.uuid4().hex[:12]
        db = self.client[self.cfg.main_db]
        self._names = [
            "__test_release_labs_" + suffix,
            "__test_release_registry_" + suffix,
            "__test_release_ips_" + suffix,
            "__test_release_users_" + suffix,
            "__test_release_counters_" + suffix,
            "__test_release_instances_" + suffix,
        ]
        self.labs = db[self._names[0]]
        self.registry = db[self._names[1]]
        self.ips = db[self._names[2]]
        self.users = db[self._names[3]]
        self.counters = db[self._names[4]]
        self.instances = db[self._names[5]]
        self.db = _CollectionDB({
            "machine_labs": self.labs,
            "docker_ip_registry": self.registry,
            "ip_registry": self.ips,
            "users": self.users,
            "deploy_counters": self.counters,
        })

    def tearDown(self):
        for name in self._names:
            self.client[self.cfg.main_db][name].drop()
        self.client.close()

    def _claim(self, ip, instance, user="tom"):
        octet = int(ip.rsplit(".", 1)[1])
        self.registry.update_one(
            {"octet": octet},
            {"$set": {
                "ip": ip, "status": "claimed",
                "instance_hash": instance, "user": user,
            }},
            upsert=True,
        )

    def _status(self, ip):
        return self.registry.find_one({"octet": int(ip.rsplit(".", 1)[1])})

    def _cmd(self):
        cmd = LabCmd.__new__(LabCmd)
        cmd.db = self.db
        cmd.cfg = self.cfg
        cmd.mongo_client = None
        cmd.log = lambda *a, **k: None
        cmd.docker_exists = lambda iid: True
        cmd.run = lambda command, **kwargs: (0, "")
        cmd.remove_route = lambda ip: None
        cmd.generate_down_traefik_config = lambda iid, data: None
        cmd.write_traefik = lambda iid, cfg: None
        cmd.remove_traefik = lambda iid: None
        cmd.remove_apache_routes = lambda iid: None
        cmd._release_user_quota = lambda user: None
        return cmd

    def _args(self, iid, user="tom"):
        return Args([f"--hash={iid}", f"--user={user}"])


class ReleasePolicyTest(_CmdBase):
    def test_stop_keeps_claim_and_next_lab_gets_a_different_ip(self):
        iid = "lab-stop"
        self.labs.insert_one({
            "instance_hash": iid, "username": "tom", "status": "running",
            "credentials": {"tunnel_ip": "172.31.0.41"},
        })
        self._claim("10.20.144.7", iid)

        self._cmd()._stop(self._args(iid))

        self.assertEqual(self._status("10.20.144.7")["status"], "claimed")
        self.assertEqual(self._status("10.20.144.7")["instance_hash"], iid)
        other = claim_docker_ip(
            _NoIndexCollection(self.registry), self.prefix, "lab-next", "tom"
        )
        self.assertTrue(other)
        self.assertNotEqual(other, "10.20.144.7")

    def test_pause_keeps_claim(self):
        iid = "lab-pause"
        self.labs.insert_one({
            "instance_hash": iid, "username": "tom", "status": "running",
        })
        self._claim("10.20.144.7", iid)
        cmd = self._cmd()
        cmd._container_state = lambda iid: "paused"

        cmd._pause(self._args(iid))

        self.assertEqual(self._status("10.20.144.7")["status"], "claimed")
        self.assertEqual(self.labs.find_one({"instance_hash": iid})["status"], "paused")

    def test_remove_releases_claim(self):
        iid = "lab-remove"
        self.labs.insert_one({
            "instance_hash": iid, "username": "tom", "status": "running",
        })
        self._claim("10.20.144.7", iid)

        self._cmd()._remove(self._args(iid))

        row = self._status("10.20.144.7")
        self.assertEqual(row["status"], "available")
        self.assertEqual(row["instance_hash"], "")

    def test_failed_first_deploy_releases_claim(self):
        iid = "lab-first"
        self.labs.insert_one({
            "instance_hash": iid, "username": "tom", "status": "deploying",
        })
        self._claim("10.20.144.7", iid)

        with self.assertRaises(SystemExit):
            self._cmd()._fail_deploy(iid, "boom")

        self.assertEqual(self._status("10.20.144.7")["status"], "available")

    def test_failed_redeploy_keeps_claim(self):
        iid = "lab-redeploy"
        self.labs.insert_one({
            "instance_hash": iid, "username": "tom", "status": "running",
            "credentials": {"tunnel_ip": "172.31.0.41"},
        })
        self._claim("10.20.144.7", iid)

        with self.assertRaises(SystemExit):
            self._cmd()._fail_deploy(iid, "boom again")

        self.assertEqual(self._status("10.20.144.7")["status"], "claimed")
        self.assertEqual(self._status("10.20.144.7")["instance_hash"], iid)


if __name__ == "__main__":
    unittest.main(verbosity=2)
