"""A Localhost or Shadow test runs as root and says that it does not use the setting.

``docker.user_mapping`` asks for containers that run as another user than their
image's. The one container of these tests cannot start its programs then, so it is
given no user. The files that Shadow's simulator writes in a folder of this computer
are handed to the user who runs PANTHER, as after a Docker Compose test. Docker is
stood in.
"""

import logging
import os
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from panther.config.core.models.global_config import (
    DockerConfig,
    DockerUserMappingConfig,
)
from panther.plugins.environments.network_environment.localhost_single_container import (
    localhost_single_container,
)
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
    LocalhostSingleContainerConfig,
)
from panther.plugins.environments.network_environment.shadow_ns import shadow_ns

HOST_USER = 1000

NAMES_ANOTHER_USER = (
    {"run_as_host_user": True},
    {"custom_uid": 1000, "custom_gid": 1001},
    {"custom_uid": 0, "custom_gid": 1001},
)
NAMES_NO_OTHER_USER = (
    {},
    {"custom_uid": 1000},
    {"custom_uid": 0, "custom_gid": 0},
    {"run_as_host_user": True, "custom_uid": 0, "custom_gid": 0},
)


class Records(logging.Handler):
    """Keep every record's level name and text."""

    def __init__(self):
        """Take every level."""
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        """Keep one record."""
        self.lines.append((record.levelname, record.getMessage()))

    def naming(self, words):
        """Return the level and text of each line that holds the words.

        A DEBUG line is left out: one prints the whole configuration.
        """
        return [x for x in self.lines if words in x[1] and x[0] != "DEBUG"]


def launch(stand_in, tmp_path, environment, mapping):
    """Start a test's container under a ``docker.user_mapping``.

    Args:
        stand_in: The fixture that stands in for Docker.
        tmp_path: The folder the test's files are written in.
        environment: The type of the test's network environment.
        mapping: The setting's keys.

    Returns:
        The words of the container's ``docker run`` and the environment's records.
    """
    records = Records()
    if environment == "shadow_ns":
        loaded = stand_in.set_up_shadow(tmp_path, "picoquic-pair")
        env, daemon, module = loaded.env, stand_in.Docker(), None
        env.env_config_to_test.enable_background_monitoring = False
    else:
        loaded = stand_in.load_test(tmp_path, environment, "picoquic-pair")
        daemon, module = stand_in.LocalhostDocker(), localhost_single_container
        env = module.LocalhostSingleContainerEnvironment(
            LocalhostSingleContainerConfig(),
            str(loaded.out),
            "network_environment",
            environment,
            loaded.events,
        )
        env.initialize(
            loaded.test, str(loaded.out), loaded.events, loaded.setup["global_config"]
        )
    daemon.images.update(stand_in.service_images(loaded))
    loaded.setup["global_config"].docker.user_mapping = DockerUserMappingConfig(
        **mapping
    )
    level = env.logger.level
    env.logger.addHandler(records)
    env.logger.setLevel(logging.DEBUG)
    try:
        with stand_in.standing_in(daemon, module):
            if module:
                assert env.setup_environment(**loaded.setup)
            env.run()
    finally:
        env.logger.removeHandler(records)
        env.logger.setLevel(level)
    [words] = [words for words in daemon.commands if words[1] == "run"]
    return words, records


ENVIRONMENTS = pytest.mark.parametrize(
    "environment, tests",
    [("localhost_single_container", "Localhost"), ("shadow_ns", "Shadow")],
    ids=["localhost", "shadow"],
)


@ENVIRONMENTS
@pytest.mark.parametrize("mapping", NAMES_ANOTHER_USER)
def test_the_container_is_given_no_user_and_one_warning_says_so(
    stand_in, tmp_path, environment, tests, mapping
):
    """Both forms of the setting would hand docker a user."""
    words, records = launch(stand_in, tmp_path, environment, mapping)

    assert not [word for word in words if word.startswith(("--user", "-u"))]
    assert records.naming("user_mapping") == [
        (
            "WARNING",
            f"docker.user_mapping is set, but {tests} tests do not use it: the "
            "test's container runs as root",
        )
    ]
    [(level, text)] = records.naming("(user: ")
    assert level == "INFO" and text.endswith("(user: root)")


