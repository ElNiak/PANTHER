"""A failed assertion raises CriticalAssertionException, and run_tests counts it.

``TestExecutor.validate_assertions`` raises ``CriticalAssertionException`` (HIGH,
TEST_EXECUTION) when any assertion fails, carrying the assertion count as
``expected`` and the number that passed as ``actual``. ``ExperimentManager.run_tests``
handles it as a known test failure: the test is counted and recorded as failed,
and no "Unexpected error type" warning is logged.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import panther.core.test_cases.execution.test_executor as executor_module
from panther.core.exceptions.fast_fail import (
    CriticalAssertionException,
    ErrorCategory,
    ErrorSeverity,
)
from panther.core.experiment_manager import ExperimentManager

# "service_running" fails (its check is not implemented); an unknown type passes.
ONE_FAILS_OF_TWO = [
    {"type": "service_running", "service": "server"},
    {"type": "not_a_known_assertion"},
]


def _executor(assertions):
    """Build a TestExecutor over a stand-in test case holding these assertions."""
    test_case = SimpleNamespace(
        logger=MagicMock(),
        test_config=SimpleNamespace(name="assertion-test", assertions=assertions),
        emitter_registry=None,
        test_name="assertion-test",
    )
    return executor_module.TestExecutor(test_case)


class _AssertingCase:
    """A test case whose run validates its assertions through the real executor."""

    def __init__(self, tmp_path: Path, assertions):
        self.test_config = SimpleNamespace(name="assertion-test")
        self.test_experiment_dir = tmp_path
        self._executor = _executor(assertions)

    def run(self):
        self._executor.validate_assertions()
        return True


def _manager(test_cases):
    """Build an ExperimentManager with inert collaborators around run_tests."""
    manager = ExperimentManager.__new__(ExperimentManager)
    manager.dry_run = False
    manager.experiment_name = "assertion-experiment"
    manager.experiment_dir = test_cases[0].test_experiment_dir
    manager.test_cases = test_cases
    manager.logger = MagicMock()
    manager.metrics_collector = MagicMock()
    manager.experiment_emitter = MagicMock()
    manager.event_manager = MagicMock()
    manager.emitter_registry = MagicMock()
    manager.fast_fail_handler = MagicMock()
    manager._save_test_configuration = MagicMock()
    manager.global_config = SimpleNamespace(
        progress=SimpleNamespace(
            enable_progress_bar=False,
            redirect_logging=False,
            show_test_status=False,
            use_emojis=False,
        )
    )
    return manager


def test_a_failed_assertion_raises_critical_assertion_exception():
    with pytest.raises(CriticalAssertionException) as raised:
        _executor(ONE_FAILS_OF_TWO).validate_assertions()

    error = raised.value
    assert str(error) == "1 assertions failed out of 2"
    assert error.severity is ErrorSeverity.HIGH
    assert error.category is ErrorCategory.TEST_EXECUTION
    assert error.context == {
        "assertion_type": "service_running",
        "expected": "2",
        "actual": "1",
    }


def test_passing_assertions_raise_nothing():
    _executor([{"type": "not_a_known_assertion"}]).validate_assertions()


def test_run_tests_counts_a_failed_assertion_as_a_known_test_failure(tmp_path):
    case = _AssertingCase(tmp_path, ONE_FAILS_OF_TWO)
    manager = _manager([case])
    manager.record_failed_test = MagicMock()

    assert manager.run_tests() is False

    manager.record_failed_test.assert_called_once()
    recorded_case, recorded_error = manager.record_failed_test.call_args.args
    assert recorded_case is case
    assert isinstance(recorded_error, CriticalAssertionException)
    counters = [
        c.args[0] for c in manager.metrics_collector.increment_counter.mock_calls
    ]
    assert "test_cases_failed" in counters
    warnings = [str(c.args[0]) for c in manager.logger.warning.mock_calls]
    assert not [w for w in warnings if w.startswith("Unexpected error type")]
    failed_event = manager.emitter_registry.get_test_emitter.return_value.emit_failed
    assert failed_event.call_args.kwargs["error_type"] == "CriticalAssertionException"
    # HIGH, not critical: the experiment goes on, so fast-fail is not consulted
    manager.fast_fail_handler.handle_error.assert_not_called()
