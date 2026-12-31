"""Each replay of a test has a container and an image name of its own.

A name is cut at 50 characters. The replay's number ends it and stays, so that a
container one replay left behind does not hold the next one's name. A test that
is no replay keeps the name it had, also when its own name reads like one.
"""

from types import SimpleNamespace

import pytest

from panther.config.core.models.experiment import TestConfig
from panther.plugins.environments.network_environment.localhost_single_container import (
    localhost_single_container,
)
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
    LocalhostSingleContainerConfig,
)

SHIPPED = "Localhost QUIC Client-Server Communication Test"


@pytest.fixture
def docker_name(tmp_path):
    """Return a function that gives the name a real environment takes for a test."""

    def name(test):
        env = localhost_single_container.LocalhostSingleContainerEnvironment(
            LocalhostSingleContainerConfig(),
            str(tmp_path),
            "network_environment",
            "localhost_single_container",
            SimpleNamespace(register_observer=lambda *_: None),
        )
        env.initialize(test, str(tmp_path), None, None)
        return env.docker_name

    return name


def _test(name, iterations=1):
    """Return a test with one service."""
    service = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
    }
    return TestConfig(
        name=name,
        iterations=iterations,
        network_environment={"type": "localhost_single_container"},
        services={"server": service},
    )


@pytest.mark.parametrize("iterations", [2, 10, 1000])
def test_the_names_of_a_long_tests_replays_differ(docker_name, iterations):
    replays = _test(SHIPPED, iterations).replays()
    replays = [replays[0], replays[1], replays[-1]]

    names = [docker_name(replay) for replay in replays]

    for name, replay in zip(names, replays):
        assert name.startswith("localhost_localhost_quic_client_server_")
        number = replay.name.removeprefix(SHIPPED)
        assert name.endswith(number.replace(" ", "_"))
        assert len(name) <= len("localhost_") + 50
    assert len(set(names)) == len({replay.name for replay in replays})


def test_a_short_name_is_not_cut(docker_name):
    _, second = _test("Short", 2).replays()

    assert docker_name(second) == "localhost_short_replay_2_of_2"


@pytest.mark.parametrize(
    ("name", "cut"),
    [
        (SHIPPED, "localhost_quic_client_server_communication_test"),
        (
            f"{SHIPPED} replay 02 of 10",
            "localhost_quic_client_server_communication_test_re",
        ),
        ("a" * 49 + " b", "a" * 49),
    ],
    ids=["shipped", "named-like-a-replay", "cut-at-a-space"],
)
def test_a_test_that_is_no_replay_keeps_its_name(docker_name, name, cut):
    assert docker_name(_test(name)) == f"localhost_{cut}"
