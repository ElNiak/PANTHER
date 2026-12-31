"""With ``fast_fail.test_level`` on, a test's own fast-fail setting decides.

Each test case builds a ``FastFailHandler`` from the global configuration's
``fast_fail`` section and its own ``fast_fail_enabled``: under ``test_level`` a
test that sets ``fast_fail_enabled`` gets a handler with that setting, and a
test that does not gets the global one. When a test fails on one of the errors
that can stop a run (a Docker Compose, port, Ivy compile, resource or
certificate error), ``ExperimentManager.run_tests`` asks that test's handler
whether to go on under ``test_level``, and the experiment's own handler
otherwise. A run a test's handler stopped reads fast-fail triggered in its
report, even when the global ``fast_fail.enabled`` is off.
"""

import logging
from unittest.mock import MagicMock

import pytest
from omegaconf import OmegaConf

from panther.config.core.components.builders import GlobalConfigBuilder
from panther.config.core.models import experiment as experiment_models
from panther.core.exceptions import experiment_exceptions
from panther.core.exceptions.fast_fail import DockerComposeException, FastFailHandler
from panther.core.experiment_manager import ExperimentManager
from panther.core.reporting.status_collector import StatusCollector
from panther.core.test_cases.base import test_case_base

DEPLOY_ERROR = "compose up failed"


class _FailingDeploy(test_case_base.TestCaseBase):
    """A test case whose run fails the way a failed compose up does."""

    ran = False
    stdout = ""
    stderr = ""

    def run(self):
        """Note the run, then raise the error a failed compose up raises."""
        self.ran = True
        raise DockerComposeException(
            DEPLOY_ERROR, "docker compose up", 1, stdout=self.stdout, stderr=self.stderr
        )

    def deploy_services(self):
        """Deploy nothing."""

    def execute_steps(self):
        """Execute nothing."""

    def validate_assertions(self):
        """Validate nothing."""


def _global_config(enabled, test_level):
    """Return a global configuration with these fast-fail switches."""
    return GlobalConfigBuilder().build(
        {
            "fast_fail": {"enabled": enabled, "test_level": test_level},
            "logging": {"enable_colors": False},
            "progress": {"enable_progress_bar": False, "show_test_status": False},
        },
        resolve_env=False,
    )


@pytest.fixture
def build_cases(tmp_path):
    """Build failing test cases, closing their loggers' handlers afterwards.

    Each case names two loggers: its own, after the test name, which writes
    test.log, and ``ITestCase``'s ``<class name>.<test name>``.
    """
    built = []

    def build(global_config, settings, stderr=""):
        for index, setting in enumerate(settings):
            test_config = experiment_models.TestConfig(
                name=f"own_fast_fail_{index}",
                network_environment={"type": "docker_compose"},
                services={
                    "server": {
                        "name": "server",
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {"name": "quic", "role": "server"},
                    }
                },
                fast_fail_enabled=setting,
            )
            case = _FailingDeploy(test_config, global_config, None, tmp_path)
            case.stderr = stderr
            built.append(case)
        return list(built)

    yield build
    for case in built:
        class_logger = logging.getLogger(
            f"{type(case).__name__}.{case.test_config.name}"
        )
        for logger in (case.logger, class_logger):
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()


def _manager(tmp_path, global_config, test_cases):
    """Build an ExperimentManager with inert collaborators around run_tests."""
    manager = ExperimentManager.__new__(ExperimentManager)
    manager.dry_run = False
    manager.experiment_name = "own-fast-fail"
    manager.experiment_dir = tmp_path
    manager.test_cases = test_cases
    manager.global_config = global_config
    manager.logger = MagicMock()
    manager.metrics_collector = None
    manager.experiment_emitter = MagicMock()
    manager.event_manager = MagicMock()
    manager.emitter_registry = MagicMock()
    manager.fast_fail_handler = FastFailHandler(
        enabled=global_config.fast_fail.enabled, logger=MagicMock()
    )
    manager._save_test_configuration = MagicMock()
    return manager


def _finished_early_reasons(manager):
    """Return the reasons of the finished_early events the manager sent."""
    return [
        call.kwargs["reason"]
        for call in manager.experiment_emitter.emit_finished_early.call_args_list
    ]


def test_a_test_that_turns_fast_fail_off_lets_the_run_go_on(tmp_path, build_cases):
    """Global fast-fail on, both tests set it off: both run, none stops the run."""
    global_config = _global_config(enabled=True, test_level=True)
    first, second = build_cases(global_config, [False, False])
    manager = _manager(tmp_path, global_config, [first, second])

    assert manager.run_tests() is False

    assert first.ran and second.ran
    assert first.fast_fail_handler.error_count == 1
    assert manager.fast_fail_handler.error_count == 0
    assert _finished_early_reasons(manager) == []


def test_a_test_that_turns_fast_fail_on_stops_the_run(tmp_path, build_cases):
    """Global fast-fail off, both tests set it on: the first failure stops the run."""
    global_config = _global_config(enabled=False, test_level=True)
    first, second = build_cases(global_config, [True, True])
    manager = _manager(tmp_path, global_config, [first, second])

    with pytest.raises(experiment_exceptions.TestExecutionError, match=DEPLOY_ERROR):
        manager.run_tests()

    assert first.ran and not second.ran
    assert "Critical docker_runtime Failure" in _finished_early_reasons(manager)
    test_log = (first.test_experiment_dir / "test.log").read_text(encoding="utf-8")
    assert f"[DOCKER_RUNTIME] CRITICAL: {DEPLOY_ERROR}" in test_log


