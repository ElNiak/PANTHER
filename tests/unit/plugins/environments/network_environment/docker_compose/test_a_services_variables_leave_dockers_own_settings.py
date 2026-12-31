"""A service's variables leave PANTHER's docker command the host's Docker setup.

``docker compose up`` runs with the services' variables, from which Docker
Compose reads the dollars of its file. Six of these names also tell the docker
program where its settings are and which server to use. These tests launch a
rendered test with a stand-in ``docker`` program on the PATH, which writes down
the environment it is started with; Docker does not run.
"""

import os
import pwd
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from panther.config.core.models.global_config import DockerConfig
from panther.config.core.models.service import ServiceConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

SERVER, CLIENT = "picoquic_server", "picoquic_client"
SERVER_NAMES = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
)
OF_THE_SERVICE = {
    "HOME": "/root",
    "DOCKER_CONFIG": "/service/config",
    "DOCKER_HOST": "tcp://service:2375",
    "DOCKER_CONTEXT": "service-context",
    "DOCKER_TLS_VERIFY": "1",
    "DOCKER_CERT_PATH": "/service/certs",
}
# What PANTHER itself gives the command, whatever the services set
OF_PANTHER = {
    "COMPOSE_PROJECT_NAME",
    "COMPOSE_FILE",
    "OUTPUT_DIR",
    "UID",
    "GID",
    "SOURCE_DIR",
    "ROOTPATH",
    "MODEL_TYPE",
    "PYTHON_IVY_DIR",
}


@pytest.fixture
def host(tmp_path, monkeypatch):
    """Give the host a home and a stand-in docker, and none of docker's names."""
    record, programs = tmp_path / "record", tmp_path / "bin"
    record.mkdir()
    programs.mkdir()
    docker = programs / "docker"
    docker.write_text(f'#!/bin/sh\n/usr/bin/env > "{record}/$2-$4.env"\n')
    docker.chmod(0o755)
    for name in OF_THE_SERVICE:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("PANTHER_TEST_OF_THE_HOST", "kept")
    return SimpleNamespace(tmp_path=tmp_path, record=record, set=monkeypatch.setenv)


def manager_of(name, environments, volumes=()):
    """Return a stand-in service manager with these variables and mounts."""
    return SimpleNamespace(
        service_name=name,
        implementation_name="picoquic",
        docker_image_tag="picoquic-rfc9000:latest",
        environments=dict(environments),
        volumes=list(volumes),
        is_tester=lambda: False,
        service_config_to_test=SimpleNamespace(
            ports=[], generate_new_certificates=False, secondary_endpoints={}
        ),
        run_cmd={
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": [],
            "post_run_cmds": [],
            "run_cmd": {
                "working_dir": "",
                "command_binary": "true",
                "command_args": "",
                "timeout": None,
                "environment": {},
            },
        },
    )


def launch(host, *services):
    """Render and launch a test, and return what docker and the file were given.

    Args:
        host: The ``host`` fixture's value.
        services: The service managers, in the test's order.

    Returns:
        The environment of ``docker compose up``, and the services of the
        rendered compose file.
    """
    out = host.tmp_path / "out"
    (out / "logs").mkdir(parents=True)
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(out),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = list(services)
    env.initialize(None, out, events, None)
    with patch("panther.core.docker_builder.DockerBuilder") as builder:
        builder.get_instance.return_value.get_target_platform.return_value = (
            "linux/amd64"
        )
        env.generate_environment_services(
            paths={"output_dir": str(out), "log_dir": str(out / "logs")},
            timestamp="run_timestamp",
        )
    before = dict(os.environ)
    env.lifecycle_manager.launch_services()
    assert dict(os.environ) == before
    (record,) = [p for p in host.record.iterdir() if "up" in p.name]
    given = dict(line.partition("=")[::2] for line in record.read_text().splitlines())
    text = Path(env.services_network_config_file_path).read_text()
    return given, yaml.safe_load(text)["services"]


