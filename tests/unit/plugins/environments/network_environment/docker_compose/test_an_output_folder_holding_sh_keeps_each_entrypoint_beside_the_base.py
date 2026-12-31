"""Each service's entrypoint lands beside the base script, whatever the folder's name.

The compose environment names each service's entrypoint from the base script's
file name, ``entrypoint.sh`` becoming ``entrypoint_<service>.sh`` in the same
folder, which is the file docker-compose.yml mounts. An output folder whose
path holds ``.sh`` (``results.shared``) keeps its name, and the entrypoint
generator receives that one path as both its output and its template path.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from panther.core.command_processor.mixins import CommandEventMixin
from panther.core.events.service.emitter import ServiceEventEmitter
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.services.service_manager_mixin import ServiceManagerMixin

DEAD_DOCKER_HOST = "unix:///nonexistent.sock"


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


class Service(ServiceManagerMixin, CommandEventMixin):
    """A service manager with the shared command generation and a compose entry."""

    def __init__(self, name, event_manager):
        super().__init__()
        self.service_name = name
        self.service_emitter = ServiceEventEmitter(event_manager)
        self.implementation_name = "picoquic"
        self.docker_image_tag = "picoquic:latest"
        self.environments = {"ROLE": name}
        self.volumes = []
        self.service_config_to_test = SimpleNamespace(
            timeout=60,
            ports=[],
            generate_new_certificates=False,
            secondary_endpoints={},
            protocol=SimpleNamespace(target=None),
        )

    def get_test_context(self):
        return "t1"

    def is_tester(self):
        return False

    def generate_run_command(self):
        return {
            "working_dir": "/app",
            "command_binary": f"{self.service_name}-binary",
            "command_args": "-p 4443",
            "timeout": 60,
            "environment": {},
        }


def compose_environment(out_dir, names):
    """A Docker Compose environment writing in out_dir for a service per name."""
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(out_dir),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = [Service(name, events) for name in names]
    env.initialize(None, out_dir, events, None)
    return env


def render(env, out_dir):
    """Render every entrypoint and docker-compose.yml once; return the compose file."""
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


def files_under(folder):
    """Every file under folder, as paths relative to it, sorted."""
    return sorted(
        str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_file()
    )


def test_an_output_folder_holding_sh_keeps_each_entrypoint_beside_the_base(tmp_path):
    out_dir = tmp_path / "results.shared" / "out"
    out_dir.mkdir(parents=True)
    env = compose_environment(out_dir, ["server", "client"])

    compose = render(env, out_dir)

    for name in ("server", "client"):
        script = out_dir.resolve() / f"entrypoint_{name}.sh"
        assert f"{name}-binary" in script.read_text()
        assert f"{script}:/app/entrypoint.sh" in compose["services"][name]["volumes"]
    assert files_under(tmp_path / "results.shared") == [
        "out/docker_compose.generated.yml",
        "out/docker_compose.yml",
        "out/entrypoint_client.sh",
        "out/entrypoint_server.sh",
    ]


def test_the_generator_gets_one_path_as_output_and_template(tmp_path):
    out_dir = tmp_path / "run.shadow" / "out"
    out_dir.mkdir(parents=True)
    env = compose_environment(out_dir, ["server"])
    calls = []

    def write_entrypoint(service, paths, timestamp, output_path, template_path):
        calls.append((service.service_name, output_path, template_path))
        Path(output_path).touch()

    env.generate_entrypoint_with_structured_args = write_entrypoint

    render(env, out_dir)

    script = out_dir.resolve() / "entrypoint_server.sh"
    assert calls == [("server", script, script)]
