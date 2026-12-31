"""The replays of a test share its services' images, also when builds are forced.

Each replay has service managers of its own, and each of them prepares its
image. A forced build builds an image once per run: the replays' settings are
the same, and so is the image's tag.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)


class PicoquicLikeService(ServiceManagerDockerMixin):
    """The attributes prepare() reads from a service manager."""

    def __init__(self, test_config, global_config):
        super().__init__()
        self.implementation_name = "picoquic"
        self.service_name = "server"
        self.global_config = global_config
        self.service_config_to_test = test_config.services["server"]
        self.test_case = SimpleNamespace(test_config=test_config)

    def get_test_context(self):
        return None

    def notify_service_event(self, event, **kwargs):
        """Drop the event: this test reads the build calls only."""

    def _verify_cached_image(self, docker_builder, image_tag):
        return True


@pytest.fixture
def builder():
    """A builder stand-in whose images exist from the start, as before a run.

    The record of the images built in this process is the real one.
    """
    DockerBuilder.reset_singleton()
    instance = MagicMock(name="docker_builder")
    instance.generate_image_tag.side_effect = lambda impl_name, **_: f"{impl_name}:tag"
    instance.validate_build_mode_for_architecture.side_effect = lambda mode: mode
    instance.image_exists.return_value = True

    def build(impl_name, **_):
        DockerBuilder.mark_session_built(f"{impl_name}:tag")
        return f"{impl_name}:tag"

    instance.build_image.side_effect = build
    with patch.object(DockerBuilder, "get_instance", return_value=instance):
        yield instance
    DockerBuilder.reset_singleton()


@pytest.mark.parametrize(("forced", "builds"), [(True, 1), (False, 0)])
def test_a_forced_build_builds_each_image_once(builder, tmp_path, forced, builds):
    plugin_file = tmp_path / "picoquic.py"
    plugin_file.write_text("", encoding="utf-8")
    plugin_manager = SimpleNamespace(
        get_plugin=lambda name: SimpleNamespace(path=str(plugin_file)),
        experiment_context=None,
    )
    global_config = GlobalConfig(docker={"force_build_docker_image": forced})
    test = TestConfig(
        name="Often",
        iterations=3,
        network_environment={"type": "docker_compose"},
        services={
            "server": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
            }
        },
    )

    services = [PicoquicLikeService(r, global_config) for r in test.replays()]
    for service in services:
        service.prepare(plugin_manager)

    built = [call.kwargs["impl_name"] for call in builder.build_image.call_args_list]
    assert sorted(built) == sorted(["panther_base_service", "picoquic"] * builds)
    assert {service.docker_image_tag for service in services} == {"picoquic:tag"}
