"""A service's working_directory and volumes reach its run under Docker Compose.

The config is loaded with load_full_config, and the real test-case mixins'
setup_services build a picoquic server and client through a real
PluginManager. The server's working_directory becomes its run's working
directory, which the compose file renders as the container's working_dir; its
volumes join the manager's mounts, a relative or home-relative host path made
absolute, so the compose file mounts them. Neither key is left in the config's
Docker service keys. A named volume, which the compose file does not declare,
is refused at load. The compose file is rendered by the environment's
generate_environment_services from the real templates, with the Docker builder
patched and DOCKER_HOST pointing at a dead socket, so no container starts.
"""

import logging
import os
import sys
from pathlib import Path
from unittest.mock import patch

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
  - name: "working directory and volumes"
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
          target: server
"""

WORKING_DIRECTORY = "/srv/wd"
SERVER_EXTRA = (
    f"\n        working_directory: {WORKING_DIRECTORY}"
    '\n        volumes: ["/host/d:/app/d", "./rel:/app/rel:ro", "~/cache:/app/cache"]'
)
DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"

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
    """Keep the user-level state under tmp_path, the run there, Docker unreachable."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)
    monkeypatch.chdir(tmp_path)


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


def build_pair(tmp_path, server_extra=""):
    """Load the server and client pair, build its managers; return them by name."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    config_file = tmp_path / "pair.yaml"
    config_file.write_text(
        PAIR.format(output_dir=tmp_path / "outputs", server_extra=server_extra)
    )
    global_config, experiment = ConfigurationManager().load_full_config(
        str(config_file)
    )
    test = experiment.tests[0]
    event_manager = EventManager()
    host = CaseHost()
    host.logger = logging.getLogger("working-directory-test")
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
    """Render the pair's entrypoints and compose file; return the compose dict."""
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
    return yaml.safe_load(Path(env.services_network_config_file_path).read_text())


def expected_mounts(tmp_path):
    """Return the server's configured mounts as the manager writes them."""
    return [
        "/host/d:/app/d",
        f"{tmp_path / 'rel'}:/app/rel:ro",
        f"{tmp_path / 'home' / 'cache'}:/app/cache",
    ]


def test_the_working_directory_becomes_the_runs_and_keeps_the_binary(tmp_path):
    generated = build_pair(tmp_path / "generated")
    managers = build_pair(tmp_path / "configured", SERVER_EXTRA)

    plain_server = generated["server"].initialize_commands()["run_cmd"]
    server = managers["server"].initialize_commands()["run_cmd"]
    client = managers["client"].initialize_commands()["run_cmd"]

    assert plain_server["working_dir"] != WORKING_DIRECTORY
    assert os.path.isabs(plain_server["command_binary"])
    assert server["working_dir"] == WORKING_DIRECTORY
    assert server["command_binary"] == plain_server["command_binary"]
    assert server["command_args"] == plain_server["command_args"]
    assert client == generated["client"].initialize_commands()["run_cmd"]


def test_the_volumes_join_the_managers_mounts_with_absolute_host_paths(tmp_path):
    generated = build_pair(tmp_path / "generated")
    managers = build_pair(tmp_path / "configured", SERVER_EXTRA)

    added = [
        volume
        for volume in managers["server"].volumes
        if volume not in generated["server"].volumes
    ]

    assert added == expected_mounts(tmp_path)
    assert managers["client"].volumes == generated["client"].volumes


def test_the_compose_file_renders_the_working_dir_and_the_mounts(tmp_path):
    managers = build_pair(tmp_path, SERVER_EXTRA)

    compose = render(tmp_path, managers)

    server = compose["services"]["server"]
    client = compose["services"]["client"]
    assert server["working_dir"] == WORKING_DIRECTORY
    for mount in expected_mounts(tmp_path):
        assert mount in server["volumes"]
    assert client["working_dir"] != WORKING_DIRECTORY
    assert "/host/d:/app/d" not in client["volumes"]


