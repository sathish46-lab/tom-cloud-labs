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
from src.docker_ip_allocator import claim as claim_docker_ip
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
        row = self.db.ip_registry.find_one(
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
            count = self.db.ip_registry.count_documents({"ip_addr": dup["ip"]})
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
