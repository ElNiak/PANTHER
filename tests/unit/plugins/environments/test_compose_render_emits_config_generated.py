"""Rendering docker-compose.yml reports the generated file and the services in it."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.core.events.service.events import ConfigGeneratedEvent, ServiceEvent
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

RENDERED = "rendered docker-compose.yml"


class RecordingEventManager:
    """Keeps every event the emitters send, in order."""

    def __init__(self):
        self.events = []

    def notify(self, event):
        self.events.append(event)

    def register_observer(self, observer, event_types=None):
        pass


def service(name, tester):
    """A service manager with the members generate_environment_services reads."""
    return SimpleNamespace(
        service_name=name,
        implementation_name="picoquic",
        environments={},
        run_cmd={},
        is_tester=lambda: tester,
        service_config_to_test=SimpleNamespace(secondary_endpoints={}),
    )


def build(tmp_path, render_error=None):
    events = RecordingEventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=MagicMock(),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = [service("server", False), service("client", True)]
    env.initialize(None, tmp_path, events, None)
    renders = []

    def write_entrypoint(service, paths, timestamp, script_path, template_path):
        Path(script_path).touch()

    def render(**kwargs):
        if render_error:
            raise render_error
        renders.append(kwargs)
        events.events.append(RENDERED)

    env.generate_entrypoint_with_structured_args = write_entrypoint
    env.generate_from_template = render
    return env, events, renders


def generate(env):
    with patch("panther.core.docker_builder.DockerBuilder") as builder:
        builder.get_instance.return_value.get_target_platform.return_value = (
            "linux/amd64"
        )
        env.generate_environment_services(
            paths={"output_dir": "out", "log_dir": "logs", "template_dir": "t"},
            timestamp="run_timestamp",
        )


def test_the_rendered_compose_file_is_reported_right_after_its_render(tmp_path):
    env, events, renders = build(tmp_path)

    generate(env)

    assert [r["template_name"] for r in renders] == ["docker-compose.yml.jinja"]
    service_events = [e for e in events.events if isinstance(e, ServiceEvent)]
    assert len(service_events) == 1
    event = service_events[0]
    assert type(event) is ConfigGeneratedEvent
    assert events.events.index(event) == events.events.index(RENDERED) + 1

    assert event.get_type() == "service.config_generated"
    assert event.entity_id == env.network_name
    assert event.data["config_type"] == "docker-compose"
    assert event.data["config_path"] == renders[0]["rendered_out_file"]
    assert event.data["config_path"] == str(
        env.rendered_services_network_config_file_path
    )
    assert event.data["services_included"] == ["server", "client"]
    assert event.data["config_content"] is None


def test_no_config_event_when_the_render_fails(tmp_path):
    env, events, _ = build(tmp_path, render_error=OSError("disk full"))

    with pytest.raises(OSError, match="disk full"):
        generate(env)

    assert not any(isinstance(e, ConfigGeneratedEvent) for e in events.events)
