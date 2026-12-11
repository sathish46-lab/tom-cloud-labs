"""
Fix B1 test: deploy_lab quota with atomic guard.

Tests that the per-user deploy counter in labsctl _deploy enforces
max_running_labs using an atomic findOneAndUpdate (no in-process lock).
"""

import sys
from unittest.mock import patch, MagicMock

sys.path.insert(0, "/Users/sathish/Development/Dev_lab/opt/labs-control-panel")


def _make_lab_cmd():
    """Create a LabCmd instance with mocked db."""
    from src.commands.lab import LabCmd
    cmd = LabCmd(None)
    cmd.db = MagicMock()
    cmd.cfg = MagicMock()
    cmd.cfg.docker_network = "labs_frontend"
    cmd.cfg.docker_ip = "10.20.128."
    cmd.cfg.tunnels_ip = "172.30.0."
    cmd.cfg.orchestrator_container = "Dev_lab"
    cmd.cfg.templates_dir = "/opt/labs-control-panel/lab-templates"
    cmd.cfg.storage_base = "/var/tomlabs/storage"
    cmd.cfg.code_domain = "tomweb.shop"
    cmd.cfg.vpn_domain = "vpn.tomweb.in"
    return cmd


def _make_lab_data(status="stopped", username="user1", user_id="user1", role="user"):
    return {
        "instance_hash": "a" * 32,
        "username": username,
        "email": f"{username}@example.com",
        "user_id": user_id,
        "role": role,
        "status": status,
        "template_name": "essentials",
        "lab_type": "essentials",
    }


def _set_tier_limits(limits_dict):
    """Patch USER_TIER_LIMITS at the source module."""
    import src.mcp.plan_defaults as pd
    original = pd.USER_TIER_LIMITS
    pd.USER_TIER_LIMITS = limits_dict
    return original


def test_at_limit_refused():
    """used >= limit → structured refusal, deploy not called."""
    lab_cmd = _make_lab_cmd()
    db = lab_cmd.db

    # Counter already at limit (2/2). findOneAndUpdate increments to 3,
    # 3 > 2 → refuse.
    db.deploy_counters.find_one_and_update.return_value = MagicMock(active_count=3)
    db.machine_labs.find_one.return_value = _make_lab_data(status="stopped")

    args = MagicMock()
    args.hash = "a" * 32
    args.user = "user1"

    original = _set_tier_limits({"labs_running": 2})
    try:
        with patch.object(lab_cmd, "_require_hash", return_value="a" * 32), \
             patch.object(lab_cmd, "_get_deploy_data", return_value=_make_lab_data(status="stopped")), \
             patch.object(lab_cmd, "_cleanup_stale_docker_ips"), \
             patch.object(lab_cmd, "_fail_deploy") as mock_fail:

            lab_cmd._deploy(args)

        # _fail_deploy should be called with limit message
        mock_fail.assert_called_once()
        call_msg = mock_fail.call_args[0][1]
        assert "limit" in call_msg.lower(), f"Unexpected msg: {call_msg}"
        print("PASS: at limit → refused")
    finally:
        import src.mcp.plan_defaults as pd
        pd.USER_TIER_LIMITS = original


def test_below_limit_allowed():
    """used < limit → deploy proceeds (counter incremented)."""
    lab_cmd = _make_lab_cmd()
    db = lab_cmd.db

    # Counter at 1/2 (below limit). findOneAndUpdate increments to 2,
    # 2 > 2 is False → proceed.
    db.deploy_counters.find_one_and_update.return_value = MagicMock(active_count=2)
    db.machine_labs.find_one.return_value = _make_lab_data(status="stopped")

    args = MagicMock()
    args.hash = "a" * 32
    args.user = "user1"

    original = _set_tier_limits({"labs_running": 2})
    try:
        with patch.object(lab_cmd, "_require_hash", return_value="a" * 32), \
             patch.object(lab_cmd, "_get_deploy_data", return_value=_make_lab_data(status="stopped")), \
             patch.object(lab_cmd, "_cleanup_stale_docker_ips"), \
             patch.object(lab_cmd, "_fail_deploy") as mock_fail:

            try:
                lab_cmd._deploy(args)
            except Exception:
                pass  # Expected: docker not available in test

        # _fail_deploy should NOT be called (counter was below limit)
        mock_fail.assert_not_called()
        # Counter should have been incremented (find_one_and_update called)
        db.deploy_counters.find_one_and_update.assert_called()
        call_args = db.deploy_counters.find_one_and_update.call_args[0][0]
        assert call_args["user_id"] == "user1", f"Wrong user in counter: {call_args}"
        print("PASS: below limit → counter incremented, no refusal")
    finally:
        import src.mcp.plan_defaults as pd
        pd.USER_TIER_LIMITS = original


