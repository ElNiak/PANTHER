"""A Docker Compose render gives each tester the names of every non-tester.

A tester's TEST_IMPL is the implementation names of the test's non-tester
services, in configured order, each named once, as text, and joined by commas.
The render writes it to testers only, replacing a tester's own value, and logs
its DEBUG line for testers only; it neither reads nor sets a non-tester's
TEST_IMPL, so a non-tester keeps its own environments, and a second render
gives the same value.
"""

import logging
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


def service_manager(name, implementation, tester, environments):
    """A service manager carrying the members the render reads."""
    return SimpleNamespace(
        service_name=name,
        implementation_name=implementation,
        docker_image_tag=f"{implementation}:latest",
        environments=dict(environments),
        volumes=[],
        run_cmd={"run_cmd": {"working_dir": "/app"}},
        is_tester=lambda: tester,
        service_config_to_test=SimpleNamespace(
            ports=[],
            generate_new_certificates=False,
            secondary_endpoints={},
            protocol=SimpleNamespace(target=None),
        ),
    )


def tester(own_test_impl=""):
    """An Ivy-like tester whose own environments carry a TEST_IMPL, empty by default."""
    return service_manager("tester", "panther_ivy", True, {"TEST_IMPL": own_test_impl})


def iut(name, implementation, **environments):
    """An IUT whose environments carry a role, as a real IUT manager's do."""
    return service_manager(
        name, implementation, False, {"ROLE": "client", **environments}
    )


class RecordCollector(logging.Handler):
    """Keep the message of every record a logger passes on."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def compose_environment(tmp_path, managers):
    """A Docker Compose environment for the managers, its entrypoints stubbed."""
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
    env.services_managers = managers
    env.initialize(None, out_dir, events, None)

    def write_entrypoint(service, paths, timestamp, script_path, template_path):
        Path(script_path).touch()

    env.generate_entrypoint_with_structured_args = write_entrypoint
    return env, out_dir


def render(env, out_dir):
    """Render docker-compose.yml once and return the parsed file."""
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


def test_a_tester_gets_every_non_testers_name_in_order(tmp_path):
    # Five names: their sorted order differs from this one, and a set's order
    # matches it by chance at most once in 120 hash seeds.
    names = ["picoquic", "aioquic", "quiche", "lsquic", "mvfst"]
    the_tester = tester()
    managers = [the_tester] + [
        iut(f"client_{index}", name) for index, name in enumerate(names)
    ]
    env, out_dir = compose_environment(tmp_path, managers)

    compose = render(env, out_dir)

    assert the_tester.environments["TEST_IMPL"] == ",".join(names)
    assert compose["services"]["tester"]["environment"]["TEST_IMPL"] == ",".join(names)


def test_a_testers_own_test_impl_is_replaced(tmp_path):
    the_tester = tester(own_test_impl="user-set")
    env, out_dir = compose_environment(tmp_path, [the_tester, iut("server", "quinn")])

    render(env, out_dir)

    assert the_tester.environments["TEST_IMPL"] == "quinn"


def test_an_iuts_own_test_impl_is_not_read(tmp_path):
    the_tester = tester()
    the_iut = iut("server", "picoquic", TEST_IMPL="mine")
    env, out_dir = compose_environment(tmp_path, [the_tester, the_iut])

    compose = render(env, out_dir)

    assert the_tester.environments["TEST_IMPL"] == "picoquic"
    assert the_iut.environments["TEST_IMPL"] == "mine"
    assert compose["services"]["server"]["environment"]["TEST_IMPL"] == "mine"


def test_only_a_testers_test_impl_is_logged(tmp_path):
    managers = [iut("a", "picoquic"), iut("b", "aioquic"), tester()]
    env, out_dir = compose_environment(tmp_path, managers)
    collector = RecordCollector()
    env.logger.addHandler(collector)
    try:
        render(env, out_dir)
    finally:
        env.logger.removeHandler(collector)

    assert [
        message
        for message in collector.messages
        if message.startswith("Updated TEST_IMPL for ")
    ] == ["Updated TEST_IMPL for tester: picoquic,aioquic"]


def test_an_implementation_name_that_is_not_text_is_written_as_text(tmp_path):
    the_tester = tester()
    env, out_dir = compose_environment(tmp_path, [the_tester, iut("server", 7)])

    render(env, out_dir)

    assert the_tester.environments["TEST_IMPL"] == "7"


def test_a_non_tester_keeps_its_own_environments(tmp_path):
    first = iut("client_a", "picoquic")
    second = iut("client_b", "aioquic")
    env, out_dir = compose_environment(tmp_path, [tester(), first, second])

    compose = render(env, out_dir)

    assert first.environments == {"ROLE": "client"}
    assert second.environments == {"ROLE": "client"}
    assert "TEST_IMPL" not in compose["services"]["client_a"]["environment"]
    assert "TEST_IMPL" not in compose["services"]["client_b"]["environment"]


def test_a_second_render_gives_the_same_test_impl(tmp_path):
    the_tester = tester()
    the_iut = iut("server", "picoquic")
    env, out_dir = compose_environment(tmp_path, [the_tester, the_iut])

    render(env, out_dir)
    compose = render(env, out_dir)

    assert the_tester.environments["TEST_IMPL"] == "picoquic"
    assert "TEST_IMPL" not in the_iut.environments
    assert compose["services"]["tester"]["environment"]["TEST_IMPL"] == "picoquic"


def test_an_implementation_two_services_share_is_named_once(tmp_path):
    the_tester = tester()
    managers = [the_tester, iut("client_a", "quiche"), iut("client_b", "quiche")]
    env, out_dir = compose_environment(tmp_path, managers)

    render(env, out_dir)

    assert the_tester.environments["TEST_IMPL"] == "quiche"
