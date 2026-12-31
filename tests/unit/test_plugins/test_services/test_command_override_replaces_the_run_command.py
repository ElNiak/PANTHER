"""A service's command_override replaces the run command its manager generates.

The config is loaded with load_full_config, and the real test-case mixins'
setup_services build a server and a picoquic client through a real
PluginManager. The override replaces the generated binary and arguments; the
working directory, timeout and environment stay as generated, so the Docker
Compose entrypoint runs ldd on the override's binary and wraps it as it wraps a
generated command. The compose file is rendered by the environment's
generate_environment_services from the real templates, with the Docker builder
patched and DOCKER_HOST pointing at a dead socket, so no container starts.
"""

import json
import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.config.core.models.service import ServiceConfig
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.plugin_manager import PluginManager

PAIR = """logging:
  level: ERROR
paths:
  output_dir: "{output_dir}"
docker:
  force_build_docker_image: false
tests:
  - name: "command override"
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: {server_implementation}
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
          target: server
"""

OVERRIDE = '\n        command_override: "/bin/echo override"'
DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"
GENERATED_BINARY = "/opt/picoquic/picoquicdemo"

# The singleton classes that code importing them when it runs reaches: the
# config loader imports PluginManager, whose module brings DockerBuilder.
CALL_TIME_SINGLETONS = [
    ("panther.plugins.plugin_manager", "PluginManager"),
    ("panther.core.docker_builder.docker_builder", "DockerBuilder"),
]


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes setup_services reads."""


def singleton_classes():
    """Return each PluginManager and DockerBuilder class the file's code reads."""
    classes = [PluginManager, DockerBuilder]
    for module_name, class_name in CALL_TIME_SINGLETONS:
        current = getattr(sys.modules.get(module_name), class_name, None)
        if current is not None and all(current is not known for known in classes):
            classes.append(current)
    return classes


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep the user-level state under tmp_path and Docker unreachable."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)


@pytest.fixture(autouse=True)
def fresh_singletons():
    """Start and end each test with no event manager, plugin manager or builder."""
    EventManager.reset_instance()
    for singleton_class in singleton_classes():
        singleton_class.reset_singleton()
    yield
    EventManager.reset_instance()
    for singleton_class in singleton_classes():
        singleton_class.reset_singleton()


def build_pair(tmp_path, server_extra="", server_implementation="picoquic"):
    """Load the server and client pair, build its managers; return them by name."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    config_file = tmp_path / "pair.yaml"
    config_file.write_text(
        PAIR.format(
            output_dir=tmp_path / "outputs",
            server_extra=server_extra,
            server_implementation=server_implementation,
        )
    )
    global_config, experiment = ConfigurationManager().load_full_config(
        str(config_file)
    )
    test = experiment.tests[0]
    event_manager = EventManager()
    host = CaseHost()
    host.logger = logging.getLogger("command-override-test")
    host.test_name = test.name
    host.test_config = test
    host.services = test.services
    host.global_config = global_config
    host.event_manager = event_manager
    host.emitter_registry = EmitterRegistry(event_manager)
    host.plugin_manager = PluginManager(
        plugin_directories=None,
        event_manager=event_manager,
        global_config=global_config,
    )
    host.service_managers = []
    host.environment_plugin_manager = []
    host.execution_environment_plugins = []
    host.test_experiment_dir = str(tmp_path / "experiment")
    host.setup_services()
    return {manager.service_name: manager for manager in host.service_managers}


def render(tmp_path, managers):
    """Render the pair's entrypoints and compose file; return the environment."""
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
    env.services_managers = list(managers.values())
    env.initialize(None, out_dir, events, None)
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
    return env


def full_cmd_lines(script):
    """Return the entrypoint's lines that set FULL_CMD from the run command."""
    return [
        line
        for line in script.read_text().split("\n")
        if line.startswith('FULL_CMD="') and not line.startswith('FULL_CMD="$')
    ]


def test_the_override_replaces_the_binary_and_arguments_and_keeps_the_rest(
    tmp_path,
):
    # An lsquic server: its generated run carries an environment to keep.
    generated = build_pair(tmp_path / "generated", server_implementation="lsquic")[
        "server"
    ].initialize_commands()["run_cmd"]
    managers = build_pair(
        tmp_path / "override", OVERRIDE, server_implementation="lsquic"
    )

    server = managers["server"].initialize_commands()["run_cmd"]
    client = managers["client"].initialize_commands()["run_cmd"]

    assert server["command_binary"] == "/bin/echo"
    assert server["command_args"] == "override"
    assert "LD_LIBRARY_PATH" in generated["environment"]
    for key in ("working_dir", "timeout", "environment"):
        assert server[key] == generated[key]
    assert server["timeout"] == 60
    assert client["command_binary"] == GENERATED_BINARY


