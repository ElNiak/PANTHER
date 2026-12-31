"""A service's restart_policy and depends_on reach its rendered docker-compose service.

The config is loaded the way `panther run` loads it, each service's loaded
config is carried by its service manager, and the compose file is rendered by
the environment's generate_environment_services from the real template. A
client's rendered depends_on also lists its protocol target, which rendering
adds; the loaded config keeps only the declared list.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

PAIR = """tests:
  - name: "compose keys"
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server
        ports:
          - "4443:4443"{server_extra}
      client:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: client
          target: server{client_extra}
"""


def forget_user_state_singletons():
    """Drop the plugin manager and Docker builder, so the next load builds them anew.

    Both are process singletons that fix their user-level paths under HOME when
    first built. The imports run at call time, so they reach the classes the
    configuration manager loads, even after another test re-imported panther.
    """
    from panther.core.docker_builder.docker_builder import DockerBuilder
    from panther.plugins.plugin_manager import PluginManager

    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()


@pytest.fixture(autouse=True)
def home_in_tmp_path(tmp_path, monkeypatch):
    """Keep load_full_config's user-level state under tmp_path, not the real home."""
    forget_user_state_singletons()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    yield
    forget_user_state_singletons()


@pytest.fixture(scope="module")
def singletons_built_under_another_home(tmp_path_factory):
    """Build the user-state singletons by one load under a HOME of their own."""
    other = tmp_path_factory.mktemp("another_home")
    home = other / "home"
    home.mkdir()
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setenv("HOME", str(home))
        load_services(other)


def load_services(tmp_path, server_extra="", client_extra=""):
    """Load a picoquic pair through load_full_config; return its service configs."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        PAIR.format(server_extra=server_extra, client_extra=client_extra)
    )
    _, experiment = ConfigurationManager().load_full_config(str(config_file))
    return experiment.tests[0].services


def service_manager(name, service_config, tester=False):
    """A service manager carrying its loaded config and the members the render reads."""
    return SimpleNamespace(
        service_name=name,
        implementation_name="picoquic",
        docker_image_tag="picoquic-rfc9000:latest",
        environments={},
        volumes=[],
        run_cmd={"run_cmd": {"working_dir": "/app"}},
        is_tester=lambda: tester,
        service_config_to_test=service_config,
    )


def render_compose_text(tmp_path, services):
    """Render docker-compose.yml through generate_environment_services; read it."""
    events = EventManager()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(out_dir),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = [
        service_manager(name, config) for name, config in services.items()
    ]
    env.initialize(None, out_dir, events, None)

    def write_entrypoint(service, paths, timestamp, script_path, template_path):
        Path(script_path).touch()

    env.generate_entrypoint_with_structured_args = write_entrypoint
    with patch("panther.core.docker_builder.DockerBuilder") as builder:
        builder.get_instance.return_value.get_target_platform.return_value = (
            "linux/amd64"
        )
        env.generate_environment_services(
            paths={
                "output_dir": str(out_dir),
                "log_dir": str(out_dir / "logs"),
                "template_dir": "t",
            },
            timestamp="run_timestamp",
        )
    return Path(env.services_network_config_file_path).read_text()


def render_compose(tmp_path, services):
    """Render docker-compose.yml through generate_environment_services; parse it."""
    return yaml.safe_load(render_compose_text(tmp_path, services))


def test_by_default_every_service_restarts_no_and_a_client_depends_on_its_target(
    tmp_path,
):
    services = load_services(tmp_path)

    compose = render_compose(tmp_path, services)

    assert services["client"].depends_on == []
    for name in ("server", "client"):
        rendered = compose["services"][name]
        assert rendered["restart"] == "no"
        assert isinstance(rendered["restart"], str)
        assert "command" not in rendered
    assert "depends_on" not in compose["services"]["server"]
    assert compose["services"]["client"]["depends_on"] == ["server"]


def test_a_configured_restart_policy_and_depends_on_are_rendered(tmp_path):
    services = load_services(
        tmp_path,
        server_extra='\n        restart_policy: "always"',
        client_extra="\n        depends_on:\n          - server",
    )

    compose = render_compose(tmp_path, services)

    server = compose["services"]["server"]
    client = compose["services"]["client"]
    assert server["restart"] == "always"
    assert client["restart"] == "no"
    assert "depends_on" not in server
    assert client["depends_on"] == ["server"]
    assert services["client"].depends_on == ["server"]


def test_a_valid_depends_on_name_renders_as_a_double_quoted_scalar(tmp_path):
    services = load_services(
        tmp_path, client_extra="\n        depends_on:\n          - server"
    )

    text = render_compose_text(tmp_path, services)

    assert '      - "server"\n' in text.splitlines(keepends=True)


THIRD_SERVICE = """
      '{name}':
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server"""


@pytest.mark.parametrize("name", ['ser"ver', "ser\\ver"], ids=["quote", "backslash"])
def test_a_depends_on_name_reads_back_unchanged(tmp_path, name):
    # The odd name is a third service of the test, which the client depends on
    # besides its target.
    services = load_services(
        tmp_path,
        client_extra=f"\n        depends_on:\n          - '{name}'"
        + THIRD_SERVICE.format(name=name),
    )

    compose = render_compose(tmp_path, services)

    assert services["client"].depends_on == [name]
    assert name in compose["services"]
    assert compose["services"]["client"]["depends_on"] == [name, "server"]


@pytest.mark.parametrize(
    "client_extra",
    ["", "\n        depends_on:\n          - server"],
    ids=["no_depends_on", "depends_on"],
)
def test_the_compose_file_carries_no_template_comment_on_depends_on(
    tmp_path, client_extra
):
    services = load_services(tmp_path, client_extra=client_extra)

    text = render_compose_text(tmp_path, services)

    assert "Compose starts" not in text
    assert "role-based" not in text


@pytest.mark.parametrize("policy", ["no", "on-failure", "unless-stopped"])
def test_the_restart_value_stays_a_string_in_yaml(tmp_path, policy):
    services = load_services(
        tmp_path, server_extra=f'\n        restart_policy: "{policy}"'
    )

    compose = render_compose(tmp_path, services)

    assert compose["services"]["server"]["restart"] == policy


def test_a_command_override_does_not_become_a_compose_command(tmp_path):
    services = load_services(
        tmp_path, server_extra='\n        command_override: "echo override"'
    )

    compose = render_compose(tmp_path, services)

    for name in ("server", "client"):
        assert "command" not in compose["services"][name]
    assert compose["services"]["server"]["entrypoint"][:2] == ["/bin/bash", "-c"]


@pytest.mark.usefixtures("singletons_built_under_another_home")
def test_a_load_keeps_its_user_state_under_this_tests_home(tmp_path):
    load_services(tmp_path)

    assert sorted(p.name for p in (tmp_path / "home").iterdir()) == [".panther"]
