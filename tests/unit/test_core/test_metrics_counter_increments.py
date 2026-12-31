"""run_tests increments the experiment and test-case counters at each outcome.

Each test reads the exact list of counters a run increments, so a counter
missing, doubled or extra fails it. A test that raises a type no typed handler
lists is a failed test too: its counters and its ``Failed:`` status line come
before its failed event, as for a typed failure.
"""

from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from panther.core.metrics.metrics_collector import MetricsCollector

NO_TEST = ["experiments_total", "experiments_successful"]
ONE_PASSED = [
    "experiments_total",
    "test_cases_total",
    "test_cases_successful",
    "experiments_successful",
]
ONE_FAILED = [
    "experiments_total",
    "test_cases_total",
    "test_cases_failed",
    "experiments_failed",
]


@pytest.fixture
def mock_collector():
    """Create a mock MetricsCollector with increment_counter tracking."""
    collector = MagicMock(spec=MetricsCollector)
    return collector


def _make_manager(mock_collector, test_cases=None):
    """Create a minimally mocked ExperimentManager for run_tests()."""
    from panther.core.experiment_manager import ExperimentManager

    with patch.object(ExperimentManager, "__init__", lambda self, **kw: None):
        mgr = ExperimentManager.__new__(ExperimentManager)

    mgr.metrics_collector = mock_collector
    mgr.experiment_name = "test_exp"
    # No log file is written there
    mgr.experiment_dir = Path("no-such-folder")
    mgr.dry_run = False
    mgr.test_cases = test_cases or []
    mgr.logger = MagicMock()
    mgr.experiment_emitter = MagicMock()
    mgr.event_manager = MagicMock()
    mgr.fast_fail_handler = MagicMock()
    mgr.emitter_registry = MagicMock()
    mgr._save_test_configuration = MagicMock()

    # global_config stub with all required attributes
    gc = MagicMock()
    gc.progress.show_test_status = False
    gc.progress.use_emojis = False
    gc.progress.enable_progress_bar = False
    mgr.global_config = gc

    return mgr


def _counter_name(args, kwargs):
    """Return the counter name of one increment_counter call."""
    return args[0] if args else kwargs.get("name")


def _get_counter_names(mock_collector):
    """Extract all counter names from increment_counter calls."""
    return [
        _counter_name(args, kwargs)
        for args, kwargs in mock_collector.increment_counter.call_args_list
    ]


class TestExperimentManagerCounterIncrements:
    """Verify that run_tests() calls increment_counter at lifecycle points."""

    def test_experiments_total_incremented_on_start(self, mock_collector):
        mgr = _make_manager(mock_collector)
        mgr.run_tests()
        assert _get_counter_names(mock_collector)[0] == "experiments_total"

    def test_experiments_successful_when_no_failures(self, mock_collector):
        mgr = _make_manager(mock_collector)
        mgr.run_tests()
        assert _get_counter_names(mock_collector) == NO_TEST

    def test_experiments_failed_when_test_fails(self, mock_collector):
        tc = MagicMock()
        tc.test_config.name = "fail_test"
        tc.run.return_value = False
        mgr = _make_manager(mock_collector, test_cases=[tc])

        mgr.run_tests()

        assert _get_counter_names(mock_collector)[-1] == "experiments_failed"

    def test_test_cases_counters_on_success(self, mock_collector):
        tc = MagicMock()
        tc.test_config.name = "pass_test"
        tc.run.return_value = True
        mgr = _make_manager(mock_collector, test_cases=[tc])

        mgr.run_tests()

        assert _get_counter_names(mock_collector) == ONE_PASSED

    def test_test_cases_counters_on_failure(self, mock_collector):
        tc = MagicMock()
        tc.test_config.name = "fail_test"
        tc.run.return_value = False
        mgr = _make_manager(mock_collector, test_cases=[tc])

        mgr.run_tests()

        assert _get_counter_names(mock_collector) == ONE_FAILED

    def test_exception_test_counts_as_failure(self, mock_collector):
        tc = MagicMock()
        tc.test_config.name = "error_test"
        tc.run.side_effect = RuntimeError("boom")
        mgr = _make_manager(mock_collector, test_cases=[tc])

        mgr.run_tests()

        assert _get_counter_names(mock_collector) == ONE_FAILED

    def test_unlisted_exception_test_counts_as_failure(self, mock_collector):
        """A test raising a type no typed handler lists is still a failed test."""
        tc = MagicMock()
        tc.test_config.name = "error_test"
        tc.run.side_effect = KeyError("missing")
        mgr = _make_manager(mock_collector, test_cases=[tc])
        mgr.global_config.progress.show_test_status = True
        emitter = mgr.emitter_registry.get_test_emitter.return_value
        order = []
        mock_collector.increment_counter.side_effect = lambda *a, **k: order.append(
            ("counter", _counter_name(a, k))
        )
        mgr.logger.info.side_effect = lambda message, *a, **k: order.append(
            ("info", message)
        )
        emitter.emit_failed.side_effect = lambda **k: order.append(
            ("failed event", k.get("error_type"))
        )

        assert mgr.run_tests() is False

        assert _get_counter_names(mock_collector) == ONE_FAILED
        status = "Failed: error_test - 'missing'"
        assert call(status) in mgr.logger.info.call_args_list
        # The counters and the status line come before the failed event
        assert (
            order.index(("counter", "test_cases_failed"))
            < order.index(("info", status))
            < order.index(("failed event", "KeyError"))
        )
        assert emitter.emit_failed.call_count == 1
        mgr.logger.warning.assert_any_call(
            "Unexpected error type %s caught. Consider adding specific handling.",
            "KeyError",
        )


