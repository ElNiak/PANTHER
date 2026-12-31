"""Tests for docker_compose plugin config_schema (the auxiliary network)."""

import pytest


def test_auxiliary_network_config_defaults():
    """AuxiliaryNetworkConfig defaults to panther_aux_network on 10.0.0.0/24."""
    from panther.plugins.environments.network_environment.docker_compose.config_schema import (
        AuxiliaryNetworkConfig,
    )

    cfg = AuxiliaryNetworkConfig()
    assert cfg.name == "panther_aux_network"
    assert cfg.subnet == "10.0.0.0/24"


def test_auxiliary_network_config_custom():
    """AuxiliaryNetworkConfig accepts custom name and subnet."""
    from panther.plugins.environments.network_environment.docker_compose.config_schema import (
        AuxiliaryNetworkConfig,
    )

    cfg = AuxiliaryNetworkConfig(name="custom_aux", subnet="192.168.99.0/24")
    assert cfg.name == "custom_aux"
    assert cfg.subnet == "192.168.99.0/24"


def test_auxiliary_network_config_extra_forbid():
    """AuxiliaryNetworkConfig must reject unknown fields (extra='forbid')."""
    from pydantic import ValidationError

    from panther.plugins.environments.network_environment.docker_compose.config_schema import (
        AuxiliaryNetworkConfig,
    )

    with pytest.raises(ValidationError):
        AuxiliaryNetworkConfig(name="x", subnet="10.0.0.0/24", driver="bridge")  # noqa


def test_docker_compose_config_auxiliary_network_default_none():
    """DockerComposeConfig.auxiliary_network defaults to None."""
    from panther.plugins.environments.network_environment.docker_compose.config_schema import (
        DockerComposeConfig,
    )

    cfg = DockerComposeConfig()
    assert cfg.auxiliary_network is None


def test_docker_compose_config_auxiliary_network_round_trip():
    """DockerComposeConfig.auxiliary_network round-trips through model_dump/model_validate."""
    from panther.plugins.environments.network_environment.docker_compose.config_schema import (
        DockerComposeConfig,
    )

    cfg = DockerComposeConfig.model_validate(
        {
            "auxiliary_network": {"name": "test_aux", "subnet": "10.0.0.0/16"},
        }
    )
    assert cfg.auxiliary_network is not None
    assert cfg.auxiliary_network.name == "test_aux"
    assert cfg.auxiliary_network.subnet == "10.0.0.0/16"
    payload = cfg.model_dump()
    assert payload["auxiliary_network"] == {"name": "test_aux", "subnet": "10.0.0.0/16"}


# ============================================================================
# Render-context helper tests (one auxiliary IP per service + schema defaults)
# ============================================================================


def test_auxiliary_network_render_context_uses_schema_defaults_when_unset():
    """Render context picks defaults from AuxiliaryNetworkConfig(), not duplicated literals."""
    from panther.plugins.environments.network_environment.docker_compose.config_schema import (
        AuxiliaryNetworkConfig,
    )
    from panther.plugins.environments.network_environment.docker_compose.docker_compose import (
        DockerComposeEnvironment,
    )

    env = DockerComposeEnvironment.__new__(DockerComposeEnvironment)
    env.env_config_to_test = type("E", (), {"auxiliary_network": None})()
    expected = AuxiliaryNetworkConfig()

    ctx = env._auxiliary_network_render_context([])
    assert ctx["aux_network_name"] == expected.name
    assert ctx["aux_network_subnet"] == expected.subnet
    assert ctx["any_service_has_secondary_endpoints"] is False


def test_auxiliary_network_render_context_raises_on_multi_secondary():
    """Multi-secondary-endpoint per service must fail loud, not silently drop entries."""
    from panther.plugins.environments.network_environment.docker_compose.docker_compose import (
        DockerComposeEnvironment,
    )

    env = DockerComposeEnvironment.__new__(DockerComposeEnvironment)
    env.env_config_to_test = type("E", (), {"auxiliary_network": None})()

    bad_service = type(
        "S",
        (),
        {
            "service_name": "ivy_tester",
            "service_config_to_test": type(
                "C",
                (),
                {"secondary_endpoints": {"bgp_c": "10.0.0.2", "bgp_d": "10.0.0.3"}},
            )(),
        },
    )()

    with pytest.raises(ValueError, match="secondary_endpoints"):
        env._auxiliary_network_render_context([bad_service])


