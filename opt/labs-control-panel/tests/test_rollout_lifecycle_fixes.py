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


class RefusalSideEffectTest(_CmdBase):
    """Non-owner calls answer 'not found' without touching the victim."""

    def _seed_victim(self):
        iid = "lab-victim"
        self.labs.insert_one({
            "instance_hash": iid, "username": "tom", "status": "running",
            "credentials": {"tunnel_ip": "172.31.0.41"},
            "last_error": "keep me",
        })
        self.instances.insert_one({
            "instance_hash": iid, "username": "tom", "status": "running",
            "deploy": {"credentials": {"tunnel_ip": "172.31.0.41"}},
        })
        self._claim("10.20.144.7", iid)
        self.ips.insert_one({
            "ip_addr": "172.31.0.41", "status": "reserved",
            "allocated_to": iid,
        })
        return iid

    def _snapshot(self, iid):
        return (
            self.labs.find_one({"instance_hash": iid}),
            self.instances.find_one({"instance_hash": iid}),
            list(self.registry.find({})),
            list(self.ips.find({})),
            list(self.counters.find({})),
        )

    def test_lab_refusals_are_side_effect_free(self):
        iid = self._seed_victim()
        cmd = self._cmd()
        calls = [
            ("deploy", cmd._deploy),
            ("stop", cmd._stop),
            ("pause", cmd._pause),
            ("resume", cmd._resume),
            ("remove", cmd._remove),
            ("start", cmd._start),
            ("info", cmd._info),
            ("shell", cmd._shell),
        ]
        before = self._snapshot(iid)
        for name, fn in calls:
            with self.subTest(name=name):
                with self.assertRaises(SystemExit):
                    fn(self._args(iid, user="mallory"))
                self.assertEqual(self._snapshot(iid), before)

    def test_instance_refusals_are_side_effect_free(self):
        iid = self._seed_victim()
        cmd = InstanceCmd.__new__(InstanceCmd)
        cmd.db = self.db
        cmd.cfg = self.cfg
        cmd.mongo_client = None
        cmd.log = lambda *a, **k: None
        cmd._get = lambda iid: self.instances.find_one({"instance_hash": iid})
        cmd._release_user_quota = lambda user: None

        calls = [
            ("deploy", cmd._deploy),
            ("stop", cmd._stop),
            ("start", cmd._start),
            ("remove", cmd._remove),
        ]
        before = self._snapshot(iid)
        for name, fn in calls:
            with self.subTest(name=name):
                with self.assertRaises(SystemExit):
                    fn(self._args(iid, user="mallory"))
                self.assertEqual(self._snapshot(iid), before)


class DockerIpSourceAndBackfillTest(_CmdBase):
    def test_sources_count_top_level_credentials_and_missing(self):
        from src.docker_ip_allocator import docker_ip_sources

        self.labs.insert_many([
            {"instance_hash": "lab-top", "internal_ip": "172.31.5.9",
             "docker_ip": "10.20.145.7"},
            {"instance_hash": "lab-cred",
             "credentials": {"tunnel_ip": "172.31.5.10",
                             "docker_ip": "10.20.145.8"}},
            {"instance_hash": "lab-none",
             "credentials": {"tunnel_ip": "172.31.5.11"}},
            {"instance_hash": "lab-conflict", "internal_ip": "172.31.5.12",
             "docker_ip": "10.20.145.9",
             "credentials": {"docker_ip": "10.20.145.10"}},
        ])
        summary = docker_ip_sources(self.labs)
        self.assertEqual(summary["top_level"], 2)
        self.assertEqual(summary["credentials_only"], 1)
        self.assertEqual(summary["missing"], 1)
        self.assertEqual(summary["conflicting"], 1)
        self.assertEqual(summary["credentials_only_labs"][0]["instance"], "lab-cred")
        self.assertEqual(summary["missing_labs"][0]["instance"], "lab-none")

    def test_backfill_is_dry_run_by_default(self):
        from src.docker_ip_allocator import backfill_top_level_docker_ip

        self.labs.insert_one({
            "instance_hash": "lab-cred",
            "credentials": {"docker_ip": "10.20.145.8"},
        })
        summary = backfill_top_level_docker_ip(self.labs, dry_run=True)
        self.assertEqual(len(summary["candidates"]), 1)
        self.assertEqual(summary["backfilled"], 0)
        self.assertNotIn("docker_ip", self.labs.find_one({"instance_hash": "lab-cred"}))

    def test_backfill_sets_missing_and_never_overwrites(self):
        from src.docker_ip_allocator import backfill_top_level_docker_ip

        self.labs.insert_many([
            {"instance_hash": "lab-cred",
             "credentials": {"docker_ip": "10.20.145.8"}},
            {"instance_hash": "lab-kept", "docker_ip": "10.20.145.7",
             "credentials": {"docker_ip": "10.20.145.8"}},
        ])
        summary = backfill_top_level_docker_ip(self.labs, dry_run=False)
        self.assertEqual(summary["backfilled"], 1)
        self.assertEqual(len(summary["conflicting"]), 1)
        self.assertEqual(
            self.labs.find_one({"instance_hash": "lab-cred"})["docker_ip"],
            "10.20.145.8",
        )
        self.assertEqual(
            self.labs.find_one({"instance_hash": "lab-kept"})["docker_ip"],
            "10.20.145.7",
        )