@pytest.mark.parametrize("sets", [SERVER, CLIENT])
def test_docker_keeps_the_hosts_settings_and_server(host, sets):
    of_the_host = {name: f"host {name}" for name in SERVER_NAMES}
    for name, value in {**of_the_host, "DOCKER_CONFIG": "/host/config"}.items():
        host.set(name, value)

    given, _ = launch(
        host,
        *(
            manager_of(name, OF_THE_SERVICE if name == sets else {})
            for name in (SERVER, CLIENT)
        ),
    )

    assert {name: given.get(name) for name in SERVER_NAMES} == of_the_host
    assert given["DOCKER_CONFIG"] == "/host/config"
    assert given["PANTHER_TEST_OF_THE_HOST"] == "kept"


def test_what_the_host_does_not_set_is_not_set_for_docker(host):
    given, _ = launch(host, manager_of(SERVER, OF_THE_SERVICE))

    assert [name for name in SERVER_NAMES if name in given] == []


@pytest.mark.parametrize("name", ["HOME", "DOCKER_CONFIG"])
@pytest.mark.parametrize("of_the_host", [None, "", "/host/config"])
def test_docker_finds_the_hosts_settings_folder(host, name, of_the_host):
    if of_the_host is not None:
        host.set("DOCKER_CONFIG", of_the_host)

    given, _ = launch(host, manager_of(SERVER, {name: "/service"}))

    default = str(host.tmp_path / "home" / ".docker")
    assert given["DOCKER_CONFIG"] == (of_the_host or default)


@pytest.mark.parametrize("user", [None, "another-account"])
def test_an_empty_home_of_the_host_counts_as_none(host, monkeypatch, user):
    """The home is that of the account that runs PANTHER, whatever USER says."""
    monkeypatch.delenv("USER", raising=False)
    if user:
        host.set("USER", user)
    host.set("HOME", "")

    given, _ = launch(host, manager_of(SERVER, {"HOME": "/service"}))

    account = pwd.getpwuid(os.getuid())
    assert given["DOCKER_CONFIG"] == os.path.join(account.pw_dir, ".docker")


def test_a_user_id_without_an_account_does_not_stop_the_launch(host, monkeypatch):
    def not_found(user):
        raise KeyError(f"getpwuid(): uid not found: {user}")

    monkeypatch.setattr(pwd, "getpwuid", not_found)
    host.set("HOME", "")

    given, _ = launch(host, manager_of(SERVER, {"HOME": "/service"}))

    assert given["HOME"] == "/service"


def test_a_name_the_host_sets_to_nothing_stays_so(host):
    host.set("DOCKER_CONTEXT", "")

    given, _ = launch(host, manager_of(SERVER, OF_THE_SERVICE))

    assert {name: given.get(name) for name in SERVER_NAMES} == {
        **dict.fromkeys(SERVER_NAMES),
        "DOCKER_CONTEXT": "",
    }


def test_other_tests_get_the_environment_they_had(host):
    host.set("DOCKER_HOST", "unix:///host.sock")
    before = dict(os.environ)

    given, _ = launch(host, manager_of(SERVER, {"MINE": "$OTHER/a", "OTHER": "b"}))

    # A shell adds its own names, such as PWD, to what it is started with
    of_a_shell = {"PWD", "OLDPWD", "SHLVL", "_"}
    added = {name for name in given if name not in before} - of_a_shell
    assert added - OF_PANTHER == {"MINE", "OTHER"}
    assert given["MINE"] == "b/a"
    kept = set(before) - OF_PANTHER - of_a_shell
    lines = {name for name in kept if "\n" not in before[name]}
    assert {name: given.get(name) for name in lines} == {
        name: before[name] for name in lines
    }


def test_the_service_keeps_its_values_and_home_in_a_mount_is_its_own(host):
    host.set("DOCKER_HOST", "unix:///host.sock")
    mount = "$HOME/data:/z"
    own = {**OF_THE_SERVICE, "DATA": "$HOME/data"}

    given, services = launch(host, manager_of(SERVER, own, [mount]))

    written = services[SERVER]["environment"]
    assert {name: written[name] for name in own} == own
    assert mount in services[SERVER]["volumes"]
    assert given["HOME"] == "/root"
    assert given["DATA"] == "/root/data"


def test_the_settings_descriptions_name_what_docker_keeps():
    environment = ServiceConfig.model_fields["environment"].description
    override = DockerConfig.model_fields["docker_host_override"].description

    assert [name for name in OF_THE_SERVICE if name not in environment] == []
    assert "docker_host_override" in environment
    assert "changes the one docker compose uses" not in override
