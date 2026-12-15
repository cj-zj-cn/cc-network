# Modified for CC Network — isolate subprocess tests from user configuration.
"""Test the E2E harness itself — spawn, check, kill."""


from tests.e2e.harness import E2EHarness


def test_child_is_local_and_ignores_user_configuration(monkeypatch):
    from unittest.mock import patch
    from mycellm.config.settings import MycellmSettings

    monkeypatch.setenv("MYCELLM_DB_URL", "not-a-test-db")
    monkeypatch.setenv("MYCELLM_RELAY_BACKENDS", "http://external.invalid")
    monkeypatch.setenv("MYCELLM_QUIC_HOST", "0.0.0.0")
    harness = E2EHarness(node_count=1)
    node, = harness.setup()
    try:
        with patch("tests.e2e.harness.subprocess.Popen") as spawn:
            harness.start_node(node)
            options = spawn.call_args.kwargs
        env = options["env"]
        assert options.get("cwd") == node.data_dir
        assert env["XDG_CONFIG_HOME"] == str(node.data_dir / "config")
        assert not env.get("MYCELLM_DB_URL")
        assert not env.get("MYCELLM_RELAY_BACKENDS")
        assert env["MYCELLM_QUIC_HOST"] == "127.0.0.1"
        assert env["MYCELLM_NAT_DISCOVERY_ENABLED"] == "false"
        monkeypatch.setenv("MYCELLM_NAT_DISCOVERY_ENABLED", "false")
        assert not MycellmSettings().nat_discovery_enabled
    finally:
        harness.teardown()


def test_harness_setup():
    """Test that harness creates node configs correctly."""
    harness = E2EHarness(base_port=19420, node_count=3)
    try:
        nodes = harness.setup()
        assert len(nodes) == 3

        # Check port assignment
        assert nodes[0].api_port == 19420
        assert nodes[1].api_port == 19430
        assert nodes[2].api_port == 19440

        # Check data dirs exist
        for node in nodes:
            assert node.data_dir.exists()
    finally:
        harness.teardown()


def test_harness_provision_identity():
    """Test that identity provisioning creates keys and certs."""
    harness = E2EHarness(base_port=19520, node_count=1)
    try:
        nodes = harness.setup()
        harness.provision_identity(nodes[0])

        keys_dir = nodes[0].data_dir / "keys"
        certs_dir = nodes[0].data_dir / "certs"

        assert (keys_dir / "account.key").exists()
        assert (keys_dir / "device-default.key").exists()
        assert (certs_dir / "device-default.cert").exists()
    finally:
        harness.teardown()
