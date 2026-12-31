"""A test's published summary statistics carry percentiles and histograms.

The metrics observer feeds each sample of its system collector into the current
test's snapshots, and the summary it publishes then adds CPU and memory
percentiles (``p<N>``) and ten-bucket histograms, as
``observers.metrics.include_percentiles``, ``percentiles`` and
``include_histograms`` ask. The system sample is stubbed; everything else is
the real observer, its real lazily built ``MetricsCollector`` and the real
exporter that writes ``metrics.json``.
"""

import json
from datetime import datetime
from unittest.mock import patch

import pytest

from panther.core.metrics import MetricsExporter
from panther.core.observer.impl.metrics_observer import (
    MetricsObserver,
    SystemMetricsCollector,
)

SAMPLE = {
    "process_cpu_percent": 12.5,
    "system_cpu_percent": 30.0,
    "process_memory_mb": 256.0,
    "system_memory_percent": 40.0,
    "disk_read_bytes": 1,
    "disk_write_bytes": 2,
    "network_sent_bytes": 3,
    "network_recv_bytes": 4,
    "timestamp": "2000-01-01T00:00:00",
}


def _test_metrics(cpu_values, memory_values):
    """Build a test's metrics holding one snapshot per value pair."""
    from panther.core.observer.impl.metrics_observer import (
        MetricsSnapshot,
        TestCaseMetrics,
    )

    metrics = TestCaseMetrics(test_name="stats", start_time=datetime.now())
    for cpu, memory in zip(cpu_values, memory_values):
        metrics.snapshots.append(
            MetricsSnapshot(
                timestamp=datetime.now(),
                cpu_percent=cpu,
                memory_mb=memory,
                disk_io_read=0,
                disk_io_write=0,
                network_sent=0,
                network_recv=0,
            )
        )
    return metrics


def test_percentiles_and_histograms_follow_the_snapshots():
    """Known snapshots give the interpolated percentiles and the bucket counts."""
    metrics = _test_metrics([10.0, 20.0, 30.0, 40.0], [100.0, 200.0, 300.0, 400.0])

    stats = metrics.calculate_statistics(
        include_histograms=True, include_percentiles=True, percentiles=[25, 50, 75]
    )

    assert stats["cpu_stats"]["p25"] == 17.5
    assert stats["cpu_stats"]["p50"] == 25.0
    assert stats["cpu_stats"]["p75"] == 32.5
    assert stats["memory_stats"]["p50"] == 250.0
    expected_buckets = {f"bucket_{i}": 0 for i in range(10)}
    expected_buckets.update(
        {"bucket_0": 1, "bucket_3": 1, "bucket_6": 1, "bucket_9": 1}
    )
    assert stats["cpu_histogram"] == expected_buckets
    assert stats["memory_histogram"] == expected_buckets


def test_equal_values_fill_the_first_bucket():
    """When every value is the same, the histogram holds them all in bucket_0."""
    metrics = _test_metrics([5.0, 5.0, 5.0], [64.0, 64.0, 64.0])

    stats = metrics.calculate_statistics(include_histograms=True)

    assert stats["cpu_histogram"]["bucket_0"] == 3
    assert sum(stats["cpu_histogram"].values()) == 3


def test_the_percentile_list_names_exactly_the_keys():
    """A percentile list of 25 and 75 gives p25 and p75 and no other key."""
    metrics = _test_metrics([1.0, 2.0, 3.0], [1.0, 2.0, 3.0])

    stats = metrics.calculate_statistics(include_percentiles=True, percentiles=[25, 75])

    keys = {k for k in stats["cpu_stats"] if k.startswith("p")}
    assert keys == {"p25", "p75"}


def test_both_switches_off_add_nothing():
    """With both keys off, the statistics are the plain min/max/mean summary."""
    metrics = _test_metrics([1.0, 2.0], [3.0, 4.0])

    stats = metrics.calculate_statistics()

    assert "cpu_histogram" not in stats
    assert "memory_histogram" not in stats
    assert not [k for k in stats["cpu_stats"] if k.startswith("p")]


def test_a_test_start_publishes_the_statistics_into_metrics_json(tmp_path):
    """A test start after the publish interval puts the new keys in metrics.json."""
    from panther.core.events.test.events import TestExecutionStartedEvent

    with patch.object(SystemMetricsCollector, "collect", return_value=dict(SAMPLE)):
        observer = MetricsObserver(
            publish_metrics=True,
            collect_system_metrics=True,
            publish_interval=3600,
            log_level="WARNING",
            enable_real_time_monitoring=True,
            resource_collection_interval=3600,
            metric_collection_interval=3600,
            output_dir=str(tmp_path / "metrics"),
            include_histograms=True,
            include_percentiles=True,
            percentiles=[50, 90],
        )
        try:
            # The publish interval has passed when the test starts.
            observer.last_publish_time = 0
            observer.on_event(TestExecutionStartedEvent(test_id="t-summary"))
        finally:
            observer.stop_monitoring()

    exported = tmp_path / "export" / "metrics.json"
    assert MetricsExporter(observer.metrics_collector).export_to_json(exported)
    values = json.loads(exported.read_text(encoding="utf-8"))["raw_metrics"]["gauges"]
    assert values["summary.t-summary.cpu_stats.p50"] == 12.5
    assert values["summary.t-summary.cpu_stats.p90"] == 12.5
    assert values["summary.t-summary.memory_stats.p50"] == 256.0
    assert "summary.t-summary.cpu_stats.p95" not in values
    assert values["summary.t-summary.cpu_histogram.bucket_0"] >= 1
    assert "summary.t-summary.memory_histogram.bucket_9" in values