@ENVIRONMENTS
@pytest.mark.parametrize("mapping", NAMES_NO_OTHER_USER)
def test_a_setting_that_names_no_other_user_brings_no_warning(
    stand_in, tmp_path, environment, tests, mapping
):
    """The container runs as root, which is what 0:0 asks for too."""
    words, records = launch(stand_in, tmp_path, environment, mapping)

    assert not [word for word in words if word.startswith(("--user", "-u"))]
    assert records.naming("user_mapping") == []
    # The capture works: the start is told
    assert records.naming("(user: root)")


def test_the_setting_says_that_localhost_and_shadow_do_not_use_it():
    """The description is what the forms of the web interface show."""
    description = DockerConfig.model_fields["user_mapping"].description

    assert (
        "Localhost and Shadow tests do not use it: their container runs as root"
        in description
    )
    for name, field in DockerUserMappingConfig.model_fields.items():
        assert "No test uses" in field.description, name


@ENVIRONMENTS
def test_a_host_without_user_ids_says_only_that_it_names_root(
    stand_in, tmp_path, monkeypatch, environment, tests
):
    """The setting then names root, which the container runs as."""
    monkeypatch.delattr(os, "getuid")

    words, records = launch(stand_in, tmp_path, environment, {"run_as_host_user": True})

    assert not [word for word in words if word.startswith(("--user", "-u"))]
    assert records.naming("user_mapping") == []
    assert records.naming("host user ID") == [
        ("WARNING", "Cannot get host user ID, falling back to root")
    ]


@ENVIRONMENTS
def test_a_host_without_user_ids_ends_a_test_that_may_not_fall_back(
    stand_in, tmp_path, monkeypatch, environment, tests
):
    """As under Docker Compose."""
    monkeypatch.delattr(os, "getuid")
    mapping = {"run_as_host_user": True, "fallback_to_root": False}

    with pytest.raises(RuntimeError, match="fallback disabled"):
        launch(stand_in, tmp_path, environment, mapping)


class ShadowTeardown:
    """A Shadow test whose simulator wrote its data as root, and its hand-back."""

    def __init__(self, stand_in, tmp_path, monkeypatch):
        """Make the test on a daemon that also takes a hand-back."""
        self.shadow = stand_in.set_up_shadow(tmp_path, "picoquic-pair")
        self.daemon = stand_in.Docker(*stand_in.service_images(self.shadow))
        self.stand_in = stand_in
        self.results = self.shadow.out / "shadow-results"
        self.owner = 0
        self.handed = []
        self.answer = (0,)
        self.interrupts = 0
        self.removed = []
        self.monkeypatch = monkeypatch
        self.records = Records()
        run_container = self.daemon._docker_run

        def docker_run(words):
            if "--entrypoint" not in words:
                return run_container(words)
            there = self.daemon.container is not None
            self.handed.append((words, there, set(self.daemon.images)))
            if self.interrupts:
                self.interrupts -= 1
                raise KeyboardInterrupt
            if self.answer == (0,):
                self.owner = HOST_USER
            return self.answer

        self.daemon._docker_run = docker_run
        remove_container = self.daemon._docker_rm

        def docker_rm(words):
            if not words[-1].endswith("-hand-back"):
                return remove_container(words)
            self.removed.append((words[-1], len(self.handed)))
            return (0,)

        self.daemon._docker_rm = docker_rm

    def launch(self, monitored=False):
        """Start the test's container, whose data is root's from then on."""
        env = self.shadow.env
        env.env_config_to_test.enable_background_monitoring = monitored
        try:
            with self.stand_in.standing_in(self.daemon):
                env.run()
        finally:
            self._give_the_data_to_root()

    def _give_the_data_to_root(self):
        """Show the simulator's data as root's, until it is handed back."""
        assert (self.results / "shadow.data/hosts").is_dir()
        real_lstat = os.lstat

        def lstat(path, **kwargs):
            read = real_lstat(path, **kwargs)
            fields = list(read)
            inside = Path(path).is_relative_to(self.results / "shadow.data")
            fields[4] = self.owner if inside else HOST_USER
            return os.stat_result(fields)

        self.monkeypatch.setattr(os, "lstat", lstat)
        self.monkeypatch.setattr(os, "getuid", lambda: HOST_USER)

    def tear_down(self):
        """Tear the test down and keep what its logger is told."""
        logger = self.shadow.env.logger
        logger.addHandler(self.records)
        try:
            with self.stand_in.standing_in(self.daemon):
                self.shadow.env.teardown_environment()
        finally:
            logger.removeHandler(self.records)