@pytest.mark.parametrize(
    "override, binary, args",
    [
        ("/bin/true", "/bin/true", ""),
        ("  /bin/bash  run.sh -v  ", "/bin/bash", "run.sh -v"),
    ],
    ids=["binary-only", "blanks-around"],
)
def test_the_first_word_is_the_binary_and_the_rest_its_arguments(
    tmp_path, override, binary, args
):
    managers = build_pair(tmp_path, f"\n        command_override: '{override}'")

    run_cmd = managers["server"].initialize_commands()["run_cmd"]

    assert (run_cmd["command_binary"], run_cmd["command_args"]) == (binary, args)


@pytest.mark.parametrize(
    "override_yaml, args",
    [
        (json.dumps("/bin/echo -a\n-b"), "-a -b"),
        (json.dumps("/bin/echo -a\r\n-b"), "-a -b"),
        (json.dumps("/bin/echo -a\r-b"), "-a -b"),
        ("|\n          /bin/echo -a\n          -b", "-a -b"),
        (json.dumps("/bin/echo -a\t-b"), "-a\t-b"),
        (json.dumps("/bin/echo -a\x85-b"), "-a -b"),
        (json.dumps("/bin/echo -a\u2028-b"), "-a -b"),
        (json.dumps("/bin/echo -a\u2029-b"), "-a -b"),
        (json.dumps("/bin/echo -a\x0b-b"), "-a -b"),
        (json.dumps("/bin/echo -a\x0c-b"), "-a -b"),
    ],
    ids=[
        "line-feed",
        "crlf",
        "carriage-return",
        "block-scalar",
        "tab-kept",
        "next-line",
        "line-separator",
        "paragraph-separator",
        "vertical-tab",
        "form-feed",
    ],
)
def test_each_line_break_of_the_override_separates_like_one_space(
    tmp_path, override_yaml, args
):
    managers = build_pair(tmp_path, f"\n        command_override: {override_yaml}")

    run_cmd = managers["server"].initialize_commands()["run_cmd"]

    assert (run_cmd["command_binary"], run_cmd["command_args"]) == ("/bin/echo", args)


def test_an_override_that_is_not_text_keeps_the_generated_command(tmp_path):
    server = build_pair(tmp_path)["server"]
    generated = {"command_binary": GENERATED_BINARY, "command_args": "-p 4443"}
    server.service_config_to_test = MagicMock()

    assert server.apply_command_override(generated) is generated


def test_the_field_states_its_limits_and_sits_in_the_general_category():
    field = ServiceConfig.model_json_schema()["properties"]["command_override"]

    assert field["category"] == "general"
    for limit in (
        "contain a '/'",
        "double quote",
        "backslash",
        "backtick",
        "every $ in the text is expanded",
        "a backslash does not stop it",
        "an unmatched quote makes bash -c fail",
        "at a host position",
        "after the start, whitespace,",
        "replaces it with the service's address when the name resolves",
        "a name that does not resolve is kept, with a WARNING",
        "write it as ./picoquic_server/run",
    ):
        assert limit in field["description"]


def test_a_blank_override_keeps_the_generated_command(tmp_path):
    generated = build_pair(tmp_path / "generated")["server"].initialize_commands()
    managers = build_pair(tmp_path / "blank", "\n        command_override: '   '")

    run_cmd = managers["server"].initialize_commands()["run_cmd"]

    assert run_cmd == generated["run_cmd"]


def test_the_compose_entrypoint_runs_and_checks_the_override(tmp_path):
    managers = build_pair(tmp_path, OVERRIDE)

    env = render(tmp_path, managers)

    server_script = tmp_path / "out" / "entrypoint_server.sh"
    client_script = tmp_path / "out" / "entrypoint_client.sh"
    assert full_cmd_lines(server_script) == ['FULL_CMD="/bin/echo override"']
    assert "ldd /bin/echo " in server_script.read_text()
    [client_cmd] = full_cmd_lines(client_script)
    assert client_cmd.startswith(f'FULL_CMD="{GENERATED_BINARY} ')
    compose = yaml.safe_load(Path(env.services_network_config_file_path).read_text())
    assert "command" not in compose["services"]["server"]


def test_the_docker_service_keys_carry_no_command(tmp_path):
    managers = build_pair(tmp_path, OVERRIDE)

    config = managers["server"].service_config_to_test

    assert config.command_override == "/bin/echo override"
    assert "command" not in config.to_docker_service()