def test_the_docker_service_keys_carry_neither_field(tmp_path):
    config = build_pair(tmp_path, SERVER_EXTRA)["server"].service_config_to_test

    assert config.working_directory == WORKING_DIRECTORY
    docker_service = config.to_docker_service()
    assert "working_dir" not in docker_service
    assert "volumes" not in docker_service


@pytest.mark.parametrize(
    "volume",
    ["data:/x", "named_volume:/app/data:ro"],
    ids=["named", "named-with-mode"],
)
def test_a_named_volume_is_refused_at_load(volume):
    with pytest.raises(ValueError, match="named volume"):
        ServiceConfig(
            implementation={"name": "picoquic", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
            volumes=[volume],
        )


@pytest.mark.parametrize(
    "volume",
    ["/host/d:/app/d", "./rel:/app/rel", "../up:/app/up:ro", "~/c:/app/c", "/anon"],
    ids=["absolute", "dot-relative", "parent-relative", "home", "anonymous"],
)
def test_a_host_path_or_an_anonymous_volume_loads(volume):
    config = ServiceConfig(
        implementation={"name": "picoquic", "type": "iut"},
        protocol={"name": "quic", "role": "server"},
        volumes=[volume],
    )

    assert config.volumes == [volume]


@pytest.mark.parametrize(
    "generated_dir, binary, expected",
    [
        ("/opt/ping-pong/", "./miniP_server", "/opt/ping-pong/miniP_server"),
        ("/opt/panther_ivy", "./build/test", "/opt/panther_ivy/build/test"),
        ("/app", "echo", "echo"),
        ("/app", "", ""),
        ("/opt/picoquic", "/opt/picoquic/picoquicdemo", "/opt/picoquic/picoquicdemo"),
        ("", "./x", "./x"),
    ],
    ids=[
        "dot-relative",
        "nested-relative",
        "bare-name",
        "empty",
        "absolute",
        "no-generated-dir",
    ],
)
def test_a_relative_binary_is_made_absolute_against_the_generated_directory(
    tmp_path, generated_dir, binary, expected
):
    server = build_pair(tmp_path, SERVER_EXTRA)["server"]
    generated = {
        "working_dir": generated_dir,
        "command_binary": binary,
        "command_args": "-v",
        "timeout": 60,
        "environment": {},
    }

    run_cmd = server.apply_working_directory(generated)

    assert run_cmd["command_binary"] == expected
    assert run_cmd["working_dir"] == WORKING_DIRECTORY
    assert run_cmd["command_args"] == "-v"
    assert generated["working_dir"] == generated_dir


def test_an_overrides_binary_is_kept_as_written(tmp_path):
    extra = SERVER_EXTRA + '\n        command_override: "./run.sh -v"'
    server = build_pair(tmp_path, extra)["server"]

    run_cmd = server.initialize_commands()["run_cmd"]

    assert run_cmd["command_binary"] == "./run.sh"
    assert run_cmd["working_dir"] == WORKING_DIRECTORY


def test_no_working_directory_keeps_the_generated_run_command(tmp_path):
    server = build_pair(tmp_path)["server"]
    generated = {"working_dir": "/app", "command_binary": "./x"}

    assert server.apply_working_directory(generated) is generated


def test_the_fields_say_what_reads_them():
    properties = ServiceConfig.model_json_schema()["properties"]

    assert "working_dir" in properties["working_directory"]["description"]
    assert "named volume" in properties["volumes"]["description"]


def server_config(**fields):
    """Return a picoquic server's ServiceConfig with the given fields."""
    return ServiceConfig(
        implementation={"name": "picoquic", "type": "iut"},
        protocol={"name": "quic", "role": "server"},
        **fields,
    )


def volumes_extra(volumes):
    """Return the server's YAML lines that set the given volumes."""
    return "\n        volumes: " + yaml.safe_dump(volumes, default_flow_style=True)


class LineCatcher(logging.Handler):
    """Keep each record's level name and message."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelname, record.getMessage()))


@pytest.mark.parametrize(
    "volumes, reason",
    [
        (["/h/l:/app/logs"], "PANTHER mounts itself"),
        (["/h/e:/app/entrypoint.sh:ro"], "PANTHER mounts itself"),
        (["/h/s:/app/sync_logs"], "PANTHER mounts itself"),
        (["/app/coordination"], "PANTHER mounts itself"),
        (["/h/t:/opt/ticket/"], "PANTHER mounts itself"),
        (["/h/t:/opt/tickets"], "PANTHER mounts itself"),
        (["/h/s:/dev/shm"], "PANTHER mounts itself"),
        (["/h/s:/dev/shm/:ro"], "PANTHER mounts itself"),
        (["/h/l://app/logs"], "PANTHER mounts itself"),
        (["/h/l:///app/logs/"], "PANTHER mounts itself"),
        (["/h/a:/app/x", "/h/b:/app/x:ro"], "an earlier volume"),
        (["/h/a:/app/x/", "/app//x"], "an earlier volume"),
    ],
    ids=[
        "logs",
        "entrypoint-with-mode",
        "sync-logs",
        "coordination-anonymous",
        "ticket-trailing-slash",
        "tickets",
        "shm",
        "shm-slash-with-mode",
        "two-leading-slashes",
        "three-leading-slashes-and-trailing",
        "twice-with-and-without-mode",
        "twice-written-differently",
    ],
)
def test_a_volume_onto_a_path_already_mounted_is_refused_at_load(volumes, reason):
    with pytest.raises(ValueError, match=reason) as caught:
        server_config(volumes=volumes)

    assert f"volume {volumes[-1]!r} mounts onto" in str(caught.value)


def test_the_certificates_path_is_taken_only_when_the_service_generates_them():
    assert server_config(volumes=["/h/c:/opt/certs"]).volumes == ["/h/c:/opt/certs"]

    with pytest.raises(ValueError, match="PANTHER mounts itself"):
        server_config(volumes=["/h/c:/opt/certs"], generate_new_certificates=True)


@pytest.mark.parametrize(
    "value", ["wd", "./wd", " wd "], ids=["bare", "dot-relative", "padded"]
)
def test_a_relative_working_directory_is_refused_at_load(value):
    with pytest.raises(ValueError, match="working_directory") as caught:
        server_config(working_directory=value)

    assert "not an absolute path in the container" in str(caught.value)


@pytest.mark.parametrize(
    "value", [" /srv/wd ", "  /srv/wd "], ids=["one-space", "two-spaces"]
)
def test_a_working_directory_is_stripped_at_load(value):
    assert server_config(working_directory=value).working_directory == "/srv/wd"


@pytest.mark.parametrize("value", ["", "   "], ids=["empty", "spaces"])
def test_a_blank_working_directory_loads_as_not_set(tmp_path, value):
    assert server_config(working_directory=value).working_directory is None

    server = build_pair(tmp_path, f"\n        working_directory: {value!r}")["server"]
    generated = {"working_dir": "/app", "command_binary": "./x"}

    assert server.service_config_to_test.working_directory is None
    assert server.apply_working_directory(generated) is generated


@pytest.mark.parametrize(
    "fields, refused",
    [
        ({"volumes": ["/h/l:/app/logs"]}, "PANTHER mounts itself"),
        ({"volumes": ["/h:rel"]}, "not an absolute path in the container"),
        ({"working_directory": "wd"}, "not an absolute path in the container"),
    ],
    ids=["mounted-path", "relative-target", "relative-working-directory"],
)
def test_a_refusal_says_it_holds_under_every_network_environment(fields, refused):
    with pytest.raises(ValueError, match=refused) as caught:
        server_config(**fields)

    assert "(checked under every network environment)" in str(caught.value)


@pytest.mark.parametrize(
    "start, field, value",
    [
        ({"volumes": ["/h/c:/opt/certs"]}, "generate_new_certificates", True),
        ({}, "volumes", ["/h/l:/app/logs"]),
        ({"volumes": ["/h/a:/app/x"]}, "volumes", ["/h/a:/app/x", "/h/b:/app/x"]),
        ({"generate_new_certificates": True}, "volumes", ["/h/c:/opt/certs"]),
    ],
    ids=[
        "certificates-over-a-volume",
        "volume-onto-panthers-path",
        "volume-twice",
        "volume-onto-the-certificates",
    ],
)
def test_a_refused_assignment_keeps_the_old_value_and_the_config_usable(
    start, field, value
):
    config = server_config(**start)
    before = getattr(config, field)

    with pytest.raises(ValueError, match="mounts onto"):
        setattr(config, field, value)

    assert getattr(config, field) == before
    config.timeout = 30
    assert config.timeout == 30
    assert type(config)(**config.model_dump()).model_dump() == config.model_dump()


@pytest.mark.parametrize(
    "volume",
    ["data", "/h:data", "./h:rel:ro", "/h:$T/x", "$ANON"],
    ids=[
        "anonymous-relative",
        "relative-target",
        "relative-target-with-mode",
        "target-starting-with-a-variable",
        "anonymous-variable",
    ],
)
def test_a_relative_container_path_is_refused_at_load(volume):
    with pytest.raises(ValueError, match="not an absolute path in the container"):
        server_config(volumes=[volume])


EXPANDED_VOLUMES = ["${HOME}/data:/z", "$DATA/x:/y", "/data/$SUB/y:/w", "/h:/app/$X"]


def test_a_variable_in_a_volume_reaches_the_compose_file_as_written(tmp_path):
    managers = build_pair(tmp_path, volumes_extra(EXPANDED_VOLUMES))

    compose = render(tmp_path, managers)

    assert managers["server"].service_config_to_test.volumes == EXPANDED_VOLUMES
    for volume in EXPANDED_VOLUMES:
        assert volume in compose["services"]["server"]["volumes"]


@pytest.mark.parametrize(
    "volume",
    ["${DATA:-/d}/x:/y", "/data/${SUB:-x}/y:/z", "/h:/app/${X:-y}"],
    ids=["at-the-start", "inside-the-host-path", "in-the-container-path"],
)
def test_a_braced_variable_holding_a_colon_is_refused_at_load(volume):
    with pytest.raises(ValueError) as caught:
        server_config(volumes=[volume])

    message = str(caught.value)
    assert "environment variable" in message
    assert "absolute path" not in message
    assert "named volume" not in message


def test_a_quote_or_a_backslash_in_a_volume_reaches_the_compose_file(tmp_path):
    volumes = ['/h/q"uote:/q', "/h/back\\slash:/b", "/h/it's&<more>:/m"]
    managers = build_pair(tmp_path, volumes_extra(volumes))

    compose = render(tmp_path, managers)

    for volume in volumes:
        assert volume in compose["services"]["server"]["volumes"]


def test_the_working_directory_says_where_the_binary_rewrite_applies():
    properties = ServiceConfig.model_json_schema()["properties"]
    description = properties["working_directory"]["description"]

    assert "Under Docker Compose, a generated binary" in description
    assert "must start with '/'" in description


def test_the_manager_logs_the_working_directory_it_runs_from(tmp_path):
    server = build_pair(tmp_path, SERVER_EXTRA)["server"]
    catcher = LineCatcher()
    level = server.logger.level
    server.logger.addHandler(catcher)
    server.logger.setLevel(logging.DEBUG)
    try:
        server.initialize_commands()
    finally:
        server.logger.removeHandler(catcher)
        server.logger.setLevel(level)

    assert (
        "INFO",
        f"Service 'server' runs from its working_directory {WORKING_DIRECTORY}",
    ) in catcher.lines
