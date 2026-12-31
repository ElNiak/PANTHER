"""Each test case run is timed when the experiment collects metrics.

``run_tests`` wraps every ``test_case.run()`` in the collector's
``timing_context("test_case_<name>")``, so the collector holds one
``test_case_<name>_duration`` timing per test, a failing one included, and the
exported ``summary.average_test_duration`` is their mean instead of 0. Without
a collector the tests run untimed.
"""

import json
import time
from types import SimpleNamespace

import pytest

from panther.core.metrics import MetricsExporter
from panther.core.metrics.enums import Phase
from panther.core.metrics.metrics_collector import MetricsCollector


class _Case:
    """A test case that takes a moment, then passes or raises."""

    def __init__(self, name, test_dir, error=None):
        self.test_config = SimpleNamespace(name=name)
        self.test_experiment_dir = test_dir
        self.error = error

    def run(self):
        time.sleep(0.05)
        if self.error is not None:
            raise self.error
        return True


@pytest.fixture
def manager(real_experiment_manager, tmp_path):
    """Return a real manager set to run one passing and one failing case."""
    real_experiment_manager.dry_run = False
    real_experiment_manager.test_cases = [
        _Case("passing", tmp_path / "passing"),
        _Case("failing", tmp_path / "failing", RuntimeError("run failed")),
    ]
    return real_experiment_manager


def test_each_run_records_its_duration_and_the_export_averages_them(manager, tmp_path):
    """Both runs are timed, and the exported average is their mean."""
    collector = MetricsCollector(
        experiment_name="timed",
        output_dir=tmp_path / "collector",
        collection_interval=3600,
    )
    manager.metrics_collector = collector

    assert manager.run_tests() is True

    timings = collector.timing_metrics
    assert set(name for name in timings if name.startswith("test_case_")) == {
        "test_case_passing_duration",
        "test_case_failing_duration",
    }
    assert all(timings[name] >= 0.05 for name in timings if name.startswith("test_"))
    recorded = [m for m in collector.metrics if m.name == "test_case_passing_duration"]
    assert len(recorded) == 1
    assert recorded[0].test_case == "passing"
    assert recorded[0].phase == Phase.TEST_EXECUTION

    out = tmp_path / "metrics.json"
    MetricsExporter(collector).export_to_json(out)
    summary = json.loads(out.read_text(encoding="utf-8"))["summary"]
    expected = (
        timings["test_case_passing_duration"] + timings["test_case_failing_duration"]
    ) / 2
    assert summary["average_test_duration"] == pytest.approx(expected)


def test_without_a_collector_the_runs_go_untimed(manager):
    """No collector, no timing: the runs still go through."""
    manager.metrics_collector = None

    assert manager.run_tests() is True
