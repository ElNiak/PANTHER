"""Each experiment of a process builds its services' images when it forces builds.

The web interface runs one experiment after the other in one process. An image
that an earlier one built may be old, since a Dockerfile can change in between.
So the list of the images this process has built is emptied when an experiment
starts to run its tests. It is not emptied for each test, or for each replay of
one: those share the images.

The Docker daemon and the ``docker`` command are replaced, and a test's run only
prepares its services. The experiment manager, the services' image builds and
the builder with its list are real.
"""

import io
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from docker.errors import ImageNotFound

from panther.config.core.models.experiment import ExperimentConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)
from panther.core.exceptions.experiment_exceptions import PantherException
from panther.core.experiment_manager import ExperimentManager

pytestmark = pytest.mark.usefixtures("no_handler_left")

BUILDER_MODULE = "panther.core.docker_builder.docker_builder"


class PicoquicLikeService(ServiceManagerDockerMixin):
    """The attributes prepare() reads from a service manager."""

    def __init__(self, case, global_config):
        super().__init__()
        self.implementation_name = "picoquic"
        self.service_name = "server"
        self.global_config = global_config
        self.service_config_to_test = case.test_config.services["server"]
        self.test_case = case

    def get_test_context(self):
        return None

    def notify_service_event(self, event, **kwargs):
        """Drop the event: these tests read the builds only."""


class Daemon:
    """A Docker daemon that keeps its images, and the ``docker`` command."""

    def __init__(self):
        self.images = set()
        #: Of each service image built: its Dockerfile's text, whether without cache
        self.service_builds = []
        self.client = MagicMock()
        self.client.images.get.side_effect = self.get
        self.client.images.build.side_effect = self.build

    def get(self, name):
        if name not in self.images:
            raise ImageNotFound(name)
        return MagicMock(id=f"sha256:{name}")

    def add(self, name, dockerfile, no_cache):
        self.images.add(name)
        if name.startswith("picoquic"):
            self.service_builds.append((Path(dockerfile).read_text(), no_cache))

    def build(self, path, dockerfile, tag, nocache, **kwargs):
        self.add(tag, Path(path) / dockerfile, nocache)
        return MagicMock(id=f"sha256:{tag}"), []

    def run(self, command, *args, **kwargs):
        return subprocess.CompletedProcess(command, 0, "default\n", "")

    def popen(self, command, *args, cwd, **kwargs):
        """The Buildx build, which prints nothing and exits 0."""
        name = command[command.index("--tag") + 1]
        dockerfile = Path(cwd) / command[command.index("--file") + 1]
        self.add(name, dockerfile, "--no-cache" in command)
        return SimpleNamespace(
            stdout=io.StringIO(),
            stderr=io.StringIO(),
            wait=lambda timeout=None: 0,
            poll=lambda: 0,
            kill=lambda: None,
        )


@pytest.fixture
def daemon():
    fake = Daemon()
    DockerBuilder.reset_singleton()
    with (
        patch(f"{BUILDER_MODULE}.docker.from_env", return_value=fake.client),
        patch(f"{BUILDER_MODULE}.subprocess.run", side_effect=fake.run),
        patch(f"{BUILDER_MODULE}.subprocess.Popen", side_effect=fake.popen),
    ):
        yield fake


@pytest.fixture(params=["buildx", "plain"])
def docker_settings(request):
    """The two ways to build, for another platform than this machine's or not."""
    if request.param == "buildx":
        return {"use_buildx": True, "multi_platform": True}
    return {"use_buildx": False}


@pytest.fixture
def dockerfile(tmp_path):
    """The service's Dockerfile, in a plugin folder of its own."""
    path = tmp_path / "picoquic" / "Dockerfile"
    path.parent.mkdir()
    path.write_text("FROM panther_base_service\n")
    return path