def test_a_test_with_no_setting_follows_the_global_switch(tmp_path, build_cases):
    """Under test_level, a test that sets nothing stops the run as fast-fail is on."""
    global_config = _global_config(enabled=True, test_level=True)
    first, second = build_cases(global_config, [None, None])
    manager = _manager(tmp_path, global_config, [first, second])

    with pytest.raises(experiment_exceptions.TestExecutionError, match=DEPLOY_ERROR):
        manager.run_tests()

    assert first.ran and not second.ran
    assert first.fast_fail_handler.enabled is True
    # The test's own handler decided, not the experiment's
    assert first.fast_fail_handler.error_count == 1
    assert manager.fast_fail_handler.error_count == 0


def test_without_test_level_the_experiments_handler_decides(tmp_path, build_cases):
    """With test_level off, a test's own setting is not read: fast-fail stops it."""
    global_config = _global_config(enabled=True, test_level=False)
    first, second = build_cases(global_config, [False, False])
    manager = _manager(tmp_path, global_config, [first, second])

    with pytest.raises(experiment_exceptions.TestExecutionError, match=DEPLOY_ERROR):
        manager.run_tests()

    assert first.ran and not second.ran
    assert manager.fast_fail_handler.error_count == 1
    assert first.fast_fail_handler.error_count == 0


def test_a_run_a_tests_own_setting_stopped_reads_fast_fail_triggered(
    tmp_path, build_cases
):
    """The report says fast-fail stopped the run, global fast-fail off."""
    global_config = _global_config(enabled=False, test_level=True)
    (first,) = build_cases(global_config, [True])
    manager = _manager(tmp_path, global_config, [first])
    (tmp_path / "experiment_config.yaml").write_text(
        "# Global Configuration\n" + OmegaConf.to_yaml(global_config.model_dump()),
        encoding="utf-8",
    )

    with pytest.raises(experiment_exceptions.TestExecutionError, match=DEPLOY_ERROR):
        manager.run_tests()

    fast_fail = (
        StatusCollector(tmp_path, fast_fail_handler=manager.fast_fail_handler)
        .collect_experiment_summary()
        .fast_fail
    )
    assert fast_fail.test_level is True
    assert fast_fail.triggered is True
    assert fast_fail.reason == f"Critical docker_runtime error: {DEPLOY_ERROR}"


def test_a_run_a_tests_own_setting_let_go_on_reads_not_triggered(tmp_path, build_cases):
    """Under test_level, a failure the run went on past is not recorded as its stop.

    The run records the error it stopped on only when a handler stops it, so
    a run that a test's own setting let go on reads not triggered.
    """
    global_config = _global_config(enabled=True, test_level=True)
    (first,) = build_cases(global_config, [False])
    manager = _manager(tmp_path, global_config, [first])
    (tmp_path / "experiment_config.yaml").write_text(
        "# Global Configuration\n" + OmegaConf.to_yaml(global_config.model_dump()),
        encoding="utf-8",
    )

    assert manager.run_tests() is False

    fast_fail = (
        StatusCollector(tmp_path, fast_fail_handler=manager.fast_fail_handler)
        .collect_experiment_summary()
        .fast_fail
    )
    assert fast_fail.test_level is True
    assert fast_fail.triggered is False


def test_compose_output_stays_out_of_test_log_and_the_line_stays(tmp_path, build_cases):
    """Under test_level, test.log keeps the fast-fail line without compose's output.

    The whole error context, compose's output included, goes to the experiment
    manager's log at DEBUG. A timeout word in compose's output therefore does
    not reach test.log, and the report reads the test's status and end time as
    it does for any failed test without an outcome record.
    """
    global_config = _global_config(enabled=True, test_level=True)
    (first,) = build_cases(
        global_config,
        [False],
        stderr="Container x  Creating\nError response from daemon: timed out\n",
    )
    first.stdout = "Container x  Created\n"
    manager = _manager(tmp_path, global_config, [first])

    assert manager.run_tests() is False

    test_log = (first.test_experiment_dir / "test.log").read_text(encoding="utf-8")
    assert f"[DOCKER_RUNTIME] CRITICAL: {DEPLOY_ERROR}" in test_log
    assert "Container x  Created" not in test_log
    assert "Error response from daemon" not in test_log
    assert "timed out" not in test_log
    debug_lines = [
        call.args[0] % call.args[1:] for call in manager.logger.debug.call_args_list
    ]
    assert any("Container x  Created" in line for line in debug_lines)
    assert any("Error response from daemon: timed out" in line for line in debug_lines)
    (result,) = (
        StatusCollector(tmp_path, fast_fail_handler=manager.fast_fail_handler)
        .collect_experiment_summary()
        .tests
    )
    assert result.status.value == "unknown"
    assert result.end_time is not None
    assert result.end_time >= result.start_time
