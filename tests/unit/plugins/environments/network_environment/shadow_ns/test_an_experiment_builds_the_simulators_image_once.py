"""An experiment that forces its builds builds the simulator's image once.

It follows the rule of the services' images: the tests of an experiment, and the
replays of a test, share the image, and the next experiment of the process builds
it again. The image a test's container starts, which holds the test's commands,
is built for each test.

Docker is stood in. The experiment manager, its test cases, the environment and
the Docker builder, with its list of what it has built, are the real ones. No
test here has a tester, so each one is graded as failed once it has run.
"""

import io
import logging
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.core.experiment_manager import ExperimentManager

# What starts a program while the stand-in is in subprocess.Popen's place
POPEN = subprocess.Popen
SIMULATOR = "shadow_ns-"
TEST_IMAGE = "shadow_ns:"


def shadow_test(name, iterations=1, **service_docker):
    """Return a Shadow test of one server, with its service's Docker settings."""
    server = {
        "timeout": 60,
        "implementation": {"name": "picoquic_shadow", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
    }
    if service_docker:
        server["docker"] = service_docker
    return {
        "name": name,
        "iterations": iterations,
        "network_environment": {"type": "shadow_ns"},
        "steps": {"wait": 1},
        "services": {"pico_server": server},
    }


class Builds:
    """What a stand-in daemon is asked to build, by either way.

    Attributes:
        simulator: Of each build of the simulator's image, its name, whether it
            was without the cache, and its build arguments.
        failures: The errors the next builds of that image end with.
        before_command: Called with each docker command before it is answered.
    """

    def __init__(self, daemon):
        """Put this between the daemon and PANTHER."""
        self.daemon = daemon
        self.simulator = []
        self.failures = []
        self.before_command = lambda command: None
        self._run, self._client = daemon.run, daemon.client
        daemon.run, daemon.client = self.run, self.client

    def test_images(self):
        """Return how many images of a test were built."""
        return sum(name.startswith(TEST_IMAGE) for name in self.daemon.built)

    def _ask(self, name, no_cache, arguments):
        if name.startswith(SIMULATOR):
            self.simulator.append((name, no_cache, arguments))
            if self.failures:
                raise self.failures.pop()

    def client(self):
        """Return the SDK client, whose builds are kept here."""
        client = self._client()
        build = client.images.build.side_effect

        def kept(**options):
            self._ask(options["tag"], options["nocache"], options["buildargs"])
            return build(**options)

        client.images.build.side_effect = kept
        return client

    def run(self, command, **options):
        """Answer what Buildx asks before a build; the rest is the daemon's."""
        self.before_command(command)
        if self.daemon.buildx and command[:3] in (
            ["docker", "context", "show"],
            ["docker", "buildx", "inspect"],
        ):
            return subprocess.CompletedProcess(command, 0, "default\n", "")
        return self._run(command, **options)

    def popen(self, command, *arguments, **options):
        """Stand in for a Buildx build, which prints nothing."""
        if command[0] != "docker":
            # The fixture's openssl
            return POPEN(command, *arguments, **options)
        assert command[:3] == ["docker", "buildx", "build"], command
        name = command[command.index("--tag") + 1]
        build_arguments = dict(
            command[place + 1].split("=", 1)
            for place, word in enumerate(command)
            if word == "--build-arg"
        )
        self._ask(name, "--no-cache" in command, build_arguments)
        self.daemon.built.append(name)
        self.daemon.images.add(name)
        return SimpleNamespace(
            stdout=io.StringIO(),
            stderr=io.StringIO(),
            wait=lambda timeout=None: 0,
            poll=lambda: 0,
            kill=lambda: None,
        )


@pytest.fixture
def builds(stand_in):
    """Put a stand-in daemon behind PANTHER, for a whole process of experiments."""
    daemon = stand_in.Docker()
    # A simulation has ended at the first look
    daemon.ends = (0, 0)
    kept = Builds(daemon)
    with stand_in.standing_in(daemon), patch.object(subprocess, "Popen", kept.popen):
        yield kept


@pytest.fixture
def run_experiment(builds, tmp_path):
    """Return a function that runs an experiment as ``panther run`` does.

    The handlers its observers leave on loggers are closed at the test's end.
    """

    def run(*tests, **docker):
        config_file = tmp_path / "experiment.yaml"
        settings = {
            "logging": {"level": "ERROR"},
            "paths": {"output_dir": str(tmp_path / "outputs")},
            "progress": {"enable_progress_bar": False},
            "docker": {
                "force_build_docker_image": True,
                "log_docker_image_build": False,
                "use_buildx": False,
                **docker,
            },
            "tests": list(tests),
        }
        config_file.write_text(yaml.safe_dump(settings))
        global_config, experiment = ConfigurationManager().load_full_config(
            str(config_file)
        )
        manager = ExperimentManager(global_config, "simulator")
        try:
            manager.initialize_experiments(experiment)
            manager.run_tests()
        finally:
            manager.cleanup()

    yield run
    for logger in [logging.root, *logging.root.manager.loggerDict.values()]:
        for handler in list(getattr(logger, "handlers", ())):
            if str(getattr(handler, "baseFilename", "")).startswith(str(tmp_path)):
                logger.removeHandler(handler)
                handler.close()


@pytest.fixture(params=["buildx", "plain"])
def way(request, builds):
    """The Docker settings of the two ways to build."""
    builds.daemon.buildx = request.param == "buildx"
    return {"use_buildx": builds.daemon.buildx, "multi_platform": builds.daemon.buildx}


@pytest.mark.parametrize("no_cache", [False, True], ids=["cache", "no-cache"])
def test_each_experiment_builds_the_simulator_once_and_each_test_its_own_image(
    builds, run_experiment, way, no_cache
):
    """Two replays and a second test share it; the next experiment does not."""
    for number in (1, 2):
        run_experiment(
            shadow_test("replayed", iterations=2),
            shadow_test("second"),
            no_docker_cache=no_cache,
            **way,
        )

        assert builds.test_images() == 3 * number
        assert [flag for _, flag, _ in builds.simulator] == [no_cache] * number


def test_a_failed_build_is_tried_again_by_the_next_test(builds, run_experiment, way):
    """Only a build that ended well counts, though an older image has the name."""
    run_experiment(shadow_test("older"), **way)
    builds.simulator.clear()
    builds.failures.append(OSError("no space left"))

    run_experiment(
        shadow_test("first"), shadow_test("second"), shadow_test("third"), **way
    )

    assert len(builds.simulator) == 2
    assert builds.test_images() == 1 + 2, "the first test starts nothing"


def test_an_image_removed_between_two_tests_is_built_again(builds, run_experiment, way):
    """The list says what was built, Docker whether it is still there."""

    def remove_after_the_first_test(command):
        if command[1] == "rmi" and builds.test_images() == 1:
            builds.daemon.images -= {name for name, _, _ in builds.simulator}

    builds.before_command = remove_after_the_first_test
    run_experiment(
        shadow_test("first"), shadow_test("second"), shadow_test("third"), **way
    )

    assert len(builds.simulator) == 2
    assert builds.test_images() == 3


@pytest.mark.parametrize(
    ("force", "expected"), [(True, 1), (False, 0)], ids=["forced", "not-forced"]
)
def test_a_services_own_docker_settings_do_not_reach_the_simulator(
    builds, run_experiment, force, expected
):
    """Tests that differ in them share its image: only the global setting counts."""
    run_experiment(shadow_test("older"))
    builds.simulator.clear()

    run_experiment(
        shadow_test("a", force_build_docker_image=False, build_args={"MINE": "1"}),
        shadow_test("b", force_build_docker_image=True, build_args={"MINE": "2"}),
        force_build_docker_image=force,
        build_args={"MINE": "0"},
    )

    assert len(builds.simulator) == expected
    assert all("MINE" not in arguments for _, _, arguments in builds.simulator)


def test_each_platform_has_a_simulator_of_its_own(stand_in, builds, tmp_path):
    """What was built for one platform does not stand for another."""
    builds.daemon.buildx = True
    for number, platform in enumerate(["linux/amd64", "linux/arm64", "linux/amd64"]):
        folder = tmp_path / str(number)
        folder.mkdir()
        shadow = stand_in.set_up_shadow(folder, force=True)
        docker = shadow.env.global_config.docker
        docker.multi_platform, docker.target_platform = True, platform
        shadow.env.run()
        shadow.env.teardown_environment()

    assert [name.rsplit("-", 1)[-1] for name, _, _ in builds.simulator] == [
        "amd64",
        "arm64",
    ]


def test_the_settings_description_says_how_often_the_simulator_is_built():
    """The forms and the generated configuration show it."""
    from panther.config.core.models.global_config import DockerConfig

    said = DockerConfig.model_fields["force_build_docker_image"].description

    assert "once in an experiment" in said
    assert "simulator's at every test" not in said