@pytest.fixture
def set_up(daemon, dockerfile, tmp_path):
    """Return a function that sets an experiment up and returns its manager.

    It has a test that is replayed three times and a second test, all with the
    same service.
    """
    managers = []

    def make(name, **docker):
        global_config = GlobalConfig(
            paths={"output_dir": str(tmp_path / "outputs")},
            progress={"enable_progress_bar": False},
            docker={"log_docker_image_build": False, **docker},
        )
        manager = ExperimentManager(global_config, name)
        managers.append(manager)
        tests = [
            {
                "name": test_name,
                "iterations": iterations,
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "server": {
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {
                            "name": "quic",
                            "version": "rfc9000",
                            "role": "server",
                        },
                    }
                },
            }
            for test_name, iterations in (("Replayed", 3), ("Second", 1))
        ]
        manager.initialize_experiments(ExperimentConfig(tests=tests))
        assert len(manager.test_cases) == 4
        for case in manager.test_cases:
            case.service_managers = [PicoquicLikeService(case, global_config)]
            case.plugin_manager = SimpleNamespace(
                get_plugin=lambda name: SimpleNamespace(path=str(dockerfile.parent)),
                experiment_context=manager,
            )
            case.run = case.prepare_services
        return manager

    yield make
    for manager in managers:
        manager.cleanup()


@pytest.mark.parametrize("no_cache", [False, True], ids=["cache", "no-cache"])
def test_each_experiment_that_forces_builds_builds_its_images_once(
    daemon, dockerfile, set_up, docker_settings, no_cache
):
    """The second one builds the changed file, and without the cache if asked."""
    docker_settings.update(force_build_docker_image=True, no_docker_cache=no_cache)
    first_text = dockerfile.read_text()

    set_up("first", **docker_settings).run_tests()
    assert daemon.service_builds == [(first_text, no_cache)]

    dockerfile.write_text(first_text + "RUN true\n")
    set_up("second", **docker_settings).run_tests()
    assert daemon.service_builds[1:] == [(first_text + "RUN true\n", no_cache)]


def test_an_image_missing_in_a_later_experiment_is_built_without_the_cache(
    daemon, set_up, docker_settings
):
    """Also when ``no_docker_cache`` is set alone."""
    docker_settings.update(force_build_docker_image=False, no_docker_cache=True)
    set_up("first", **docker_settings).run_tests()
    daemon.images.clear()

    set_up("second", **docker_settings).run_tests()

    assert [no_cache for _, no_cache in daemon.service_builds] == [True, True]


def test_an_experiment_that_forces_nothing_uses_the_earlier_ones_images(
    daemon, set_up, docker_settings
):
    docker_settings.update(force_build_docker_image=False)
    for name in ("first", "second"):
        set_up(name, **docker_settings).run_tests()

    assert len(daemon.service_builds) == 1


def test_an_experiment_set_up_before_another_one_ran_builds_its_own_images(
    daemon, set_up, docker_settings
):
    """The Dockerfile may change while the first of the two runs."""
    docker_settings.update(force_build_docker_image=True)
    first, second = (set_up(name, **docker_settings) for name in ("first", "second"))

    first.run_tests()
    assert len(daemon.service_builds) == 1
    second.run_tests()
    assert len(daemon.service_builds) == 2


@pytest.mark.parametrize("fails", ["at its set-up", "when its tests start"])
def test_an_experiment_whose_start_fails_leaves_the_next_one_its_builds(
    daemon, set_up, docker_settings, fails
):
    docker_settings.update(force_build_docker_image=True)
    set_up("first", **docker_settings).run_tests()

    error = RuntimeError("no start")
    if fails == "at its set-up":
        with patch("panther.core.experiment_manager.TestCase", side_effect=error):
            with pytest.raises(PantherException, match="no start"):
                set_up("failed", **docker_settings)
    else:
        failed = set_up("failed", **docker_settings)
        failed.experiment_emitter.emit_execution_started = MagicMock(side_effect=error)
        with pytest.raises(PantherException, match="no start"):
            failed.run_tests()
    assert len(daemon.service_builds) == 1

    set_up("next", **docker_settings).run_tests()
    assert len(daemon.service_builds) == 2


def test_an_image_whose_build_failed_is_built_by_the_next_service(
    daemon, set_up, docker_settings
):
    """A guard: only a build that ended well is in the list.

    An older image has the name, so that only the list can ask for the build.
    """
    docker_settings.update(force_build_docker_image=True)
    set_up("earlier", **docker_settings).run_tests()
    DockerBuilder.reset_singleton()
    daemon.service_builds.clear()
    manager = set_up("first", **docker_settings)
    add, failures = daemon.add, [OSError("no space left")]

    def add_but_once(name, *args):
        if name.startswith("picoquic") and failures:
            raise failures.pop()
        add(name, *args)

    with patch.object(daemon, "add", add_but_once):
        with pytest.raises(Exception, match="no space left"):
            manager.test_cases[0].run()
        assert daemon.service_builds == []
        manager.test_cases[1].run()

    assert len(daemon.service_builds) == 1
