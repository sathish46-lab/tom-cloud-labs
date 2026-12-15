import ipaddress
import os
import sys
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, "/opt/labs-control-panel")

from src.ip_allocator import (
    allocate_docker_ip,
    choose_free_octet,
    parse_network_containers,
    validate_tunnel_ip,
)
from src.docker_ip_allocator import (
    claim as claim_docker_ip,
    reconcile,
    release as release_docker_ip,
    seed_from_machine_labs,
)
from src import ip_registry_migration


class TunnelIpGuardTest(unittest.TestCase):
    def test_accepts_ip_inside_cidr(self):
        self.assertEqual(validate_tunnel_ip("172.31.0.17", "172.31.0.0/16"), "172.31.0.17")

    def test_accepts_rollover_into_second_slash24(self):
        self.assertEqual(validate_tunnel_ip("172.31.1.17", "172.31.0.0/16"), "172.31.1.17")

    def test_rejects_ip_outside_cidr(self):
        with self.assertRaises(ValueError):
            validate_tunnel_ip("172.30.0.4", "172.31.0.0/16")

    def test_rejects_missing_or_invalid_ip(self):
        with self.assertRaises(ValueError):
            validate_tunnel_ip("", "172.31.0.0/16")
        with self.assertRaises(ValueError):
            validate_tunnel_ip("not-an-ip", "172.31.0.0/16")

    def test_rejects_when_registry_cannot_allocate(self):
        # The deploy path passes whatever the registry returned; None must fail.
        with self.assertRaises(ValueError):
            validate_tunnel_ip(None, "172.31.0.0/16")


class DockerIpAllocatorTest(unittest.TestCase):
    def test_parses_name_and_octet(self):
        text = "lab_a 10.20.144.13/20 lab_b 10.20.144.14/20 "
        self.assertEqual(parse_network_containers(text), [("lab_a", 13), ("lab_b", 14)])

    def test_skips_reserved_and_used(self):
        self.assertEqual(choose_free_octet({1, 2, 3}), 4)

    def test_reports_exhaustion(self):
        self.assertIsNone(choose_free_octet(set(range(1, 255))))

    def test_docker_ip_does_not_follow_tunnel_octet(self):
        # Tunnel .17 belongs to another lab; the Docker claim must not reuse it.
        network = "other_lab 10.20.144.17/20 "
        self.assertEqual(
            allocate_docker_ip("10.20.144.", network, "new_lab"), "10.20.144.3"
        )

    def test_sticky_reuse_for_same_instance(self):
        network = "lab_x 10.20.144.17/20 other 10.20.144.3/20 "
        self.assertEqual(
            allocate_docker_ip("10.20.144.", network, "lab_x", "10.20.144.17"),
            "10.20.144.17",
        )

    def test_sticky_reuse_conflict_picks_free_octet(self):
        network = "someone_else 10.20.144.17/20 "
        self.assertEqual(
            allocate_docker_ip("10.20.144.", network, "lab_x", "10.20.144.17"),
            "10.20.144.3",
        )

    def test_exhaustion_returns_none(self):
        text = " ".join(f"c{i} 10.20.144.{i}/20" for i in range(3, 255))
        self.assertIsNone(allocate_docker_ip("10.20.144.", text, "lab_x"))


class LiveRegistryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import pymongo
        from src.config import Config
        cls.cfg = Config()
        cls.db = pymongo.MongoClient(
            cls.cfg.mongo_uri, serverSelectionTimeoutMS=3000
        )[cls.cfg.main_db]

    def test_pool_has_available_ip_inside_tunnel_cidr(self):
        row = self.db["ip_registry"].find_one(
            {"status": "available", "ip_numeric": {"$gt": 1}},
            sort=[("ip_numeric", 1)],
        )
        self.assertIsNotNone(row)
        network = ipaddress.ip_network(self.cfg.tunnel_cidr)
        self.assertIn(ipaddress.ip_address(row["ip_addr"]), network)

    def test_migration_plan_is_consistent_and_read_only(self):
        planned = ip_registry_migration.plan(
            self.db, docker_prefix=self.cfg.docker_ip
        )
        for dup in planned["ip_duplicates"]:
            self.assertNotIn(dup["keep_id"], dup["delete_ids"])
            count = self.db["ip_registry"].count_documents({"ip_addr": dup["ip"]})
            self.assertEqual(len(dup["delete_ids"]), count - 1)
            self.assertIn("machine_labs", dup["references"])
            self.assertEqual(len(dup["repairs"]), len(dup["delete_ids"]))
            for rep in dup["repairs"]:
                self.assertIn("to", rep)
                self.assertIn("references", rep)
        self.assertEqual(
            planned["total_delete"],
            sum(len(d["delete_ids"]) for d in planned["ip_duplicates"]),
        )
        self.assertEqual(planned["internal_ip_duplicates"], [])
        for dup in planned["docker_ip_duplicates"]:
            self.assertNotIn(dup["keep_id"], dup["duplicate_ids"])
        self.assertEqual(
            len(planned["docker_repairs"]),
            sum(len(d["duplicate_ids"]) for d in planned["docker_ip_duplicates"]),
        )
        names = [i["name"] for i in planned["planned_indexes"]]
        self.assertIn("uniq_ip_addr", names)
        self.assertIn("uniq_internal_ip", names)
        self.assertIn("uniq_docker_ip", names)