@pytest.mark.parametrize("outcome", ["completed", "failed"])
def test_a_finishing_test_publishes_its_own_summary(tmp_path, outcome):
    """A test publishes its own summary when it finishes, inside the interval.

    The periodic summary runs only at a test's start or end once the publish
    interval has passed, after the finishing test is cleared. So the test's own
    statistics, tagged with its name, must be published as it finishes.
    """
    from panther.core.events.test.events import (
        TestCompletedEvent,
        TestExecutionStartedEvent,
        TestFailedEvent,
    )

    with patch.object(SystemMetricsCollector, "collect", return_value=dict(SAMPLE)):
        observer = MetricsObserver(
            publish_metrics=True,
            collect_system_metrics=True,
            publish_interval=3600,
            log_level="WARNING",
            enable_real_time_monitoring=True,
            resource_collection_interval=3600,
            metric_collection_interval=3600,
            output_dir=str(tmp_path / "metrics"),
            include_histograms=True,
            include_percentiles=True,
            percentiles=[50],
        )
        try:
            observer.on_event(TestExecutionStartedEvent(test_id="t-finish"))
            if outcome == "completed":
                finished = TestCompletedEvent(test_id="t-finish", test_name="t-finish")
            else:
                finished = TestFailedEvent(
                    test_id="t-finish", test_name="t-finish", error_message="boom"
                )
            observer.on_event(finished)
        finally:
            observer.stop_monitoring()

    gauges = [
        metric
        for metric in observer.metrics_collector.get_metrics()
        if metric.name.startswith("summary.")
    ]
    assert {metric.test_case for metric in gauges} == {"t-finish"}
    names = {metric.name for metric in gauges}
    assert "summary.t-finish.cpu_stats.p50" in names
    assert "summary.t-finish.memory_stats.p50" in names
    assert "summary.t-finish.cpu_histogram.bucket_0" in names
    assert "summary.t-finish.snapshot_count" in names


def test_each_test_keeps_its_own_summary_in_metrics_json(tmp_path):
    """Two tests in one experiment each leave their own summary in metrics.json.

    The exported gauge map keeps only the latest value per name, so each summary
    gauge's name carries its test's name.
    """
    from panther.core.events.test.events import (
        TestCompletedEvent,
        TestExecutionStartedEvent,
    )

    with patch.object(SystemMetricsCollector, "collect", return_value=dict(SAMPLE)):
        observer = MetricsObserver(
            publish_metrics=True,
            collect_system_metrics=True,
            publish_interval=3600,
            log_level="WARNING",
            enable_real_time_monitoring=True,
            resource_collection_interval=3600,
            metric_collection_interval=3600,
            output_dir=str(tmp_path / "metrics"),
            include_histograms=True,
            include_percentiles=True,
            percentiles=[50],
        )
        try:
            for test in ("alpha", "beta"):
                observer.on_event(TestExecutionStartedEvent(test_id=test))
                observer.on_event(TestCompletedEvent(test_id=test, test_name=test))
        finally:
            observer.stop_monitoring()

    exported = tmp_path / "export" / "metrics.json"
    assert MetricsExporter(observer.metrics_collector).export_to_json(exported)
    values = json.loads(exported.read_text(encoding="utf-8"))["raw_metrics"]["gauges"]
    for test in ("alpha", "beta"):
        assert values[f"summary.{test}.cpu_stats.p50"] == 12.5
        assert values[f"summary.{test}.memory_stats.p50"] == 256.0
        assert f"summary.{test}.cpu_histogram.bucket_0" in values
        assert values[f"summary.{test}.snapshot_count"] >= 1


def test_the_metrics_config_keys_reach_the_observer(tmp_path):
    """The three observers.metrics keys reach the observer create_metrics builds."""
    from panther.config.core.models.global_config import GlobalConfig
    from panther.core.observer.factory import create_metrics, get_observer_factory

    get_observer_factory()
    config = GlobalConfig()
    config.observers.metrics.include_histograms = False
    config.observers.metrics.include_percentiles = True
    config.observers.metrics.percentiles = [25, 75]

    observer = create_metrics(
        global_config=config,
        output_dir=str(tmp_path / "metrics"),
        publish_metrics=False,
        collect_system_metrics=False,
        enable_real_time_monitoring=False,
    )

    assert observer.include_histograms is False
    assert observer.include_percentiles is True
    assert observer.percentiles == [25, 75]