# ============================================================================
# Template Render Tests
# ============================================================================


def _render_compose(tmp_path, secondary_endpoints):
    """Render docker-compose.yml through generate_environment_services; parse it.

    A server and an ivy_tester are rendered; the tester declares
    ``secondary_endpoints``. Only the entrypoint scripts and the Docker
    builder are replaced, so the render context is the one production builds.
    """
    from pathlib import Path
    from types import SimpleNamespace
    from unittest.mock import patch

    import yaml

    from panther.core.observer.management.event_manager import EventManager
    from panther.plugins.environments.network_environment.docker_compose.config_schema import (
        DockerComposeConfig,
    )
    from panther.plugins.environments.network_environment.docker_compose.docker_compose import (
        DockerComposeEnvironment,
    )

    def service(name, tester, endpoints):
        return SimpleNamespace(
            service_name=name,
            implementation_name="ivy_tester" if tester else "frr",
            docker_image_tag=f"{name}:latest",
            environments={},
            volumes=[],
            run_cmd={"run_cmd": {"working_dir": "/app"}},
            is_tester=lambda: tester,
            service_config_to_test=SimpleNamespace(
                secondary_endpoints=endpoints,
                ports=[],
                generate_new_certificates=False,
            ),
        )

    def write_entrypoint(service, paths, timestamp, script_path, template_path):
        Path(script_path).touch()

    EventManager.reset_instance()
    try:
        events = EventManager()
        env = DockerComposeEnvironment(
            env_config_to_test=DockerComposeConfig(),
            output_dir=str(tmp_path),
            env_type="network_environment",
            env_sub_type="docker_compose",
            event_manager=events,
        )
        env.services_managers = [
            service("server", False, {}),
            service("ivy_tester", True, secondary_endpoints),
        ]
        env.initialize(None, tmp_path, events, None)
        env.generate_entrypoint_with_structured_args = write_entrypoint
        with patch("panther.core.docker_builder.DockerBuilder") as builder:
            builder.get_instance.return_value.get_target_platform.return_value = (
                "linux/amd64"
            )
            env.generate_environment_services(
                paths={
                    "output_dir": str(tmp_path),
                    "log_dir": str(tmp_path / "logs"),
                    "template_dir": "t",
                },
                timestamp="run_timestamp",
            )
        return yaml.safe_load(Path(env.services_network_config_file_path).read_text())
    finally:
        EventManager.reset_instance()


def test_template_renders_aux_network_for_service_with_secondary_endpoints(tmp_path):
    """Service with secondary_endpoints declared -> aux network appears in render."""
    parsed = _render_compose(tmp_path, {"bgp_c": "10.0.0.2"})

    tester = parsed["services"]["ivy_tester"]
    assert "panther_network" in tester["networks"]
    assert tester["networks"]["panther_aux_network"]["ipv4_address"] == "10.0.0.2"
    assert "panther_aux_network" not in parsed["services"]["server"]["networks"]
    assert (
        parsed["networks"]["panther_aux_network"]["ipam"]["config"][0]["subnet"]
        == "10.0.0.0/24"
    )
    assert tester["environment"]["AUX_NETWORK_SUBNET"] == "10.0.0.0/24"


def test_template_omits_aux_network_when_no_secondary_endpoints(tmp_path):
    """No secondary_endpoints -> no aux network in render."""
    from panther.plugins.environments.network_environment.docker_compose.config_schema import (
        AuxiliaryNetworkConfig,
    )

    aux_network = AuxiliaryNetworkConfig().name
    parsed = _render_compose(tmp_path, {})

    for name in ("server", "ivy_tester"):
        assert "panther_network" in parsed["services"][name]["networks"]
        assert aux_network not in parsed["services"][name]["networks"]
    assert "panther_network" in parsed["networks"]
    assert aux_network not in parsed["networks"]