class RealConfigResumeStartTest(unittest.TestCase):
    """_resume/_start must build tunnel_gw from the REAL Config object."""

    def _cmd(self):
        from src.commands.lab import LabCmd
        from src.config import Config

        cmd = object.__new__(LabCmd)
        cmd.cfg = Config()
        cmd.db = object()
        seen = {}
        cmd._require_hash = lambda args: "deadbeefdeadbeefdeadbeefdeadbeef"
        cmd._get_deploy_data = lambda iid: {
            "template_name": "essentials", "username": "tom"
        }
        cmd._actor_may_manage = lambda lab, user, allow_system=False: True
        cmd._build_run_cmd = lambda spec, mapping: (
            "docker run --add-host vpn:1.1.1.1 --cap-add=NET_ADMIN x"
        )

        def capture(instance_id, template_name, docker_run, username, mapping):
            seen.update(mapping)
            return True

        cmd._check_template_restriction = capture
        return cmd, seen

    def test_resume_mapping_uses_real_config(self):
        cmd, seen = self._cmd()
        cmd._resume(type("A", (), {"user": "tom"})())
        self.assertEqual(seen["tunnel_gw"], cmd.cfg.tunnel_ip + "1")

    def test_start_mapping_uses_real_config(self):
        cmd, seen = self._cmd()
        cmd.docker_exists = lambda iid: True
        cmd._start(type("A", (), {"user": "tom"})())
        self.assertEqual(seen["tunnel_gw"], cmd.cfg.tunnel_ip + "1")


class DockerClaimConcurrencyTest(unittest.TestCase):
    def setUp(self):
        import pymongo
        from src.config import Config

        self.cfg = Config()
        self.client = pymongo.MongoClient(
            self.cfg.mongo_uri, serverSelectionTimeoutMS=3000
        )
        self.name = "__test_docker_ip_registry_" + uuid.uuid4().hex[:12]
        self.col = self.client[self.cfg.main_db][self.name]

    def tearDown(self):
        self.col.drop()
        self.client.close()

    def test_parallel_claims_never_share_an_address(self):
        def worker(index):
            return claim_docker_ip(
                self.col, "10.99.250.", f"lab{index}", "tester", attempts=10
            )

        with ThreadPoolExecutor(max_workers=12) as pool:
            ips = list(pool.map(worker, range(12)))

        self.assertTrue(all(ips), ips)
        self.assertEqual(len(set(ips)), len(ips))
        self.assertEqual(
            self.col.count_documents({"status": "claimed"}), len(ips)
        )


    def test_sticky_claim_skips_address_held_by_live_container(self):
        # Registry row is free again (stale cleanup) but Docker still shows a
        # *different* container on the octet: a redeploy must not collide.
        self.assertEqual(
            claim_docker_ip(self.col, "10.99.250.", "owner", "tester", low=3, high=5),
            "10.99.250.3",
        )
        release_docker_ip(self.col, "owner")
        got = claim_docker_ip(
            self.col, "10.99.250.", "newlab", "tester",
            prev_ip="10.99.250.3",
            network_text="owner 10.99.250.3/20 ",
            low=3, high=5,
        )
        self.assertEqual(got, "10.99.250.4")

    def test_sticky_claim_reuses_address_held_by_same_container(self):
        self.assertEqual(
            claim_docker_ip(self.col, "10.99.250.", "owner", "tester", low=3, high=5),
            "10.99.250.3",
        )
        got = claim_docker_ip(
            self.col, "10.99.250.", "owner", "tester",
            prev_ip="10.99.250.3",
            network_text="owner 10.99.250.3/20 ",
            low=3, high=5,
        )
        self.assertEqual(got, "10.99.250.3")


class _CollectionDB:
    """Minimal db[collection] mapping for apply_repair, backed by throwaways."""

    def __init__(self, collections):
        self._collections = collections

    def __getitem__(self, name):
        return self._collections[name]

    def __getattr__(self, name):
        try:
            return self._collections[name]
        except KeyError:
            raise AttributeError(name)


