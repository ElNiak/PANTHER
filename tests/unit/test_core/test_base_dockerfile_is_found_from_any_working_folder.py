"""The base service image's Dockerfile is PANTHER's own, from any working folder."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import panther
from panther.config.core.models.service import ServiceConfig
from panther.core.docker_builder.plugin_mixin.environment_manager_docker_mixin import (
    StagedDockerMixin,
)
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)

# Each mixin reaches DockerBuilder through its module-level name; the
# docker_builder property reaches it through the defining module.
BUILDER_NAMES = (
    "panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin."
    "DockerBuilder",
    "panther.core.docker_builder.plugin_mixin.environment_manager_docker_mixin."
    "DockerBuilder",
    "panther.core.docker_builder.docker_builder.DockerBuilder",
)
SERVICES = Path(panther.__file__).resolve().parent / "plugins" / "services"


class PicoquicLikeService(ServiceManagerDockerMixin):
    """The attributes prepare() reads from a service manager."""

    def __init__(self):
        super().__init__()
        self.implementation_name = "picoquic"
        self.service_name = "picoquic_server"
        self.service_config_to_test = ServiceConfig(
            implementation={"name": "picoquic", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
        )

    def get_test_context(self):
        return None

    def notify_service_event(self, event, **kwargs):
        """Drop the event: these tests read the build call only."""


@pytest.fixture
def builder():
    """A DockerBuilder stand-in that records build_image calls; no image exists."""
    StagedDockerMixin.reset_base_image_flag()
    instance = MagicMock(name="docker_builder")
    instance.generate_image_tag.side_effect = lambda impl_name, **kw: f"{impl_name}:tag"
    instance.get_target_platform.return_value = "linux/amd64"
    instance.get_effective_build_platform.return_value = "linux/amd64"
    instance.validate_build_mode_for_architecture.side_effect = lambda mode: mode
    instance.image_exists.return_value = False
    instance.build_image.side_effect = lambda impl_name, **kw: f"{impl_name}:tag"
    docker_class = MagicMock(name="DockerBuilder", return_value=instance)
    docker_class.get_instance.return_value = instance
    docker_class.was_built_this_session.return_value = False
    patches = [patch(name, docker_class) for name in BUILDER_NAMES]
    for replaced in patches:
        replaced.start()
    yield instance
    for replaced in patches:
        replaced.stop()
    StagedDockerMixin.reset_base_image_flag()


@pytest.fixture(params=["an empty folder", "another checkout's root"])
def working_folder(request, tmp_path, monkeypatch):
    """Start the test in a folder that is not the root of the imported PANTHER."""
    folder = tmp_path / "working"
    folder.mkdir()
    if request.param == "another checkout's root":
        other_services = folder / "panther" / "plugins" / "services"
        other_services.mkdir(parents=True)
        for name in ("Dockerfile", "Dockerfile.buildkit"):
            (other_services / name).write_text("FROM scratch\n")
    monkeypatch.chdir(folder)
    return folder


def build_files(builder, impl_name):
    """Return the (Dockerfile, build context) of each build of ``impl_name``."""
    return [
        (call.kwargs["dockerfile_path"], call.kwargs["context_path"])
        for call in builder.build_image.call_args_list
        if call.kwargs["impl_name"] == impl_name
    ]


@pytest.mark.parametrize(
    ("buildx_available", "file_name"),
    [(True, "Dockerfile.buildkit"), (False, "Dockerfile")],
)
def test_a_service_builds_the_base_image_from_panthers_own_folder(
    builder, working_folder, tmp_path, buildx_available, file_name
):
    builder._check_buildx_available.return_value = buildx_available
    plugin_file = tmp_path / "picoquic.py"
    plugin_file.write_text("")
    plugin_manager = SimpleNamespace(
        get_plugin=lambda name: SimpleNamespace(path=str(plugin_file)),
        experiment_context=None,
    )

    PicoquicLikeService().prepare(plugin_manager)

    [(dockerfile, context)] = build_files(builder, "panther_base_service")
    assert dockerfile.is_file(), dockerfile
    assert dockerfile.resolve() == SERVICES / file_name
    assert context.resolve() == SERVICES


def test_an_environment_builds_the_base_image_from_panthers_own_folder(
    builder, working_folder
):
    StagedDockerMixin().build_base_service_image(plugin_manager=None)

    [(dockerfile, context)] = build_files(builder, "localhost_single_container")
    assert dockerfile.is_file(), dockerfile
    assert dockerfile.resolve() == SERVICES / "Dockerfile"
    assert context.resolve() == SERVICES


@pytest.mark.parametrize(
    ("built", "handed_on"),
    [
        ("localhost_single_container:tag", "localhost_single_container:tag"),
        (None, "localhost_single_container_v1"),
    ],
)
def test_an_environment_hands_on_the_tag_its_base_image_was_built_under(
    builder, built, handed_on
):
    builder.build_image.side_effect = lambda **kwargs: built
    environment = StagedDockerMixin()

    tags = [environment.build_base_service_image(plugin_manager=None) for _ in "ab"]

    # The second call builds nothing and gives the same tag.
    assert tags == [handed_on] * 2
    assert len(build_files(builder, "localhost_single_container")) == 1
