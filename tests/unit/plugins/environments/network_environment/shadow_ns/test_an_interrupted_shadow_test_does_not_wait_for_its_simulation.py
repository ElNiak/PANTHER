"""A Shadow test's teardown does not wait for its simulation to end.

However the test ended, by Ctrl-C, by an error or by itself, the teardown
collects the results there are and removes the container. It never asks docker
to wait for the simulation: the test's own wait is over by then.

The test case and the Shadow environment are the real ones. The test case's
phases before the teardown are replaced, and so are every command and the
environment's own pause. One test launches the environment too, on the stand-in
Docker, so that its monitor runs when Ctrl-C comes.
"""

import subprocess
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.test_cases.execution import test_executor
from panther.core.test_cases.test_case_impl import TestCase
from panther.plugins.environments.network_environment.shadow_ns import shadow_ns
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    ShadowNSConfig,
)


class ShadowTest(TestCase):
    """A test case that has one environment, and phases that do nothing."""

    def __init__(self, environment, output_dir, stop):
        """Take the environment, and what ends the steps, if anything does."""
        self.logger = MagicMock()
        self.test_name = "0_shadow"
        self.test_config = SimpleNamespace(
            name="shadow", description="", steps=None, network_environment=None
        )
        self.test_experiment_dir = output_dir
        self.services = {}
        self.service_managers = []
        self.metrics_collector = None
        self.test_emitter = self.service_emitter = self.metrics_emitter = MagicMock()
        self.emitter_registry = MagicMock()
        self.environment_plugin_manager = [environment]
        self.execution_environment_plugins = []
        self.stop = stop

    def nothing(self):
        """Stand in for a phase."""

    setup_observers = teardown_observers = get_experiment_observer = nothing
    setup_services = prepare_services = setup_environment = nothing
    deploy_services = validate_assertions = teardown_services = nothing
    start_timer = stop_timer = emit_counter_metric = lambda self, *_a, **_k: 0.0
    _emit_timing_metric = start_timer

    def _run_tester_analysis(self):
        return True

    def execute_steps(self):
        """End the steps as the test says."""
        if self.stop is not None:
            raise self.stop


@pytest.fixture
def commands(monkeypatch):
    """Every command the environment runs, as its first two words."""
    ran = []

    def run(command, **_kwargs):
        ran.append(" ".join(command[:2]))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(shadow_ns, "time", SimpleNamespace(sleep=lambda _s: None))
    monkeypatch.setattr(
        shadow_ns.NetworkEnvironmentUtils, "cleanup_docker_resources", MagicMock()
    )
    return ran


def shadow_test(tmp_path, stop=None):
    """Return a test case whose Shadow container is running."""
    environment = shadow_ns.ShadowNsEnvironment(
        ShadowNSConfig(), str(tmp_path), "network_environment", "shadow_ns", MagicMock()
    )
    environment.initialize(None, tmp_path, MagicMock(), GlobalConfig())
    environment.services_managers = []
    return ShadowTest(environment, tmp_path, stop)


@pytest.mark.parametrize(
    "stop", [KeyboardInterrupt(), SystemExit(3)], ids=["ctrl-c", "exit"]
)
def test_an_interrupted_test_removes_its_container_without_waiting(
    tmp_path, commands, stop
):
    """No command asks for the simulation's end; the container goes."""
    case = shadow_test(tmp_path, stop)

    with pytest.raises(type(stop)) as raised:
        case.run()

    assert raised.value is stop
    assert "docker cp" in commands, "the results are still collected"
    assert "docker rm" in commands
    assert not {"docker ps", "docker wait"} & set(commands)
    assert case.teardown_failures == []


@pytest.mark.parametrize("error", [None, RuntimeError("boom")], ids=["passed", "error"])
def test_a_test_that_ends_by_itself_removes_its_container_without_waiting(
    tmp_path, commands, error
):
    """The teardown of a test that passed or failed does not wait either."""
    case = shadow_test(tmp_path, error)

    if error is None:
        assert case.run() is True
    else:
        with pytest.raises(RuntimeError, match="boom"):
            case.run()

    assert "docker cp" in commands, "the results are still collected"
    assert "docker rm" in commands
    assert not {"docker ps", "docker wait"} & set(commands)


def test_ctrl_c_in_the_wait_leaves_no_monitor_behind(stand_in, tmp_path, monkeypatch):
    """The monitor ends with the test, and the container goes with its outputs."""
    shadow = stand_in.set_up_shadow(tmp_path, "server")
    environment = shadow.env
    daemon = stand_in.Docker(*stand_in.service_images(shadow))
    daemon.files = {"pico_server/a.qlog": "server's"}
    case = ShadowTest(environment, shadow.out, None)
    watching = []

    def interrupt(_seconds):
        monitor = getattr(environment, "background_monitor", None)
        watching.append(monitor and monitor.monitor_thread)
        raise KeyboardInterrupt

    case.deploy_services = environment.run
    case.execute_steps = lambda: test_executor.TestExecutor(case)._check_early_exit(
        {"type": "wait", "duration": 300}, None
    )
    monkeypatch.setattr(
        test_executor, "time", SimpleNamespace(sleep=interrupt, time=time.time)
    )

    with stand_in.standing_in(daemon), pytest.raises(KeyboardInterrupt):
        case.run()

    (thread,) = watching
    assert thread is not None, "a monitor ran"
    assert not thread.is_alive()
    assert daemon.container is None
    assert "wait" not in daemon.verbs()
    assert (shadow.out / "logs/pico_server/a.qlog").read_text() == "server's"
    assert case.teardown_failures == []


def test_ctrl_c_in_the_collection_still_keeps_the_outputs(stand_in, tmp_path):
    """The teardown copies them when the collection had not."""
    shadow = stand_in.set_up_shadow(tmp_path, "server")
    environment = shadow.env
    daemon = stand_in.Docker(*stand_in.service_images(shadow))
    daemon.files = {"pico_server/a.qlog": "server's"}
    case = ShadowTest(environment, shadow.out, None)
    case.deploy_services = environment.run
    case._run_tester_analysis = environment.collect_outputs
    copy, asked = environment._copy_container_outputs_to_host, []

    def interrupted_once():
        asked.append("copy")
        if len(asked) == 1:
            raise KeyboardInterrupt
        copy()

    environment._copy_container_outputs_to_host = interrupted_once

    with stand_in.standing_in(daemon), pytest.raises(KeyboardInterrupt):
        case.run()

    assert daemon.container is None
    assert (shadow.out / "logs/pico_server/a.qlog").read_text() == "server's"