class RouteRebuildMapTest(unittest.TestCase):
    def test_fake_rows_build_real_route_pairs_and_report_missing(self):
        sys.path.insert(0, "/opt/labs-control-panel/scripts")
        import lab_route_map

        rows = [
            {"instance_hash": "lab-top", "internal_ip": "172.31.5.9",
             "docker_ip": "10.20.145.7"},
            {"instance_hash": "lab-cred",
             "credentials": {"tunnel_ip": "172.31.5.10",
                             "docker_ip": "10.20.145.8"}},
            {"instance_hash": "lab-missing",
             "credentials": {"tunnel_ip": "172.31.5.11"}},
        ]
        pairs, missing = lab_route_map.route_entries(rows)
        self.assertEqual(pairs, [
            ("172.31.5.9", "10.20.145.7"),
            ("172.31.5.10", "10.20.145.8"),
        ])
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["instance"], "lab-missing")
        self.assertEqual(missing[0]["tunnel"], "172.31.5.11")


class OrphanHostRouteTest(unittest.TestCase):
    def _mod(self):
        sys.path.insert(0, "/opt/labs-control-panel/scripts")
        import reconcile_docker_ips
        return reconcile_docker_ips

    def test_parses_only_tunnel_via_routes(self):
        mod = self._mod()
        text = (
            "default via 172.17.0.1 dev eth0\n"
            "172.31.0.41 via 10.20.144.28 dev br-test\n"
            "172.31.0.42 dev wg0 scope link\n"
        )
        self.assertEqual(
            mod.parse_ip_routes(text),
            [("172.31.0.41", "10.20.144.28")],
        )

    def test_lists_orphan_and_identifies_owner(self):
        mod = self._mod()
        labs = [
            {"instance_hash": "lab-a", "internal_ip": "172.31.0.41",
             "docker_ip": "10.20.144.7"},
            {"instance_hash": "lab-b", "internal_ip": "172.31.0.42",
             "docker_ip": "10.20.144.28"},
        ]
        routes = mod.parse_ip_routes(
            "172.31.0.41 via 10.20.144.28 dev br-test\n"
            "172.31.0.41 via 10.20.144.7 dev br-test\n"
            "172.31.0.99 via 10.20.144.28 dev br-test\n"
            "172.31.0.98 via 10.20.144.29 dev br-test\n"
            "172.30.0.99 via 10.20.144.7 dev br-test\n"
        )
        registry = [
            {"ip": "10.20.144.29", "status": "claimed",
             "instance_hash": "ghost-lab"},
        ]
        orphans = mod.find_orphan_routes(
            routes, labs=labs, registry=registry,
            running_ips={"10.20.144.7"}, tunnel_prefix="172.31.",
        )
        self.assertEqual(len(orphans), 3)
        mismatch = next(item for item in orphans if item["tunnel"] == "172.31.0.41")
        self.assertEqual(mismatch["owner_collection"], "machine_labs")
        self.assertEqual(mismatch["owner_instance"], "lab-a")
        self.assertEqual(mismatch["expected_docker_ip"], "10.20.144.7")
        self.assertIn("via mismatch", mismatch["reasons"])
        self.assertIn("via not running", mismatch["reasons"])

        missing = next(item for item in orphans if item["tunnel"] == "172.31.0.99")
        self.assertEqual(missing["owner_collection"], "machine_labs(docker_ip)")
        self.assertEqual(missing["owner_instance"], "lab-b")
        self.assertIn("no owning lab", missing["reasons"])

        ghost = next(item for item in orphans if item["tunnel"] == "172.31.0.98")
        self.assertEqual(ghost["owner_collection"], "docker_ip_registry")
        self.assertEqual(ghost["owner_instance"], "ghost-lab")


class AllocatorSeedGuardTest(_CmdBase):
    def test_refuses_empty_registry_when_labs_already_have_docker_ip(self):
        from src.docker_ip_allocator import RegistryNotSeeded, require_seeded

        self.labs.insert_one({
            "instance_hash": "lab-a", "docker_ip": "10.20.144.7",
        })
        with self.assertRaises(RegistryNotSeeded):
            require_seeded(self.registry, self.labs)
        self.assertEqual(self.registry.count_documents({}), 0)

    def test_allows_empty_registry_on_a_fresh_install(self):
        from src.docker_ip_allocator import require_seeded

        require_seeded(self.registry, self.labs)

    def test_allows_seeded_registry(self):
        from src.docker_ip_allocator import require_seeded

        self.labs.insert_one({
            "instance_hash": "lab-a", "docker_ip": "10.20.144.7",
        })
        self._claim("10.20.144.7", "lab-a")
        require_seeded(self.registry, self.labs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