@pytest.fixture
def teardown(stand_in, tmp_path, monkeypatch):
    """A Shadow test on a host where the simulator's data is root's."""
    started = ShadowTeardown(stand_in, tmp_path, monkeypatch)
    started.launch()
    return started


def test_the_simulators_data_is_handed_to_the_host_user(teardown):
    """Once the container is gone, by the image that is kept between tests."""
    simulator = teardown.daemon.built[0]

    teardown.tear_down()

    [(words, container_is_there, images)] = teardown.handed
    assert not container_is_there
    assert words[:-1] == [
        "--rm",
        "--pull",
        "never",
        "--name",
        "shadow_ns-hand-back",
        "--network",
        "none",
        "--user",
        "0:0",
        "-v",
        f"{teardown.results}:/hand-back/shadow-results",
        "--entrypoint",
        "/bin/bash",
        simulator,
        "-c",
    ]
    assert teardown.stand_in.tagged(simulator) in images
    assert words[-1] == (
        "owner=$(stat -c %u:%g /hand-back/shadow-results) && "
        'chown -R -h -P "$owner" /hand-back/*'
    )
    assert teardown.owner == HOST_USER
    assert teardown.records.naming("Could not hand") == []


def test_no_hand_back_runs_when_the_data_is_the_users(teardown):
    """As under Docker Desktop."""
    teardown.owner = HOST_USER

    teardown.tear_down()

    assert teardown.handed == []
    assert teardown.records.naming("Could not hand") == []


def test_a_failed_hand_back_of_the_simulators_data_is_one_warning(teardown):
    """The teardown goes on and is told as before."""
    teardown.answer = (125, "", "docker: No such image\n")

    teardown.tear_down()

    [(level, text)] = teardown.records.naming("Could not hand")
    assert level == "WARNING"
    assert text.endswith("docker: No such image")
    assert teardown.shadow.env.teardown_complete


def test_a_launch_that_failed_once_the_simulator_ran_is_handed_back_too(
    stand_in, tmp_path, monkeypatch
):
    """The simulator had written its data by then."""
    test = ShadowTeardown(stand_in, tmp_path, monkeypatch)
    no_monitor = Mock(side_effect=RuntimeError("no monitor"))
    monkeypatch.setattr(shadow_ns, "ShadowSimulationMonitor", no_monitor)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    with pytest.raises(RuntimeError, match="no monitor"):
        test.launch(monitored=True)
    test.tear_down()

    assert len(test.handed) == 1
    assert test.owner == HOST_USER


def test_a_hand_back_cut_by_ctrl_c_starts_over_without_its_container(teardown):
    """The interrupt ended docker's client: its container may still have the name."""
    teardown.interrupts = 1

    with pytest.raises(KeyboardInterrupt):
        teardown.tear_down()
    teardown.tear_down()

    assert len(teardown.handed) == 2
    # It went after the first hand-back and before the second
    assert teardown.removed == [("shadow_ns-hand-back", 1)]
    assert teardown.owner == HOST_USER
