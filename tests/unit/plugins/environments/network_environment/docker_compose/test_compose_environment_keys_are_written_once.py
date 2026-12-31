"""Each environment key the compose file writes itself appears once per service.

docker-compose.yml.jinja writes SSLKEYLOGFILE, ZRTT_SSLKEYLOG_FILE, UID, GID and
AUX_NETWORK_SUBNET for every service before the service's own environment. A
service whose environment holds one of them keeps the compose file's value, the
key is written once, its entrypoint exports no value of the service's for it,
and one WARNING per service names the keys, never their values. The entrypoint
is rendered from the real template by generate_entrypoint_with_structured_args.
The compose file is rendered by the environment's
generate_environment_services from the real template, with the Docker builder
patched and DOCKER_HOST pointing at a dead socket, so no container starts; it is
read back with a YAML loader that refuses a duplicate key, as a strict YAML
parser does.
"""

import inspect
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import List, Tuple
from unittest.mock import patch

import pytest
import yaml
from yaml.constructor import ConstructorError

from panther.config.core.models.service import ServiceConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    AuxiliaryNetworkConfig,
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"
TEMPLATE = (
    Path(inspect.getfile(DockerComposeEnvironment)).parent
    / "templates"
    / "docker-compose.yml.jinja"
)

# The values the compose file writes for the keys it sets itself.
COMPOSE_FILE_VALUES = {
    "SSLKEYLOGFILE": "/app/logs/sslkeylogfile.txt",
    "ZRTT_SSLKEYLOG_FILE": "/app/logs/zrtt_sslkeylogfile.txt",
    "UID": "${UID}",
    "GID": "${GID}",
    "AUX_NETWORK_SUBNET": AuxiliaryNetworkConfig().subnet,
}


class DuplicateRefusingLoader(yaml.SafeLoader):
    """A SafeLoader that refuses a mapping holding the same key twice."""


def _construct_unique_mapping(loader, node, deep=False):
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        seen.add(key)
    return loader.construct_mapping(node, deep)


DuplicateRefusingLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


class RecordCollector(logging.Handler):
    """Keep the level name and message of every record a logger emits."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: List[Tuple[str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.levelname, record.getMessage()))


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep the user-level state under tmp_path and Docker unreachable."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)


def reset_singletons():
    """Drop the event manager, plugin manager and Docker builder instances.

    The imports run at call time, so they reach the classes loaded now, even
    after another test re-imported panther.
    """
    from panther.core.docker_builder.docker_builder import DockerBuilder
    from panther.plugins.plugin_manager import PluginManager

    EventManager.reset_instance()
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()


@pytest.fixture(autouse=True)
def fresh_singletons():
    """Start and end each test with no shared manager, so no observer stays behind."""
    reset_singletons()
    yield
    reset_singletons()


def service_manager(name, environments):
    """An IUT service manager carrying the members the render reads."""
    return SimpleNamespace(
        service_name=name,
        implementation_name="picoquic",
        docker_image_tag="picoquic-rfc9000:latest",
        environments=dict(environments),
        volumes=[],
        run_cmd={"run_cmd": {"working_dir": "/app"}},
        is_tester=lambda: False,
        service_config_to_test=SimpleNamespace(
            ports=[], generate_new_certificates=False, secondary_endpoints={}
        ),
    )


def render(tmp_path, environments_by_service):
    """Render docker-compose.yml; return its text and the environment's records."""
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
        service_manager(name, environments)
        for name, environments in environments_by_service.items()
    ]
    env.initialize(None, out_dir, events, None)

    def write_entrypoint(service, paths, timestamp, script_path, template_path):
        Path(script_path).touch()

    env.generate_entrypoint_with_structured_args = write_entrypoint
    collector = RecordCollector()
    level = env.logger.level
    env.logger.setLevel(logging.DEBUG)
    env.logger.addHandler(collector)
    try:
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
    finally:
        env.logger.removeHandler(collector)
        env.logger.setLevel(level)
    text = Path(env.services_network_config_file_path).read_text()
    return text, collector.records


