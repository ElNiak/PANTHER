"""The rendered docker-compose file names the project PANTHER runs Compose as.

PANTHER passes its project name to Compose as ``-p`` and ``COMPOSE_PROJECT_NAME``;
the file's ``name:`` line holds the same value, so a hand ``docker compose -f
<rendered file> ps`` or ``down`` reaches PANTHER's containers. The value is quoted,
so a project name YAML would read as a number or a boolean stays a string. The
render passes neither a docker_network nor a services entry among its
additional parameters, nor an experiment_name variable, none of which the
template reads.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

COMPOSE_TEMPLATE = "docker-compose.yml.jinja"

#: Output folders, as PANTHER names them, and the project each one runs as.
FOLDER_PROJECTS = [
    ("0_minimal", "0-minimal"),
    ("3_BGP_update_compliance", "3-bgp-update-compliance"),
    ("0___", "0"),
]


def a_service(name):
    """A service manager with the members the compose render reads."""
    return SimpleNamespace(
        service_name=name,
        implementation_name="picoquic",
        docker_image_tag="picoquic-rfc9000:latest",
        environments={},
        volumes=[],
        run_cmd={"run_cmd": {"working_dir": "/app"}},
        is_tester=lambda: False,
        service_config_to_test=SimpleNamespace(
            secondary_endpoints={}, ports=[], generate_new_certificates=False
        ),
    )


class RenderSpy:
    """A template whose render keeps the variables it was given."""

    def __init__(self, template, captured):
        self.template = template
        self.captured = captured

    def render(self, **variables):
        self.captured.update(variables)
        return self.template.render(**variables)


def render(tmp_path, folder, config):
    """Render a test's compose file through generate_environment_services.

    Returns the environment, the parsed compose file, the additional_param the
    environment passed to the compose render, and the variables the compose
    template received.
    """
    output_dir = tmp_path / folder
    output_dir.mkdir(parents=True)
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=config,
        output_dir=str(output_dir),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = [a_service("server")]
    env.initialize(None, output_dir, events, None)

    def write_entrypoint(service, paths, timestamp, script_path, template_path):
        Path(script_path).touch()

    env.generate_entrypoint_with_structured_args = write_entrypoint

    passed = {}
    generate = env.generate_from_template

    def spy_generate(*args, **kwargs):
        if kwargs.get("template_name") == COMPOSE_TEMPLATE:
            passed.update(kwargs.get("additional_param") or {})
        return generate(*args, **kwargs)

    env.generate_from_template = spy_generate

    received = {}
    get_template = env.jinja_env.get_template

    def spy_get_template(name, *args, **kwargs):
        template = get_template(name, *args, **kwargs)
        if name == COMPOSE_TEMPLATE:
            return RenderSpy(template, received)
        return template

    env.jinja_env.get_template = spy_get_template

    with patch("panther.core.docker_builder.DockerBuilder") as builder:
        builder.get_instance.return_value.get_target_platform.return_value = (
            "linux/amd64"
        )
        env.generate_environment_services(
            paths={
                "output_dir": str(output_dir),
                "log_dir": str(output_dir / "logs"),
                "template_dir": "t",
            },
            timestamp="run_timestamp",
        )
    compose = yaml.safe_load(Path(env.services_network_config_file_path).read_text())
    return env, compose, passed, received


@pytest.mark.parametrize("folder, project", FOLDER_PROJECTS)
def test_the_name_line_is_the_project_compose_runs_as(tmp_path, folder, project):
    env, compose, _, _ = render(tmp_path, folder, DockerComposeConfig())

    up_env = env.lifecycle_manager.extract_service_environment_variables()

    assert env.network_name == project
    assert env.lifecycle_manager.network_name == project
    assert up_env["COMPOSE_PROJECT_NAME"] == project
    assert compose["name"] == project
    assert isinstance(compose["name"], str)


@pytest.mark.parametrize("network_name", ["shared-lab", "true", "123"])
def test_a_set_network_name_is_the_name_line_as_a_string(tmp_path, network_name):
    env, compose, _, _ = render(
        tmp_path, "1_quic", DockerComposeConfig(network_name=network_name)
    )

    up_env = env.lifecycle_manager.extract_service_environment_variables()

    assert env.lifecycle_manager.network_name == network_name
    assert up_env["COMPOSE_PROJECT_NAME"] == network_name
    assert compose["name"] == network_name
    assert isinstance(compose["name"], str)


def test_the_compose_render_passes_no_docker_network_or_services_parameter(
    tmp_path,
):
    _, compose, passed, received = render(tmp_path, "2_quic", DockerComposeConfig())

    assert passed["network_name"] == "2-quic"
    assert "docker_network" not in passed
    assert "services" not in passed
    assert [s.service_name for s in received["services"]] == ["server"]
    assert list(compose["services"]) == ["server"]


def test_the_compose_template_receives_no_experiment_name(tmp_path):
    _, _, _, received = render(tmp_path, "1_quic", DockerComposeConfig())

    assert "additional_param" in received
    assert "experiment_name" not in received