class MigrationApplyRecheckTest(unittest.TestCase):
    """Apply-time re-checks, not just the plan, protect against stale races."""

    def setUp(self):
        import pymongo
        from src.config import Config

        self.cfg = Config()
        self.client = pymongo.MongoClient(
            self.cfg.mongo_uri, serverSelectionTimeoutMS=3000
        )
        suffix = uuid.uuid4().hex[:12]
        self._names = [
            "__test_fix2_ipreg_" + suffix,
            "__test_fix2_mlabs_" + suffix,
            "__test_fix2_dreg_" + suffix,
        ]
        database = self.client[self.cfg.main_db]
        self.db = _CollectionDB({
            "ip_registry": database[self._names[0]],
            "machine_labs": database[self._names[1]],
            "docker_ip_registry": database[self._names[2]],
        })

    def tearDown(self):
        for name in self._names:
            self.client[self.cfg.main_db][name].drop()
        self.client.close()

    def _planned_ip_repair(self, extra_id, target):
        return {
            "ip_duplicates": [{
                "ip": "172.31.50.2",
                "repairs": [{
                    "id": extra_id,
                    "ip_numeric": 8292,
                    "to": target,
                    "target_in_use": False,
                }],
            }]
        }

    def test_ip_repair_rechecks_target_taken_after_plan(self):
        self.db["ip_registry"].insert_one(
            {"ip_addr": "172.31.50.2", "ip_numeric": 25090, "status": "available"}
        )
        extra = self.db["ip_registry"].insert_one(
            {"ip_addr": "172.31.50.2", "ip_numeric": 8292, "status": "available"}
        )
        self.db["ip_registry"].insert_one(
            {"ip_addr": "172.31.32.100", "ip_numeric": 8292, "status": "available"}
        )
        repaired, skipped = ip_registry_migration.apply_repair(
            self.db, self._planned_ip_repair(extra.inserted_id, "172.31.32.100")
        )
        self.assertEqual(repaired, 0)
        self.assertTrue(any("in use" in item[2] for item in skipped), skipped)
        self.assertEqual(
            self.db["ip_registry"].find_one({"_id": extra.inserted_id})["ip_addr"],
            "172.31.50.2",
        )

    def test_ip_repair_applies_when_target_is_free(self):
        extra = self.db["ip_registry"].insert_one(
            {"ip_addr": "172.31.50.2", "ip_numeric": 8292, "status": "available"}
        )
        repaired, skipped = ip_registry_migration.apply_repair(
            self.db, self._planned_ip_repair(extra.inserted_id, "172.31.32.100")
        )
        self.assertEqual(repaired, 1)
        self.assertEqual(skipped, [])
        self.assertEqual(
            self.db["ip_registry"].find_one({"_id": extra.inserted_id})["ip_addr"],
            "172.31.32.100",
        )

    def test_docker_repair_rechecks_live_network(self):
        lab = self.db["machine_labs"].insert_one({
            "docker_ip": "10.20.144.15",
            "credentials": {"docker_ip": "10.20.144.15"},
            "instance_hash": "lab-a", "username": "tom", "status": "running",
        })
        checked = []

        def busy(ip):
            checked.append(ip)
            return True

        repaired, skipped = ip_registry_migration.apply_repair(
            self.db, {"docker_repairs": [{"id": lab.inserted_id, "to": "10.20.144.3"}]},
            docker_network_in_use=busy,
        )
        self.assertEqual(repaired, 0)
        self.assertEqual(checked, ["10.20.144.3"])
        self.assertTrue(any("Docker network" in item[2] for item in skipped), skipped)
        doc = self.db["machine_labs"].find_one({"_id": lab.inserted_id})
        self.assertEqual(doc["docker_ip"], "10.20.144.15")

    def test_docker_repair_moves_old_claim_to_keeper(self):
        keeper = self.db["machine_labs"].insert_one({
            "docker_ip": "10.20.144.15",
            "instance_hash": "lab-keep", "username": "tom", "status": "running",
        })
        duplicate = self.db["machine_labs"].insert_one({
            "docker_ip": "10.20.144.15",
            "credentials": {"docker_ip": "10.20.144.15"},
            "instance_hash": "lab-dup", "username": "tom", "status": "running",
        })
        self.db["docker_ip_registry"].insert_one({
            "octet": 15, "ip": "10.20.144.15", "status": "claimed",
            "instance_hash": "lab-dup", "user": "tom",
        })
        repaired, skipped = ip_registry_migration.apply_repair(
            self.db, {"docker_repairs": [{
                "id": duplicate.inserted_id, "to": "10.20.144.3",
                "keep_id": keeper.inserted_id, "ip": "10.20.144.15",
            }]},
            docker_network_in_use=lambda ip: False,
        )
        self.assertEqual(repaired, 1)
        self.assertEqual(skipped, [])
        old = self.db["docker_ip_registry"].find_one({"octet": 15})
        self.assertEqual(old["instance_hash"], "lab-keep")
        new = self.db["docker_ip_registry"].find_one({"octet": 3})
        self.assertEqual(new["instance_hash"], "lab-dup")

    def test_docker_repair_applies_when_network_target_free(self):
        lab = self.db["machine_labs"].insert_one({
            "docker_ip": "10.20.144.15",
            "credentials": {"docker_ip": "10.20.144.15"},
            "instance_hash": "lab-a", "username": "tom", "status": "running",
        })
        repaired, skipped = ip_registry_migration.apply_repair(
            self.db, {"docker_repairs": [{"id": lab.inserted_id, "to": "10.20.144.3"}]},
            docker_network_in_use=lambda ip: False,
        )
        self.assertEqual(repaired, 1)
        self.assertEqual(skipped, [])
        doc = self.db["machine_labs"].find_one({"_id": lab.inserted_id})
        self.assertEqual(doc["docker_ip"], "10.20.144.3")
        self.assertEqual(doc["credentials"]["docker_ip"], "10.20.144.3")


