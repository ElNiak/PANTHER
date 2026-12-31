"""A manager without a run command of its own starts the binary its hook names.

ServiceManagerMixin.generate_run_command is the run command of a manager whose
class renders none. When the manager has a binary path hook, as every manager
on the QUIC base has, the run starts that path from /app with no arguments;
any other manager gets the echo placeholder, which starts nothing. A manager
with a run command of its own keeps it.

The QUIC managers are built as an experiment builds them: the config is
loaded with load_full_config, and the real test-case mixins' setup_services
create the managers through a real PluginManager, with DOCKER_HOST pointing at
a dead socket so no image check reaches a Docker daemon. Each test starts and
ends with no event manager, plugin manager or Docker builder singleton, and
restores the variables a builder's first initialization writes.

Every shipped QUIC manager renders a run command of its own, so the
placeholder is read through stand-ins, and through quic_go's manager with the
placeholder put back in place of its own run command: its binary hook names
``server`` or ``client`` after the role, and the placeholder sets no
working_dir, so the hook's path is that bare name.
"""

import logging
import os
from types import SimpleNamespace

import pytest

from panther.config import ConfigurationManager
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.plugins.plugin_manager import PluginManager
from panther.plugins.services.service_manager_mixin import ServiceManagerMixin

DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"
BUILDER_VARIABLES = ["DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DOCKER_PY_VERBOSE"]

PAIR = """logging:
  level: ERROR
paths:
  output_dir: "{output_dir}"
docker:
  force_build_docker_image: false
tests:
  - name: "own run command"
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: {server}
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server
        ports:
          - "4443:4443"{server_extra}
      client:
        implementation:
          name: {client}
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: client
          target: server
"""

ECHO_PLACEHOLDER = {
    "working_dir": "/app",
    "command_binary": "echo",
    "command_args": "No run command implemented",
    "timeout": 7,
    "environment": {},
}


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes setup_services reads."""


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep the user-level state under tmp_path and Docker unreachable."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)


@pytest.fixture(autouse=True)
def restored_builder_variables():
    """Restore the variables a Docker builder's first initialization writes."""
    saved = {name: os.environ.get(name) for name in BUILDER_VARIABLES}
    yield
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


@pytest.fixture(autouse=True)
def fresh_singletons():
    """Start and end each test with no event manager, plugin manager or builder."""
    EventManager.reset_instance()
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()
    yield
    EventManager.reset_instance()
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()


def on_the_placeholder(manager):
    """Give a built manager the placeholder in place of its own run command."""
    manager.__class__ = type(
        f"{type(manager).__name__}OnThePlaceholder",
        (type(manager),),
        {"generate_run_command": ServiceManagerMixin.generate_run_command},
    )
    return manager


def build_pair(tmp_path, server, client, server_extra=""):
    """Load a server and client pair and build its managers; return them by name."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    config_file = tmp_path / "pair.yaml"
    config_file.write_text(
        PAIR.format(
            output_dir=tmp_path / "outputs",
            server=server,
            client=client,
            server_extra=server_extra,
        )
    )
    global_config, experiment = ConfigurationManager().load_full_config(
        str(config_file)
    )
    [test] = experiment.tests
    event_manager = EventManager()
    host = CaseHost()
    host.logger = logging.getLogger("own-run-command-test")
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


class StandInWithoutHook(ServiceManagerMixin):
    """A manager that renders no run command and has no binary path hook."""

    def __init__(self):
        self.service_config_to_test = SimpleNamespace(timeout=7)


class StandInWithUncallableHook(StandInWithoutHook):
    """A manager whose binary path hook is not callable."""

    _get_binary_path = None


class StandInWithHook(StandInWithoutHook):
    """A manager that renders no run command and names its binary."""

    def _get_binary_path(self):
        return "/opt/stand-in/bin/stand-in-server"


@pytest.mark.parametrize(
    ("service", "binary"),
    [("server", "server"), ("client", "client")],
)
def test_the_placeholder_starts_the_binary_quic_go_s_hook_names_for_its_role(
    tmp_path, service, binary
):
    manager = on_the_placeholder(build_pair(tmp_path, "quic_go", "quic_go")[service])

    generated = manager.generate_run_command()
    run_cmd = manager.initialize_commands()["run_cmd"]

    assert (
        generated["working_dir"],
        generated["command_binary"],
        generated["command_args"],
    ) == ("/app", binary, "")
    assert (run_cmd["working_dir"], run_cmd["command_binary"]) == ("/app", binary)


def test_a_configured_working_directory_keeps_the_placeholder_s_bare_binary(
    tmp_path,
):
    extra = '\n        working_directory: "/opt/quic-go"'
    server = on_the_placeholder(
        build_pair(tmp_path, "quic_go", "quic_go", extra)["server"]
    )

    run_cmd = server.initialize_commands()["run_cmd"]

    assert (run_cmd["working_dir"], run_cmd["command_binary"]) == (
        "/opt/quic-go",
        "server",
    )


@pytest.mark.parametrize(
    ("implementation", "working_dir", "binary"),
    [
        ("picoquic", "/opt/picoquic", "/opt/picoquic/picoquicdemo"),
        ("aioquic", "/opt/aioquic/examples", "/usr/local/bin/aioquic-python"),
        ("quiche", "/opt/quiche", "/opt/quiche/target/debug/quiche-server"),
        ("quic_go", "/opt/quic-go", "/opt/quic-go/server/server"),
    ],
    ids=["c", "python", "rust", "go"],
)
def test_a_manager_with_its_own_run_command_keeps_it(
    tmp_path, implementation, working_dir, binary
):
    server = build_pair(tmp_path, implementation, "picoquic")["server"]

    generated = server.generate_run_command()

    assert "generate_run_command" in vars(type(server))
    assert (generated["working_dir"], generated["command_binary"]) == (
        working_dir,
        binary,
    )
    assert generated["command_args"]


def test_the_placeholder_starts_the_path_the_hook_returns():
    assert StandInWithHook().generate_run_command() == {
        "working_dir": "/app",
        "command_binary": "/opt/stand-in/bin/stand-in-server",
        "command_args": "",
        "timeout": 7,
        "environment": {},
    }


@pytest.mark.parametrize(
    "stand_in",
    [StandInWithoutHook, StandInWithUncallableHook],
    ids=["no-hook", "uncallable-hook"],
)
def test_a_manager_without_a_binary_hook_gets_the_echo_placeholder(stand_in):
    assert stand_in().generate_run_command() == ECHO_PLACEHOLDER