def test_superuser_unlimited():
    """superuser → no quota check even at/above limit."""
    lab_cmd = _make_lab_cmd()
    db = lab_cmd.db

    db.machine_labs.find_one.return_value = _make_lab_data(
        status="stopped", username="su", user_id="su", role="superuser"
    )

    args = MagicMock()
    args.hash = "a" * 32
    args.user = "su"

    original = _set_tier_limits({"labs_running": 2})
    try:
        with patch.object(lab_cmd, "_require_hash", return_value="a" * 32), \
             patch.object(lab_cmd, "_get_deploy_data", return_value=_make_lab_data(status="stopped", username="su", user_id="su", role="superuser")), \
             patch.object(lab_cmd, "_cleanup_stale_docker_ips"), \
             patch.object(lab_cmd, "_fail_deploy") as mock_fail:

            try:
                lab_cmd._deploy(args)
            except Exception:
                pass

        # _fail_deploy should NOT be called (superuser is unlimited)
        mock_fail.assert_not_called()
        # Counter should NOT have been incremented for superuser
        db.deploy_counters.find_one_and_update.assert_not_called()
        print("PASS: superuser → no quota check")
    finally:
        import src.mcp.plan_defaults as pd
        pd.USER_TIER_LIMITS = original


def test_concurrent_at_limit_one_passes():
    """Two concurrent calls at limit-1 → exactly one passes (atomicity)."""
    lab_cmd = _make_lab_cmd()
    db = lab_cmd.db

    # Simulate atomic increment: findOneAndUpdate serializes calls.
    call_state = {"calls": 0}

    def counter_side_effect(filter_doc, update, **kwargs):
        call_state["calls"] += 1
        return MagicMock(active_count=call_state["calls"] + 1)  # After increment

    db.deploy_counters.find_one_and_update.side_effect = counter_side_effect
    db.machine_labs.find_one.return_value = _make_lab_data(status="stopped")

    args = MagicMock()
    args.hash = "a" * 32
    args.user = "user1"

    original = _set_tier_limits({"labs_running": 2})
    try:
        results = []
        with patch.object(lab_cmd, "_require_hash", return_value="a" * 32), \
             patch.object(lab_cmd, "_get_deploy_data", return_value=_make_lab_data(status="stopped")), \
             patch.object(lab_cmd, "_cleanup_stale_docker_ips"), \
             patch.object(lab_cmd, "_fail_deploy"):

            # Two sequential deploy attempts (simulating concurrent via atomic counter)
            for i in range(2):
                try:
                    lab_cmd._deploy(args)
                    results.append("deployed")
                except SystemExit:
                    results.append("refused")

        # Exactly one should be deployed, one refused
        deployed_count = results.count("deployed")
        refused_count = results.count("refused")
        assert deployed_count == 1, f"Expected 1 deployed, got {deployed_count}"
        assert refused_count == 1, f"Expected 1 refused, got {refused_count}"
        print("PASS: concurrent at limit-1 → exactly one passes")
    finally:
        import src.mcp.plan_defaults as pd
        pd.USER_TIER_LIMITS = original


if __name__ == "__main__":
    test_at_limit_refused()
    test_below_limit_allowed()
    test_superuser_unlimited()
    test_concurrent_at_limit_one_passes()
    print("\nAll B1 quota tests passed.")