def render_entrypoint(tmp_path, environments):
    """Render the real entrypoint of one IUT; return the script's text."""
    events = EventManager()
    out_dir = tmp_path / "entrypoint"
    out_dir.mkdir()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(out_dir),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    service = service_manager("server", environments)
    env.services_managers = [service]
    env.initialize(None, out_dir, events, None)
    script = out_dir / "entrypoint_server.sh"
    env.generate_entrypoint_with_structured_args(
        service,
        {"output_dir": str(out_dir), "log_dir": str(out_dir / "logs")},
        "run_timestamp",
        script,
        out_dir / "entrypoint_template.sh",
    )
    return script.read_text()


def warnings_of(records):
    """Return the messages logged at WARNING."""
    return [message for level, message in records if level == "WARNING"]


SERVER_ENVIRONMENT = {
    "SSLKEYLOGFILE": "/app/logs/mine.txt",
    "UID": "4242",
    "RUST_LOG": "debug",
}


def test_each_key_the_compose_file_writes_appears_once_with_its_value(tmp_path):
    text, _ = render(tmp_path, {"server": SERVER_ENVIRONMENT, "client": {}})

    compose = yaml.load(text, Loader=DuplicateRefusingLoader)

    for name in ("server", "client"):
        environment = compose["services"][name]["environment"]
        for key, value in COMPOSE_FILE_VALUES.items():
            assert environment[key] == value
    assert compose["services"]["server"]["environment"]["RUST_LOG"] == "debug"


def test_one_warning_per_service_names_its_keys_and_no_value(tmp_path):
    _, records = render(
        tmp_path,
        {"server": SERVER_ENVIRONMENT, "client": {"GID": "77", "RUST_LOG": "warn"}},
    )

    warnings = warnings_of(records)
    assert len(warnings) == 2
    server_warning = next(message for message in warnings if "server" in message)
    client_warning = next(message for message in warnings if "client" in message)
    assert "SSLKEYLOGFILE" in server_warning
    assert "UID" in server_warning
    assert "RUST_LOG" not in server_warning
    assert "GID" in client_warning
    for value in ("/app/logs/mine.txt", "4242", "77", "debug", "warn"):
        assert all(value not in message for message in warnings)


def test_the_entrypoint_exports_no_service_value_of_a_compose_file_key(tmp_path):
    from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
        COMPOSE_FILE_ENVIRONMENT_KEYS,
    )

    environments = {
        "SSLKEYLOGFILE": "/app/logs/mine.txt",
        "ZRTT_SSLKEYLOG_FILE": "/app/logs/zrtt_mine.txt",
        "UID": "4242",
        "GID": "4243",
        "AUX_NETWORK_SUBNET": "10.99.0.0/24",
        "RUST_LOG": "debug",
    }

    exports = [
        line.strip()
        for line in render_entrypoint(tmp_path, environments).split("\n")
        if line.strip().startswith("export ")
    ]

    assert 'export RUST_LOG="debug"' in exports
    for key in COMPOSE_FILE_ENVIRONMENT_KEYS:
        assert not [line for line in exports if line.startswith(f"export {key}=")]


def test_no_warning_for_a_service_without_such_a_key(tmp_path):
    _, records = render(tmp_path, {"server": {"RUST_LOG": "debug"}})

    assert warnings_of(records) == []
    # The capture works: the render logged its lines at INFO.
    assert any(level == "INFO" for level, _ in records)


def test_the_constant_names_the_keys_the_template_writes_before_its_loop():
    from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
        COMPOSE_FILE_ENVIRONMENT_KEYS,
    )

    lines = TEMPLATE.read_text().splitlines()
    start = lines.index("    environment:") + 1
    written = []
    for line in lines[start:]:
        if "service.environments" in line:
            break
        written.append(line.strip().split(":", 1)[0])

    assert tuple(written) == COMPOSE_FILE_ENVIRONMENT_KEYS
    assert tuple(COMPOSE_FILE_VALUES) == COMPOSE_FILE_ENVIRONMENT_KEYS


def test_the_environment_description_names_each_key_the_compose_file_writes():
    from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
        COMPOSE_FILE_ENVIRONMENT_KEYS,
    )

    description = ServiceConfig.model_fields["environment"].description

    for key in COMPOSE_FILE_ENVIRONMENT_KEYS:
        assert re.search(rf"\b{key}\b", description), key
