"""A service with ``build_from_source: false`` runs a prebuilt image and builds nothing."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.global_config import DockerConfig
from panther.config.core.models.service import ServiceConfig
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)
from panther.core.exceptions.fast_fail import DockerBuildException

# The mixin reaches DockerBuilder through its module-level name and, for the
# docker_builder property, through the defining module: both are replaced.
MIXIN_BUILDER = (
    "panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin."
    "DockerBuilder"
)
LAZY_BUILDER = "panther.core.docker_builder.docker_builder.DockerBuilder"
BASE_IMAGE = "panther_base_service"


class PicoquicLikeService(ServiceManagerDockerMixin):
    """The attributes prepare() reads from a service manager, and an event log."""

    def __init__(self, service_config, global_config=None):
        super().__init__()
        self.implementation_name = "picoquic"
        self.service_name = "picoquic_server"
        self.global_config = global_config
        self.service_config_to_test = service_config
        self.events = []

    def get_test_context(self):
        return None

    def notify_service_event(self, event, **kwargs):
        self.events.append(event)


def service_config(**fields):
    return ServiceConfig(
        implementation={"name": "picoquic", "type": "iut"},
        protocol={"name": "quic", "role": "server"},
        **fields,
    )


@pytest.fixture
def builder():
    """A DockerBuilder stand-in: tags are '<impl>:tag', nothing exists locally."""
    instance = MagicMock(name="docker_builder")
    instance.generate_image_tag.side_effect = lambda impl_name, **kw: f"{impl_name}:tag"
    instance.get_target_platform.return_value = "linux/amd64"
    instance.get_effective_build_platform.return_value = "linux/amd64"
    instance.validate_build_mode_for_architecture.side_effect = lambda mode: mode
    instance.image_exists.return_value = False
    instance.build_image.side_effect = lambda impl_name, **kw: f"{impl_name}:tag"
    docker_class = MagicMock(name="DockerBuilder")
    docker_class.get_instance.return_value = instance
    docker_class.return_value = instance
    docker_class.was_built_this_session.return_value = False
    with patch(MIXIN_BUILDER, docker_class), patch(LAZY_BUILDER, docker_class):
        yield instance


@pytest.fixture
def plugin_manager(tmp_path):
    plugin_file = tmp_path / "picoquic.py"
    plugin_file.write_text("")
    info = SimpleNamespace(path=str(plugin_file))
    return SimpleNamespace(get_plugin=lambda name: info, experiment_context=None)


def tags_looked_up(builder):
    return [c.kwargs["impl_name"] for c in builder.generate_image_tag.call_args_list]


def test_a_present_prebuilt_image_is_used_and_nothing_is_built(builder, plugin_manager):
    builder.image_exists.return_value = True
    service = PicoquicLikeService(service_config(build_from_source=False))

    service.prepare(plugin_manager)

    builder.build_image.assert_not_called()
    assert BASE_IMAGE not in tags_looked_up(builder)
    assert service.docker_image_tag == "picoquic:tag"
    assert service.runtime_mode == "minimal"
    assert "preparation_completed" in service.events


def test_docker_image_names_the_prebuilt_image(builder, plugin_manager):
    builder.image_exists.return_value = True
    service = PicoquicLikeService(
        service_config(build_from_source=False, docker_image="example/picoquic:pin")
    )

    service.prepare(plugin_manager)

    builder.image_exists.assert_called_with("example/picoquic:pin")
    builder.build_image.assert_not_called()
    assert service.docker_image_tag == "example/picoquic:pin"


def test_a_missing_prebuilt_image_raises_naming_it(builder, plugin_manager):
    service = PicoquicLikeService(service_config(build_from_source=False))

    with pytest.raises(DockerBuildException, match="picoquic:tag") as raised:
        service.prepare(plugin_manager)

    assert raised.value.context["image_name"] == "picoquic:tag"
    builder.build_image.assert_not_called()
    assert "preparation_failed" in service.events


def test_a_forced_build_does_not_build_a_prebuilt_service(builder, plugin_manager):
    builder.image_exists.return_value = True
    global_config = SimpleNamespace(docker=DockerConfig(force_build_docker_image=True))
    service = PicoquicLikeService(
        service_config(build_from_source=False), global_config=global_config
    )

    service.prepare(plugin_manager)

    builder.build_image.assert_not_called()
    assert service.docker_image_tag == "picoquic:tag"


def test_build_from_source_builds_the_base_then_the_service_image(
    builder, plugin_manager
):
    service = PicoquicLikeService(service_config())

    service.prepare(plugin_manager)

    built = [c.kwargs["impl_name"] for c in builder.build_image.call_args_list]
    assert built == [BASE_IMAGE, "picoquic"]
    assert service.docker_image_tag == "picoquic:tag"
