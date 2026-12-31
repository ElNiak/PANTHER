"""The end-of-experiment Docker cleanup runs only the steps the docker config keeps.

When an experiment ends, its cleanup removes the dangling images PANTHER built,
the exited PANTHER containers and the unused PANTHER volumes. The docker config's
``remove_images_after``, ``remove_containers_after`` and
``remove_docker_volume`` (each true by default) turn each step off. The builder
is one object per process, so the cleanup takes it as it is.

The Docker builder is replaced by a mock, so no daemon is reached. Each test
removes the file handlers its experiment's observers left under its tmp_path.
"""

from unittest.mock import MagicMock, call, patch

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder import DockerBuilder
from panther.core.experiment_manager import ExperimentManager
from panther.core.observer.factory import get_observer_factory
from panther.core.observer.management.event_manager import EventManager

pytestmark = pytest.mark.usefixtures("no_handler_left")


@pytest.fixture
def builder():
    """Replace the process's Docker builder with a mock whose daemon answers."""
    mock_builder = MagicMock()
    mock_builder.is_docker_available.return_value = True
    mock_builder.remove_dangling_images.return_value = False
    mock_builder.client.containers.list.return_value = []
    mock_builder.client.volumes.list.return_value = []
    with patch.object(DockerBuilder, "get_instance", return_value=mock_builder):
        yield mock_builder


@pytest.fixture
def fresh_event_manager():
    """Give the experiment its own event manager and the factory its defaults."""
    EventManager.reset_instance()
    yield
    get_observer_factory(GlobalConfig())
    EventManager.reset_instance()


def _run_experiment(tmp_path, **docker_settings):
    """Run an experiment with no test through to its cleanup.

    Args:
        tmp_path: Folder the experiment's outputs go under.
        **docker_settings: docker config fields to set.
    """
    config = GlobalConfig()
    config.paths.output_dir = str(tmp_path / "outputs")
    for key, value in docker_settings.items():
        setattr(config.docker, key, value)
    with ExperimentManager(global_config=config, experiment_name="cleanup"):
        pass


def test_every_cleanup_step_runs_by_default(
    tmp_path, home, builder, fresh_event_manager
):
    """With the defaults the images, containers and volumes are cleaned up.

    The cleanup asks for the shared builder with no argument, which would
    change it for a later experiment.
    """
    _run_experiment(tmp_path)

    assert DockerBuilder.get_instance.call_args_list[-1] == call()
    builder.remove_dangling_images.assert_called_once_with()
    builder.client.containers.list.assert_called_once()
    builder.client.volumes.list.assert_called_once()


def test_no_cleanup_step_runs_with_every_switch_off(
    tmp_path, home, builder, fresh_event_manager
):
    """With the three switches false no image, container or volume is touched."""
    _run_experiment(
        tmp_path,
        remove_images_after=False,
        remove_containers_after=False,
        remove_docker_volume=False,
    )

    builder.remove_dangling_images.assert_not_called()
    builder.client.containers.list.assert_not_called()
    builder.client.volumes.list.assert_not_called()


def test_remove_images_after_false_keeps_only_the_image_step_off(
    tmp_path, home, builder, fresh_event_manager
):
    """Each switch turns off its own step only."""
    _run_experiment(tmp_path, remove_images_after=False)

    builder.remove_dangling_images.assert_not_called()
    builder.client.containers.list.assert_called_once()
    builder.client.volumes.list.assert_called_once()


def test_remove_containers_after_false_keeps_only_the_container_step_off(
    tmp_path, home, builder, fresh_event_manager
):
    """The container switch turns off the container step only.

    The containers are still listed, since a live project's volumes are spared.
    """
    exited = MagicMock(
        status="exited",
        labels={"org.panther.project": "0-test"},
        attrs={"State": {"FinishedAt": "2020-01-01T00:00:00Z"}},
    )
    builder.client.containers.list.return_value = [exited]

    _run_experiment(tmp_path, remove_containers_after=False)

    builder.remove_dangling_images.assert_called_once_with()
    builder.client.containers.list.assert_called_once()
    exited.remove.assert_not_called()
    builder.client.volumes.list.assert_called_once()


def test_remove_docker_volume_false_keeps_only_the_volume_step_off(
    tmp_path, home, builder, fresh_event_manager
):
    """The volume switch turns off the volume step only."""
    _run_experiment(tmp_path, remove_docker_volume=False)

    builder.remove_dangling_images.assert_called_once_with()
    builder.client.containers.list.assert_called_once()
    builder.client.volumes.list.assert_not_called()