@pytest.mark.parametrize(
    ("error_text", "shown"),
    [
        pytest.param("short", "short", id="short"),
        pytest.param("x" * 50, "x" * 50, id="fifty characters"),
        pytest.param("x" * 51, "x" * 50 + "...", id="fifty-one characters"),
    ],
)
def test_a_failed_tests_status_line_marks_only_a_cut_error_text(
    mock_collector, error_text, shown
):
    mgr = _make_manager(mock_collector)
    mgr.global_config.progress.show_test_status = True
    tc = MagicMock()
    tc.test_config.name = "error_test"

    mgr.record_failed_test(tc, RuntimeError(error_text))

    mgr.logger.info.assert_called_once_with(f"Failed: error_test - {shown}")


@pytest.mark.parametrize(
    "status_error",
    [
        pytest.param(KeyError("status"), id="an unlisted error"),
        pytest.param(RuntimeError("status"), id="a listed error"),
    ],
)
def test_a_test_whose_status_line_fails_is_counted_once(mock_collector, status_error):
    tc = MagicMock()
    tc.test_config.name = "pass_test"
    tc.run.return_value = True
    mgr = _make_manager(mock_collector, test_cases=[tc])
    mgr.global_config.progress.show_test_status = True

    def info(message, *args, **kwargs):
        if str(message).startswith("Completed:"):
            raise status_error

    mgr.logger.info.side_effect = info

    mgr.run_tests()

    assert _get_counter_names(mock_collector) == ONE_PASSED
    assert (mgr.passed_test_count, mgr.failed_test_count) == (1, 0)


class UnprintableError(Exception):
    """An error whose text cannot be built."""

    def __str__(self):
        """Raise instead of returning the error's text."""
        raise ValueError("no text")


def test_a_test_error_whose_text_cannot_be_printed_lets_the_next_test_run(
    mock_collector,
):
    broken = MagicMock()
    broken.test_config.name = "broken_test"
    broken.run.side_effect = UnprintableError()
    passing = MagicMock()
    passing.test_config.name = "pass_test"
    passing.run.return_value = True
    mgr = _make_manager(mock_collector, test_cases=[broken, passing])
    mgr.global_config.progress.show_test_status = True
    emitter = mgr.emitter_registry.get_test_emitter.return_value

    mgr.run_tests()

    passing.run.assert_called_once()
    assert (mgr.passed_test_count, mgr.failed_test_count) == (1, 1)
    assert _get_counter_names(mock_collector) == [
        "experiments_total",
        "test_cases_total",
        "test_cases_failed",
        "test_cases_total",
        "test_cases_successful",
        "experiments_failed",
    ]
    text = "UnprintableError (message cannot be printed)"
    assert call(f"Failed: broken_test - {text}") in mgr.logger.info.call_args_list
    assert emitter.emit_failed.call_args.kwargs["error_message"] == text
