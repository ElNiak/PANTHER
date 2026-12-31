"""A Docker Compose test with docker.user_mapping set says it does not use it.

docker.user_mapping asks for containers that run as another user than their
image's. The compose file gives no service a user, so a test whose mapping gives
one gets one WARNING, however many services it has. A mapping that gives none,
such as one id alone or a host without user ids, brings no such WARNING.
The compose file and each service's entrypoint are rendered by the environment's
generate_environment_services from the real templates, with the Docker builder
patched and DOCKER_HOST pointing at a dead socket, so no container starts.
"""

import logging
import os
from pathlib import Path
from types import SimpleNamespace
from typing import List, Tuple
from unittest.mock import patch

import pytest
import yaml

from panther.config.core.models.global_config import DockerConfig, GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"

# A user mapping that names a user, and one that names none.
MAPPINGS_THAT_NAME_A_USER = (
    {"run_as_host_user": True},
    {"custom_uid": 1000, "custom_gid": 1001},
    {"custom_uid": 0, "custom_gid": 0},
)
MAPPINGS_THAT_NAME_NO_USER = (
    {},
    {"custom_uid": 1000},
    {"custom_gid": 1001},
    {"custom_uid": 0},
)

SERVICES = ("server", "client", "observer")
NOT_USED = (
    "Docker Compose tests do not use it: each service's container runs as its "
    "image's own user"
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


def service_manager(name):
    """An IUT service manager carrying the members the render reads."""
    return SimpleNamespace(
        service_name=name,
        implementation_name="picoquic",
        docker_image_tag="picoquic-rfc9000:latest",
        environments={},
        volumes=[],
        run_cmd={
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": [],
            "run_cmd": {
                "working_dir": "/app",
                "command_binary": "./picoquicdemo",
                "command_args": "-p 4443",
                "timeout": 30,
                "environment": {},
            },
            "post_run_cmds": [],
        },
        is_tester=lambda: False,
        service_config_to_test=SimpleNamespace(
            ports=[],
            generate_new_certificates=False,
            secondary_endpoints={},
        ),
    )


def render(tmp_path, user_mapping):
    """Render a test of three services under a ``docker.user_mapping``.

    Returns the parsed compose file and the log records of the whole render,
    each service's entrypoint included.
    """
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
    env.services_managers = [service_manager(name) for name in SERVICES]
    env.initialize(None, out_dir, events, None)
    # The run's setup gives the environment its configuration this way too:
    # initialize keeps the empty one the constructor set.
    env.global_config = GlobalConfig(docker=DockerConfig(user_mapping=user_mapping))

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
    for name in SERVICES:
        script = out_dir / f"entrypoint_{name}.sh"
        assert "./picoquicdemo" in script.read_text(encoding="utf-8")
    text = Path(env.services_network_config_file_path).read_text(encoding="utf-8")
    return yaml.safe_load(text), collector.records


def warnings_of(records):
    """Return the messages logged at WARNING."""
    return [message for level, message in records if level == "WARNING"]


@pytest.mark.parametrize("user_mapping", MAPPINGS_THAT_NAME_A_USER)
def test_one_warning_says_the_mapping_is_not_used(tmp_path, user_mapping):
    _, records = render(tmp_path, user_mapping)

    warnings = warnings_of(records)
    assert len(warnings) == 1
    assert "docker.user_mapping" in warnings[0]
    assert NOT_USED in warnings[0]


@pytest.mark.parametrize("user_mapping", MAPPINGS_THAT_NAME_NO_USER)
def test_no_warning_when_the_mapping_names_no_user(tmp_path, user_mapping):
    _, records = render(tmp_path, user_mapping)

    assert warnings_of(records) == []
    # The capture works: the render logged its lines at INFO.
    assert any(level == "INFO" for level, _ in records)


def test_a_host_without_user_ids_gives_no_user_to_warn_of(tmp_path, monkeypatch):
    monkeypatch.delattr(os, "getuid")

    _, records = render(tmp_path, {"run_as_host_user": True})

    assert warnings_of(records) == ["Cannot get host user ID, falling back to root"]


def test_a_host_without_user_ids_ends_a_setup_that_may_not_fall_back(
    tmp_path, monkeypatch
):
    monkeypatch.delattr(os, "getuid")

    with pytest.raises(RuntimeError, match="fallback disabled"):
        render(tmp_path, {"run_as_host_user": True, "fallback_to_root": False})


@pytest.mark.parametrize(
    "user_mapping", MAPPINGS_THAT_NAME_A_USER + MAPPINGS_THAT_NAME_NO_USER
)
def test_no_service_of_the_compose_file_is_given_a_user(tmp_path, user_mapping):
    compose, _ = render(tmp_path, user_mapping)

    assert sorted(compose["services"]) == sorted(SERVICES)
    for service in compose["services"].values():
        assert "user" not in service


def test_the_setting_says_docker_compose_does_not_use_it():
    description = DockerConfig.model_fields["user_mapping"].description

    assert NOT_USED in description
