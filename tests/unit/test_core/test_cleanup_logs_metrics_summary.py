"""Cleanup logs one summary line of the collected metrics after the export.

Right after "Metrics exported to", the real ``cleanup`` of a real
``ExperimentManager`` logs one INFO line from the collector's
``get_summary_stats()``: how many metrics, errors and test cases it holds, and
the timings' min, average and max. The collector's own ``experiment_start``
status and the ``total_execution_time`` timing and ``experiment_end`` status
that ``finalize()`` records first are counted too.
"""

import logging
import re

import pytest

from panther.core.metrics.enums import Phase
from panther.core.metrics.metrics_collector import MetricsCollector, MetricType

SUMMARY = re.compile(
    r"Metrics summary: (\d+) metrics, (\d+) errors, (\d+) test cases, "
    r"timing min/avg/max ([\d.]+)/([\d.]+)/([\d.]+) s"
)


class _Recorder(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.rows = []

    def emit(self, record):
        self.rows.append((record.levelname, record.getMessage()))


@pytest.fixture
def recorded(real_experiment_manager):
    """Attach a recording handler to the manager's own logger."""
    recorder = _Recorder()
    real_experiment_manager.logger.addHandler(recorder)
    yield recorder
    real_experiment_manager.logger.removeHandler(recorder)


def test_the_summary_line_follows_the_export(
    real_experiment_manager, recorded, tmp_path
):
    """Metrics, errors, test cases and the timings' min/avg/max are named."""
    collector = MetricsCollector(
        experiment_name="summary_case",
        output_dir=tmp_path / "collector",
        collection_interval=3600,
    )
    collector.record_metric(
        "build_duration", MetricType.TIMING, 2.0, phase=Phase.TEST_EXECUTION
    )
    collector.record_metric(
        "handshake_duration",
        MetricType.TIMING,
        4.0,
        phase=Phase.TEST_EXECUTION,
        test_case="quic_handshake",
    )
    collector.record_metric(
        "connect_error", MetricType.ERROR, "refused", test_case="quic_retry"
    )
    real_experiment_manager.metrics_collector = collector

    real_experiment_manager.cleanup()

    messages = [message for level, message in recorded.rows if level == "INFO"]
    exported = next(
        i
        for i, message in enumerate(messages)
        if message.startswith("Metrics exported")
    )
    line = SUMMARY.fullmatch(messages[exported + 1])
    assert line is not None, messages[exported + 1]
    # Three recorded here, the collector's own experiment_start, and finalize's
    # total_execution_time and experiment_end
    assert line.group(1, 2, 3) == ("6", "1", "2")
    low, average, high = (float(value) for value in line.group(4, 5, 6))
    # The third timing is the experiment's total time, well under a second here
    assert low < 1.0
    assert average == pytest.approx((2.0 + 4.0 + low) / 3, abs=0.001)
    assert high == 4.0
    assert real_experiment_manager.fast_fail_handler.error_count == 0
