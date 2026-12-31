"""A forced build of an environment's base image happens once per experiment.

Each test, and each replay of a test, has a network environment of its own.
The first one builds the base image; the later ones of the same experiment use
it while Docker still has it. The next experiment of the process builds again,
since the image's files may have changed. Without a forced build, every
environment looks again: a Buildx build starts each time, as here.
"""

from unittest.mock import MagicMock, call, patch

import pytest

from panther.config.core.models.experiment import ExperimentConfig
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.docker_builder.plugin_mixin.environment_manager_docker_mixin import (
    StagedDockerMixin,
)
from panther.core.experiment_manager import ExperimentManager


@pytest.fixture
def builder():
    """A builder stand-in that builds every time it is asked, as when forced.

    Like the real one it notes each image in the process's list. That list and
    the record for this experiment are the real ones.
    """
    DockerBuilder.reset_singleton()
    StagedDockerMixin.reset_base_image_flag()
    instance = MagicMock(name="docker_builder")
    instance.global_config.docker.force_build_docker_image = True
    instance.global_config.docker.no_docker_cache = False
    instance.config_forces_builds = lambda: DockerBuilder.config_forces_builds(instance)
    instance.image_exists.return_value = True

    def build(impl_name, version, **_):
        tag = f"{impl_name}_{version}:amd64"
        DockerBuilder.mark_session_built(tag)
        return tag

    instance.build_image.side_effect = build
    with patch.object(DockerBuilder, "get_instance", return_value=instance):
        yield instance
    DockerBuilder.reset_singleton()
    StagedDockerMixin.reset_base_image_flag()


def _base_image_of_a_new_environment():
    return StagedDockerMixin().build_base_service_image(plugin_manager=None)


@pytest.fixture
def set_up(real_experiment_manager, no_handler_left):
    """Return a function that sets an experiment up and returns its manager.

    It has three tests. Running one of them only makes a new environment's
    base image.
    """
    managers = []

    def make(name):
        manager = ExperimentManager(real_experiment_manager.global_config, name)
        managers.append(manager)
        service = {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
        }
        tests = [
            {
                "name": f"Handshake {number}",
                "network_environment": {"type": "docker_compose"},
                "services": {"server": service},
            }
            for number in range(3)
        ]
        manager.initialize_experiments(ExperimentConfig(tests=tests))
        for case in manager.test_cases:
            case.run = _base_image_of_a_new_environment
        return manager

    yield make
    for manager in managers:
        manager.cleanup()


def test_a_later_environment_uses_the_image_the_first_one_built(builder):
    tags = [_base_image_of_a_new_environment() for _ in range(3)]

    assert tags == ["localhost_single_container_v1:amd64"] * 3
    assert builder.build_image.call_count == 1


def test_an_image_docker_no_longer_has_is_built_again(builder):
    _base_image_of_a_new_environment()
    builder.image_exists.return_value = False

    _base_image_of_a_new_environment()

    assert builder.build_image.call_count == 2


@pytest.mark.parametrize(
    ("force", "no_cache", "builds"),
    [(True, False, 2), (False, True, 2), (False, False, 6)],
    ids=["forced", "no-cache", "not-forced"],
)
def test_each_experiment_of_a_process_builds_its_own_image(
    builder, set_up, force, no_cache, builds
):
    """The web interface runs one experiment after the other in one process."""
    builder.global_config.docker.force_build_docker_image = force
    builder.global_config.docker.no_docker_cache = no_cache
    for name in ("first", "second"):
        set_up(name).run_tests()

    assert builder.build_image.call_count == builds


def test_an_experiment_set_up_before_another_one_ran_builds_its_own_image(
    builder, set_up
):
    """The Dockerfile may change while the first of the two runs."""
    first, second = set_up("first"), set_up("second")

    first.run_tests()
    assert builder.build_image.call_count == 1
    second.run_tests()
    assert builder.build_image.call_count == 2


def test_the_first_environment_asks_docker_nothing_but_to_build(builder):
    """An experiment with one test logs and asks what it did before."""
    _base_image_of_a_new_environment()

    builder.get_effective_build_platform.assert_not_called()
    builder.image_exists.assert_not_called()


@pytest.fixture
def watched():
    """Return an environment, its logger's stand-in and what got its events."""

    class Watched(StagedDockerMixin):
        logger = MagicMock()

    environment, events = Watched(), MagicMock()
    environment.emit_docker_build_started = events.started
    environment.emit_docker_build_completed = events.completed
    return environment, events


FAILED_BUILD = [
    call.started(
        "panther/plugins/services/Dockerfile", "localhost_single_container_v1"
    ),
    call.completed("localhost_single_container_v1", False, "docker went away"),
]


def test_a_failed_build_has_a_started_and_a_completed_event(builder, watched):
    environment, events = watched
    gone = OSError("docker went away")
    builder.get_effective_build_platform.side_effect = gone
    builder.build_image.side_effect = gone

    with pytest.raises(OSError, match="docker went away"):
        environment.build_base_service_image(plugin_manager=None)

    assert events.mock_calls == FAILED_BUILD


def test_a_docker_that_cannot_be_asked_is_met_by_the_build(builder, watched):
    """A lookup that fails is no reuse, and the build reports the error itself."""
    environment, events = watched
    _base_image_of_a_new_environment()
    gone = OSError("docker went away")
    builder.image_exists.side_effect = gone
    builder.build_image.side_effect = gone

    with pytest.raises(OSError, match="docker went away"):
        environment.build_base_service_image(plugin_manager=None)

    assert events.mock_calls == FAILED_BUILD
    [warning] = environment.logger.warning.call_args_list
    assert warning.args[1:] == ("localhost_single_container_v1:amd64", gone)


def test_an_image_that_could_not_be_looked_up_is_built_again(builder, watched):
    """Docker is back by the time the build starts: the image is built again."""
    environment, events = watched
    _base_image_of_a_new_environment()
    builder.image_exists.side_effect = OSError("docker went away")

    environment.build_base_service_image(plugin_manager=None)

    assert events.completed.call_args.args == ("localhost_single_container_v1", True)
    assert builder.build_image.call_count == 2


def test_a_builder_that_cannot_be_made_is_a_failed_build(builder):
    environment = StagedDockerMixin()
    environment.emit_docker_build_completed = MagicMock()

    with patch.object(DockerBuilder, "get_instance", side_effect=OSError("no socket")):
        with pytest.raises(OSError, match="no socket"):
            environment.build_base_service_image(plugin_manager=None)

    environment.emit_docker_build_completed.assert_called_once_with(
        "localhost_single_container_v1", False, "no socket"
    )


def test_a_failed_build_is_tried_again_by_the_next_environment(builder):
    build = builder.build_image.side_effect
    builder.build_image.side_effect = RuntimeError("no space left")
    with pytest.raises(RuntimeError):
        _base_image_of_a_new_environment()
    builder.build_image.side_effect = build

    assert _base_image_of_a_new_environment() == "localhost_single_container_v1:amd64"
