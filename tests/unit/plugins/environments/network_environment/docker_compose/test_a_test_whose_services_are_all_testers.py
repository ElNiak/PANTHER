"""A Docker Compose test whose service managers are all testers renders.

Each tester keeps the TEST_IMPL its own environments carries, if any, and one
WARNING names the testers, each name once, and each service a tester targets
that has no manager. A test with no service manager logs no WARNING. A test
with an IUT still gives its tester the IUT's name.
"""

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import List, Tuple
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


def service_manager(name, implementation, tester, environments, target=None):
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
            protocol=SimpleNamespace(target=target),
        ),
    )


def render(tmp_path, managers):
    """Render docker-compose.yml for the managers.

    Returns:
        The parsed compose file, the template names rendered and the
        environment's log records.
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
    env.services_managers = managers
    env.initialize(None, out_dir, events, None)

    def write_entrypoint(service, paths, timestamp, script_path, template_path):
        Path(script_path).touch()

    rendered = []
    render_template = env.generate_from_template

    def record_render(**kwargs):
        rendered.append(kwargs["template_name"])
        return render_template(**kwargs)

    env.generate_entrypoint_with_structured_args = write_entrypoint
    env.generate_from_template = record_render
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
    compose = yaml.safe_load(Path(env.services_network_config_file_path).read_text())
    return compose, rendered, collector.records


def all_testers():
    """Two Ivy-like testers and no IUT; the client targets the server tester."""
    return [
        service_manager(
            "client", "panther_ivy", True, {"TEST_IMPL": ""}, target="server"
        ),
        service_manager("server", "panther_ivy", True, {"ROLE": "server"}),
    ]


def warnings_of(records):
    """The messages of the WARNING records."""
    return [message for level, message in records if level == "WARNING"]


def test_a_test_with_only_testers_renders_both_services(tmp_path):
    compose, rendered, _ = render(tmp_path, all_testers())

    assert rendered == ["docker-compose.yml.jinja"]
    assert list(compose["services"]) == ["client", "server"]


def test_each_tester_keeps_its_own_environments(tmp_path):
    managers = all_testers()

    compose, _, _ = render(tmp_path, managers)

    assert managers[0].environments == {"TEST_IMPL": ""}
    assert managers[1].environments == {"ROLE": "server"}
    assert compose["services"]["client"]["environment"]["TEST_IMPL"] == ""
    assert "TEST_IMPL" not in compose["services"]["server"]["environment"]


def test_one_warning_names_the_testers(tmp_path):
    _, _, records = render(tmp_path, all_testers())

    assert warnings_of(records) == [
        "The test configures no non-tester service for its testers, so testers "
        "client, server each keep the TEST_IMPL their own environments give, "
        "if any"
    ]
    assert not [
        message
        for _, message in records
        if message.startswith("Updated TEST_IMPL for ")
    ]


# Each case: the testers as (name, protocol target), and the WARNING's text.
WARNING_CASES = [
    (
        [("client", "server")],
        "The test has no service manager for server (targeted by tester "
        "client), so tester client keeps the TEST_IMPL its own environments "
        "give, if any",
    ),
    (
        [("server", None)],
        "The test configures no non-tester service for its tester, so tester "
        "server keeps the TEST_IMPL its own environments give, if any",
    ),
    (
        [("client", "iut_server"), ("server", "iut_client")],
        "The test has no service manager for iut_server (targeted by tester "
        "client), iut_client (targeted by tester server), so testers client, "
        "server each keep the TEST_IMPL their own environments give, if any",
    ),
    (
        [("client", "iut"), ("second_client", "iut")],
        "The test has no service manager for iut (targeted by testers client, "
        "second_client), so testers client, second_client each keep the "
        "TEST_IMPL their own environments give, if any",
    ),
    (
        [("client", "iut"), ("server", None)],
        "The test has no service manager for iut (targeted by tester client); "
        "tester server targets no service, so testers client, server each keep "
        "the TEST_IMPL their own environments give, if any",
    ),
    (
        [("client", "")],
        "The test configures no non-tester service for its tester, so tester "
        "client keeps the TEST_IMPL its own environments give, if any",
    ),
    (
        [("client", 7)],
        "The test configures no non-tester service for its tester, so tester "
        "client keeps the TEST_IMPL its own environments give, if any",
    ),
    (
        [("a", "x"), ("b", "y"), ("c", None)],
        "The test has no service manager for x (targeted by tester a), y "
        "(targeted by tester b); tester c targets no service, so testers a, b, "
        "c each keep the TEST_IMPL their own environments give, if any",
    ),
    (
        [("a", "x"), ("b", None), ("c", None)],
        "The test has no service manager for x (targeted by tester a); testers "
        "b, c target no service, so testers a, b, c each keep the TEST_IMPL "
        "their own environments give, if any",
    ),
    (
        [("a", "b"), ("b", "x")],
        "The test has no service manager for x (targeted by tester b), so "
        "testers a, b each keep the TEST_IMPL their own environments give, if "
        "any",
    ),
    (
        [("client", "  ")],
        "The test configures no non-tester service for its tester, so tester "
        "client keeps the TEST_IMPL its own environments give, if any",
    ),
    (
        [("a", None), ("a", None)],
        "The test configures no non-tester service for its tester, so tester "
        "a keeps the TEST_IMPL its own environments give, if any",
    ),
    (
        [("a", "x"), ("a", "x")],
        "The test has no service manager for x (targeted by tester a), so "
        "tester a keeps the TEST_IMPL its own environments give, if any",
    ),
]


@pytest.mark.parametrize(
    "testers, expected",
    WARNING_CASES,
    ids=[
        "one-tester-targets-a-service-with-no-manager",
        "one-tester-with-no-target",
        "two-testers-target-two-services-with-no-manager",
        "two-testers-target-one-service-with-no-manager",
        "one-of-two-testers-targets-a-service-with-no-manager",
        "an-empty-target-names-no-service",
        "a-target-that-is-not-a-string-names-no-service",
        "each-of-two-services-with-no-manager-names-its-tester",
        "two-testers-with-no-target-follow-the-service-with-no-manager",
        "a-tester-that-targets-a-tester-is-not-said-to-target-no-service",
        "a-blank-target-names-no-service",
        "a-repeated-tester-with-no-target-is-named-once",
        "a-repeated-tester-with-one-target-is-named-once",
    ],
)
def test_the_warning_names_each_target_that_has_no_manager(tmp_path, testers, expected):
    managers = [
        service_manager(name, "panther_ivy", True, {}, target=target)
        for name, target in testers
    ]

    _, _, records = render(tmp_path, managers)

    assert warnings_of(records) == [expected]


def test_a_test_with_no_service_manager_logs_no_warning(tmp_path):
    _, rendered, records = render(tmp_path, [])

    assert rendered == ["docker-compose.yml.jinja"]
    assert warnings_of(records) == []


def test_a_tester_beside_an_iut_gets_the_iuts_name(tmp_path):
    tester = service_manager(
        "client", "panther_ivy", True, {"TEST_IMPL": ""}, target="server"
    )
    iut = service_manager("server", "picoquic", False, {})

    _, _, records = render(tmp_path, [iut, tester])

    assert tester.environments["TEST_IMPL"] == "picoquic"
    assert warnings_of(records) == []
    assert ("DEBUG", "Updated TEST_IMPL for client: picoquic") in records