class HostRouteUsesStoredDockerIpTest(unittest.TestCase):
    def test_route_uses_docker_ip_not_tunnel_octet(self):
        from src.BaseOrchestrator import BaseOrchestrator

        orch = object.__new__(BaseOrchestrator)
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return 0, ""

        orch.run = run
        orch.log = lambda *a, **k: None
        orch.config = {"tunnel_ip": "172.31.0."}

        orch.configure_routing("172.31.5.9", "10.20.145.7", "br-test")

        routes = [c for c in calls if c.startswith("ip route add")]
        self.assertEqual(
            routes,
            ["ip route add 172.31.5.9/32 via 10.20.145.7 dev br-test 2>/dev/null || true"],
        )


class DockerRegistryLifecycleTest(unittest.TestCase):
    """Seed/release/reconcile plus every removal path that must release."""

    def setUp(self):
        import pymongo
        from src.config import Config

        self.cfg = Config()
        self.client = pymongo.MongoClient(
            self.cfg.mongo_uri, serverSelectionTimeoutMS=3000
        )
        suffix = uuid.uuid4().hex[:12]
        database = self.client[self.cfg.main_db]
        self._names = [
            "__test_fix2_reg_" + suffix,
            "__test_fix2_labs_" + suffix,
            "__test_fix2_chal_" + suffix,
            "__test_fix2_ctr_" + suffix,
        ]
        self.registry = database[self._names[0]]
        self.labs = database[self._names[1]]
        self.challenges = database[self._names[2]]
        self.counters = database[self._names[3]]
        self.db = _CollectionDB({
            "docker_ip_registry": self.registry,
            "machine_labs": self.labs,
            "challenge_instances": self.challenges,
            "deploy_counters": self.counters,
        })

    def tearDown(self):
        for name in self._names:
            self.client[self.cfg.main_db][name].drop()
        self.client.close()

    def _claim(self, ip, instance):
        octet = int(ip.rsplit(".", 1)[1])
        self.registry.update_one(
            {"octet": octet},
            {"$set": {
                "ip": ip, "status": "claimed",
                "instance_hash": instance, "user": "tom",
            }},
            upsert=True,
        )

    def _status(self, octet):
        return self.registry.find_one({"octet": octet})

    def test_release_returns_claim_and_reclaim_works(self):
        ip = claim_docker_ip(self.registry, "10.20.144.", "lab-a", "tom")
        self.assertTrue(ip)
        self.assertEqual(release_docker_ip(self.registry, "lab-a"), 1)
        row = self._status(int(ip.rsplit(".", 1)[1]))
        self.assertEqual(row["status"], "available")
        self.assertEqual(row["instance_hash"], "")
        self.assertEqual(ip, claim_docker_ip(self.registry, "10.20.144.", "lab-b", "tom"))

    def test_seed_from_machine_labs_claims_and_reports_duplicates(self):
        self.labs.insert_many([
            {"instance_hash": "lab-a", "docker_ip": "10.20.144.7", "username": "tom", "status": "running"},
            {"instance_hash": "lab-b", "docker_ip": "10.20.144.8", "username": "tom", "status": "running"},
            {"instance_hash": "lab-c", "docker_ip": "10.20.144.15", "username": "tom", "status": "running"},
            {"instance_hash": "lab-d", "docker_ip": "10.20.144.15", "username": "tom", "status": "running"},
        ])
        summary = seed_from_machine_labs(self.registry, self.labs, "10.20.144.")
        self.assertEqual(summary["seeded"], 3)
        self.assertEqual(len(summary["conflicts"]), 1)
        self.assertEqual(summary["conflicts"][0]["holder"], "lab-c")
        self.assertEqual(summary["conflicts"][0]["instance"], "lab-d")
        self.assertEqual(self._status(7)["instance_hash"], "lab-a")
        self.assertEqual(self._status(8)["instance_hash"], "lab-b")
        self.assertEqual(self._status(15)["instance_hash"], "lab-c")

    def test_reconcile_reports_missing_stale_and_unclaimed(self):
        self._claim("10.20.144.7", "lab-a")
        self._claim("10.20.144.9", "ghost")
        self.labs.insert_many([
            {"instance_hash": "lab-a", "docker_ip": "10.20.144.7", "status": "running"},
            {"instance_hash": "lab-b", "docker_ip": "10.20.144.8", "status": "running"},
        ])
        report = reconcile(
            self.registry, self.labs,
            running_ips=["10.20.144.7", "10.20.144.8", "10.20.144.20"],
            prefix="10.20.144.",
        )
        self.assertEqual(
            [i["instance"] for i in report["labs_missing_claim"]], ["lab-b"]
        )
        self.assertEqual(
            [i["instance"] for i in report["claims_without_lab"]], ["ghost"]
        )
        self.assertEqual(report["claims_not_running"], ["10.20.144.9"])
        self.assertEqual(
            report["running_unclaimed"], ["10.20.144.20", "10.20.144.8"]
        )

    def test_labc_fail_deploy_releases_claim(self):
        from src.commands.lab import LabCmd

        cmd = LabCmd.__new__(LabCmd)
        cmd.db = self.db
        cmd.log = lambda *a, **k: None
        cmd._set_deploy_field = lambda *a, **k: None
        self.labs.insert_one({"instance_hash": "lab-a", "username": "tom"})
        self._claim("10.20.144.7", "lab-a")
        with self.assertRaises(SystemExit):
            LabCmd._fail_deploy(cmd, "lab-a", "boom")
        self.assertEqual(self._status(7)["status"], "available")

    def test_labc_remove_releases_claim(self):
        from src.commands.lab import LabCmd

        cmd = LabCmd.__new__(LabCmd)
        cmd.db = self.db
        cmd.log = lambda *a, **k: None
        cmd._require_hash = lambda args: "lab-a"
        cmd._get_deploy_data = lambda iid: {"username": None}
        cmd._actor_may_manage = lambda *a, **k: True
        cmd._stop = lambda args: None
        self._claim("10.20.144.7", "lab-a")
        LabCmd._remove(cmd, type("A", (), {"user": "tom"})())
        self.assertEqual(self._status(7)["status"], "available")

    def test_instance_remove_releases_claim(self):
        from src.commands.instance import InstanceCmd

        cmd = InstanceCmd.__new__(InstanceCmd)
        cmd.db = self.db
        cmd.log = lambda *a, **k: None
        cmd._get = lambda iid: {"username": None}
        cmd._actor_may_manage = lambda *a, **k: True
        cmd._stop = lambda args: None
        self._claim("10.20.144.7", "lab-a")
        InstanceCmd._remove(cmd, type("A", (), {"hash": "lab-a", "user": "tom"})())
        self.assertEqual(self._status(7)["status"], "available")

    def test_lab_remove_releases_claim(self):
        from src.Lab import Lab

        lab = Lab.__new__(Lab)
        lab.db = self.db
        lab.session_hash = "lab-a"
        lab._authorize = lambda *a, **k: {}
        lab.stop = lambda: None
        lab.remove_traefik_config = lambda name: None
        self._claim("10.20.144.7", "lab-a")
        Lab.remove(lab)
        self.assertEqual(self._status(7)["status"], "available")

    def test_challenge_remove_releases_claim(self):
        from src.Challenge import Challenge

        ch = Challenge.__new__(Challenge)
        ch.db = self.db
        ch.session_hash = "lab-a"
        ch.log = lambda *a, **k: None
        ch.stop = lambda: None
        self.challenges.insert_one({"instance_hash": "lab-a"})
        self._claim("10.20.144.7", "lab-a")
        Challenge.remove(ch)
        self.assertEqual(self._status(7)["status"], "available")
        self.assertIsNone(self.challenges.find_one({"instance_hash": "lab-a"}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
