"""Enhanced Metrics Observer Module.

This module provides a comprehensive observer implementation that connects the metrics
collection system with the event system, allowing metrics to be published as events
and events to be recorded as metrics. Enhanced with advanced analytics, resource
monitoring, and comprehensive test case metrics.
"""

import logging
import math
import threading
import time
from abc import ABC, abstractmethod
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from statistics import mean, median, stdev
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

try:
    import psutil

    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False
    psutil = None

from panther.core.events.metrics.events import (
    CounterMetricEvent,
    MetricCollectedEvent,
    MetricsSummaryEvent,
    ResourceMetricEvent,
    TimingMetricEvent,
)
from panther.core.events.step.events import (
    StepExecutionCompletedEvent,
    StepExecutionFailedEvent,
    StepExecutionStartedEvent,
    StepSkippedEvent,
)
from panther.core.events.test.events import (
    TestCompletedEvent,
    TestExecutionStartedEvent,
    TestFailedEvent,
)
from panther.core.metrics.enums import MetricType, Phase
from panther.core.observer.base.typed_observer_interface import ITypedObserver

if PSUTIL_AVAILABLE:
    from panther.core.metrics.resource_monitor import ResourceMonitor
else:
    ResourceMonitor = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from panther.core.metrics.metrics_collector import MetricsCollector

DEFAULT_PERCENTILES = (50, 90, 95, 99)
HISTOGRAM_BUCKETS = 10


def _percentile(values: List[float], percentile: float) -> float:
    """Return a percentile of values, interpolating linearly between ranks."""
    ordered = sorted(values)
    rank = (len(ordered) - 1) * percentile / 100
    lower = math.floor(rank)
    upper = math.ceil(rank)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (rank - lower)


def _histogram(values: List[float]) -> Dict[str, int]:
    """Count values into equal-width buckets spanning their min to max."""
    low = min(values)
    width = (max(values) - low) / HISTOGRAM_BUCKETS
    counts = [0] * HISTOGRAM_BUCKETS
    for value in values:
        index = int((value - low) / width) if width else 0
        counts[min(index, HISTOGRAM_BUCKETS - 1)] += 1
    return {f"bucket_{i}": count for i, count in enumerate(counts)}


@dataclass
class MetricsSnapshot:
    """Snapshot of metrics at a specific point in time."""

    timestamp: datetime
    cpu_percent: float
    memory_mb: float
    disk_io_read: int
    disk_io_write: int
    network_sent: int
    network_recv: int
    custom_metrics: Dict[str, Any] = field(default_factory=dict)


@dataclass
class TestCaseMetrics:
    """Comprehensive metrics for a test case."""

    test_name: str
    start_time: datetime
    end_time: Optional[datetime] = None
    duration_seconds: Optional[float] = None

    # Resource metrics
    peak_cpu_percent: float = 0.0
    avg_cpu_percent: float = 0.0
    peak_memory_mb: float = 0.0
    avg_memory_mb: float = 0.0
    total_disk_read: int = 0
    total_disk_write: int = 0
    total_network_sent: int = 0
    total_network_recv: int = 0

    # Performance metrics
    steps_executed: int = 0
    steps_passed: int = 0
    steps_failed: int = 0
    steps_skipped: int = 0

    # Error metrics
    errors_count: int = 0
    warnings_count: int = 0
    critical_errors: int = 0

    custom_metrics: Dict[str, Any] = field(default_factory=dict)

    # Detailed snapshots
    snapshots: List[MetricsSnapshot] = field(default_factory=list)

    def calculate_statistics(
        self,
        include_histograms: bool = False,
        include_percentiles: bool = False,
        percentiles: Optional[List[float]] = None,
    ) -> Dict[str, Any]:
        """Calculate statistical metrics from snapshots.

        Args:
            include_histograms: Add ``cpu_histogram`` and ``memory_histogram``:
                the counts of ten equal-width buckets, ``bucket_0`` to
                ``bucket_9``, spanning the values' min to max (every value lands
                in ``bucket_0`` when all are equal).
            include_percentiles: Add a ``p<N>`` key to ``cpu_stats`` and
                ``memory_stats`` for each percentile.
            percentiles: The percentiles to add, each from 0 to 100; defaults
                to 50, 90, 95 and 99.

        Returns:
            The statistics, or an empty dict when there are no snapshots.
        """
        if not self.snapshots:
            return {}

        cpu_values = [s.cpu_percent for s in self.snapshots]
        memory_values = [s.memory_mb for s in self.snapshots]

        stats = {
            "cpu_stats": {
                "min": min(cpu_values),
                "max": max(cpu_values),
                "mean": mean(cpu_values),
                "median": median(cpu_values),
                "std_dev": stdev(cpu_values) if len(cpu_values) > 1 else 0.0,
            },
            "memory_stats": {
                "min": min(memory_values),
                "max": max(memory_values),
                "mean": mean(memory_values),
                "median": median(memory_values),
                "std_dev": stdev(memory_values) if len(memory_values) > 1 else 0.0,
            },
            "snapshot_count": len(self.snapshots),
            "success_rate": (
                (self.steps_passed / self.steps_executed * 100)
                if self.steps_executed > 0
                else 0.0
            ),
            "error_rate": (
                (self.errors_count / self.steps_executed * 100)
                if self.steps_executed > 0
                else 0.0
            ),
        }

        if include_percentiles:
            for percentile in (
                DEFAULT_PERCENTILES if percentiles is None else percentiles
            ):
                key = f"p{percentile:g}"
                stats["cpu_stats"][key] = _percentile(cpu_values, percentile)
                stats["memory_stats"][key] = _percentile(memory_values, percentile)

        if include_histograms:
            stats["cpu_histogram"] = _histogram(cpu_values)
            stats["memory_histogram"] = _histogram(memory_values)

        return stats


class IMetricsCollector(ABC):
    """Interface for metrics collectors."""

    @abstractmethod
    def collect(self) -> Dict[str, Any]:
        """Collect metrics."""
        pass

    @abstractmethod
    def get_name(self) -> str:
        """Get collector name."""
        pass


class SystemMetricsCollector(IMetricsCollector):
    """Collects system resource metrics."""

    def __init__(self):
        """Initialize system metrics collector."""
        if PSUTIL_AVAILABLE:
            try:
                self.process = psutil.Process()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                self.process = None
        else:
            self.process = None

    def collect(self) -> Dict[str, Any]:
        """Collect system metrics."""
        if not PSUTIL_AVAILABLE or not self.process:
            return {}

        try:
            # CPU metrics
            cpu_percent = self.process.cpu_percent()
            system_cpu = psutil.cpu_percent(interval=0.1)

            # Memory metrics
            memory_info = self.process.memory_info()
            system_memory = psutil.virtual_memory()

            # Disk I/O
            try:
                disk_io = psutil.disk_io_counters()
                disk_read = disk_io.read_bytes if disk_io else 0
                disk_write = disk_io.write_bytes if disk_io else 0
            except (AttributeError, OSError):
                disk_read = disk_write = 0

            # Network I/O
            try:
                network_io = psutil.net_io_counters()
                network_sent = network_io.bytes_sent if network_io else 0
                network_recv = network_io.bytes_recv if network_io else 0
            except (AttributeError, OSError):
                network_sent = network_recv = 0

            return {
                "process_cpu_percent": cpu_percent,
                "system_cpu_percent": system_cpu,
                "process_memory_mb": memory_info.rss / 1024 / 1024,
                "system_memory_percent": system_memory.percent,
                "disk_read_bytes": disk_read,
                "disk_write_bytes": disk_write,
                "network_sent_bytes": network_sent,
                "network_recv_bytes": network_recv,
                "timestamp": datetime.now().isoformat(),
            }

        except Exception as e:
            logging.error("Error collecting system metrics: %s", str(e))
            return {}

    def get_name(self) -> str:
        """Get collector name."""
        return "system"


class TestMetricsCollector(IMetricsCollector):
    """Collects test-specific metrics."""

    def __init__(self):
        """Initialize test metrics collector."""
        self.test_counts = defaultdict(int)
        self.test_durations = defaultdict(list)

    def collect(self) -> Dict[str, Any]:
        """Collect test metrics."""
        total_tests = sum(self.test_counts.values())
        avg_durations = {}

        # A copy: another thread may record the first test of a new outcome
        # while this reads
        for test_type, durations in list(self.test_durations.items()):
            if durations:
                avg_durations[f"{test_type}_avg_duration"] = mean(durations)
                avg_durations[f"{test_type}_max_duration"] = max(durations)
                avg_durations[f"{test_type}_min_duration"] = min(durations)

        return {
            "total_tests": total_tests,
            "test_counts": dict(self.test_counts),
            "avg_durations": avg_durations,
            "timestamp": datetime.now().isoformat(),
        }

    def get_name(self) -> str:
        """Get collector name."""
        return "test"

    def record_test(self, test_type: str, duration: float = None):
        """Record a test execution."""
        self.test_counts[test_type] += 1
        if duration is not None:
            self.test_durations[test_type].append(duration)


class MetricsAggregator:
    """Aggregates and analyzes metrics over time."""

    def __init__(self, window_size: int = 100):
        """Initialize metrics aggregator.

        Args:
            window_size: Maximum number of metrics to keep in memory
        """
        self.window_size = window_size
        self.metrics_history = deque(maxlen=window_size)
        self.event_types = ["test", "environment", "service"]

    def add_metrics(self, metrics: Dict[str, Any]):
        """Add metrics to the aggregator."""
        timestamped_metrics = {"timestamp": datetime.now(), "data": metrics}
        self.metrics_history.append(timestamped_metrics)

    def get_trend_analysis(self, metric_name: str) -> Dict[str, Any]:
        """Analyze trends for a specific metric.

        Args:
            metric_name: A ``collector.metric`` path, such as
                ``system.process_cpu_percent``, or a top-level key.

        Returns:
            The metric's count, mean, median, spread, latest value and trend
            (``increasing``, ``decreasing`` or ``flat``, last value against
            first), or an empty dict when no entry holds the metric.
        """
        collector, _, name = metric_name.partition(".")
        values = []
        timestamps = []

        # A copy: another thread's collection may append while this reads
        for entry in list(self.metrics_history):
            data = entry["data"].get(collector, {}) if name else entry["data"]
            key = name or collector
            if isinstance(data, dict) and key in data:
                values.append(data[key])
                timestamps.append(entry["timestamp"])

        if not values:
            return {}

        return {
            "metric_name": metric_name,
            "count": len(values),
            "mean": mean(values),
            "median": median(values),
            "std_dev": stdev(values) if len(values) > 1 else 0.0,
            "min": min(values),
            "max": max(values),
            "latest": values[-1],
            "trend": (
                "increasing"
                if values[-1] > values[0]
                else "decreasing" if values[-1] < values[0] else "flat"
            ),
        }


class MetricsObserver(ITypedObserver):
    """Metrics observer with real-time monitoring and analytics.

    Integrates with PANTHER's event architecture to provide real-time
    performance monitoring, resource tracking, and statistical analysis
    during test execution.

    Collects:
        - Process and system CPU/memory utilization
        - Disk and network I/O operations
        - Test step execution statistics
        - Custom application-specific metrics

    Responds automatically to test lifecycle events, creating metrics
    profiles for each test execution with low overhead through intelligent
    batching and lazy file creation.
    """

    def __init__(
        self,
        publish_metrics: bool = True,
        collect_system_metrics: bool = True,
        publish_interval: int = 30,
        log_level: str = "INFO",
        enable_real_time_monitoring: bool = False,
        resource_collection_interval: int = 10,
        metric_collection_interval: int = 10,
        output_dir: str = None,
        metrics_collector: Optional["MetricsCollector"] = None,
        include_histograms: bool = True,
        include_percentiles: bool = True,
        percentiles: Optional[List[float]] = None,
    ):
        """Initialize the enhanced metrics observer.

        Args:
            publish_metrics: Whether to publish metrics as events
            collect_system_metrics: Whether to collect system resource metrics
            publish_interval: Interval for publishing summary metrics (seconds)
            log_level: Log level for this observer
            enable_real_time_monitoring: Enable real-time resource monitoring
            resource_collection_interval: Interval for resource collection in seconds
            metric_collection_interval: Interval for metric collection in
                seconds, greater than 0
            output_dir: Output directory for metrics and logs
            metrics_collector: Optional pre-configured MetricsCollector instance
            include_histograms: Add CPU and memory histograms to each test's
                published summary statistics
            include_percentiles: Add CPU and memory percentiles to each test's
                published summary statistics
            percentiles: The percentiles to publish (default 50, 90, 95, 99)

        Raises:
            ValueError: If metric_collection_interval is zero or less, None,
                text or NaN.
        """
        # Each collection timer starts the next: without a pause between them,
        # threads would start one after another until monitoring stops. NaN
        # compares false with every number, so it is not above 0 either
        if (
            metric_collection_interval is None
            or isinstance(metric_collection_interval, str)
            or not metric_collection_interval > 0
        ):
            raise ValueError(
                "metric_collection_interval must be greater than 0 seconds, "
                f"got {metric_collection_interval!r}"
            )

        self.publish_metrics = publish_metrics
        self.collect_system_metrics = collect_system_metrics
        self.publish_interval = publish_interval
        self.enable_real_time_monitoring = enable_real_time_monitoring
        self.resource_collection_interval = resource_collection_interval
        self.metric_collection_interval = metric_collection_interval
        self.include_histograms = include_histograms
        self.include_percentiles = include_percentiles
        self.percentiles = list(
            DEFAULT_PERCENTILES if percentiles is None else percentiles
        )

        self.log_level = log_level

        # Initialize metrics collector with default values or use provided one
        # Will be properly configured when connected to a test case if not provided
        super().__init__()
        self.experiment_name = "default_experiment"
        self.output_dir = Path(output_dir) if output_dir else Path("./outputs")
        self.metrics_collector = (
            metrics_collector  # Use provided collector if available
        )

        self.logger = self._setup_logging(
            logger_name="MetricsObserver",
            log_level=self.log_level,
            enable_colors=True,
            output_file=self.output_dir / "metrics_observer.log",
            structured_output=False,
        )

        # Initialize specialized collectors
        self.collectors: List[IMetricsCollector] = []
        if collect_system_metrics and PSUTIL_AVAILABLE:
            self.collectors.append(SystemMetricsCollector())
        self.collectors.append(TestMetricsCollector())

        # Initialize resource monitor if metrics collector is provided
        self.resource_monitor = None
        if metrics_collector and collect_system_metrics:
            self.initialize_resource_monitor()

        # Initialize aggregator
        self.aggregator = MetricsAggregator()

        # Test metrics tracking
        self.current_test_metrics: Optional[TestCaseMetrics] = None
        self.completed_test_metrics: List[TestCaseMetrics] = []

        # Real-time monitoring. The lock is held while a collection timer is
        # scheduled, while a start launches its threads and while monitoring
        # is switched off and every sampler told to end, so no timer starts
        # after stop_monitoring has cancelled the current one, no thread after
        # it has stopped them, and it stops none of a later start's. It is
        # taken before a sampler's own lock, never after it, and no thread is
        # waited for under it.
        # Each start makes a stop event of its own, which that start's loop,
        # timers and collections read, so a collection that outlives a stop
        # stays stopped when monitoring starts again
        self.monitoring_active = False
        self._monitoring_stopped = threading.Event()
        self._monitoring_stopped.set()
        self.last_publish_time = time.time()
        self.collection_timer = None
        self._monitoring_lock = threading.RLock()

        # Circuit breaker for lazy MetricsCollector creation
        self._collector_creation_failed = False

        self.logger.info(
            "MetricsObserver initialized with publish_interval=%d seconds",
            self.publish_interval,
        )

        # Start real-time monitoring if enabled
        if self.enable_real_time_monitoring:
            self.start_monitoring()

    # Override typed event handlers

    def on_test_execution_started(self, event: TestExecutionStartedEvent) -> bool:
        """Handle test started event."""
        # Start tracking a new test
        test_name = getattr(
            event, "test_name", getattr(event, "test_id", event.entity_id)
        )
        self.logger.info("Starting metrics collection for test: %s", test_name)

        # Initialize or update the metrics collector with test information
        output_dir = getattr(event, "output_dir", self.output_dir)
        if isinstance(output_dir, str):
            output_dir = Path(output_dir)

        # Create metrics collector if it doesn't exist
        if not self.metrics_collector:
            experiment_name = getattr(event, "experiment_name", self.experiment_name)
            # Lazy import to avoid circular dependency
            from panther.core.metrics.metrics_collector import MetricsCollector

            self.metrics_collector = MetricsCollector(
                experiment_name, output_dir, self.metric_collection_interval
            )

        self.current_test_metrics = TestCaseMetrics(
            test_name=test_name, start_time=datetime.now()
        )

        # Check if it's time to publish summary
        self._check_publish_interval()
        return True

    def on_test_completed(self, event: TestCompletedEvent) -> bool:
        """Handle test completed event."""
        self._finish_current_test("completed")
        self._check_publish_interval()
        return True

    def _finish_current_test(self, outcome: str) -> None:
        """Finalize the current test's metrics and count it under ``outcome``.

        Args:
            outcome: The test collector's count to add the test to
                (``completed`` or ``failed``).
        """
        # Finalize the current test metrics
        if self.current_test_metrics:
            self.current_test_metrics.end_time = datetime.now()
            if self.current_test_metrics.start_time:
                self.current_test_metrics.duration_seconds = (
                    self.current_test_metrics.end_time
                    - self.current_test_metrics.start_time
                ).total_seconds()

            self._publish_finished_test_summary(self.current_test_metrics)
            self.completed_test_metrics.append(self.current_test_metrics)
            self.logger.info(
                "Completed metrics collection for test: %s (duration: %.2f seconds)",
                self.current_test_metrics.test_name,
                self.current_test_metrics.duration_seconds or 0,
            )
            for collector in self.collectors:
                if isinstance(collector, TestMetricsCollector):
                    collector.record_test(
                        outcome, self.current_test_metrics.duration_seconds
                    )
            self.current_test_metrics = None

    def _publish_finished_test_summary(self, test_metrics: TestCaseMetrics) -> None:
        """Publish a finishing test's own summary before the test is cleared.

        The periodic summary runs only at a test's start or end once
        ``publish_interval`` has passed, after the finishing test is cleared, so
        each test's summary is published here. One last sample is taken first
        (when monitoring is on), so a test shorter than the sampling interval
        still has a snapshot.

        Args:
            test_metrics: The finishing test's metrics, still the current test's.
        """
        if not self.publish_metrics:
            return
        self._collect_current_metrics()
        if test_metrics.snapshots:
            self._publish_test_summary(test_metrics)

    def on_test_failed(self, event: TestFailedEvent) -> bool:
        """Handle test failed event."""
        # Increment error count for the current test
        if self.current_test_metrics:
            self.current_test_metrics.errors_count += 1

        # Record error in the metrics collector
        if self._ensure_metrics_collector():
            self.metrics_collector.record_error(
                error_type="test_failure",
                error_message=getattr(event, "failure_reason", "Test failed"),
                phase=Phase.TEST_EXECUTION,
                test_case=getattr(event, "test_name", None),
            )

        self._finish_current_test("failed")
        self._check_publish_interval()
        return True

    def on_step_execution_started(self, event: StepExecutionStartedEvent) -> bool:
        """Handle step started event."""
        if self.current_test_metrics:
            self.current_test_metrics.steps_executed += 1
        return True

    def on_step_execution_completed(self, event: StepExecutionCompletedEvent) -> bool:
        """Handle step completed event."""
        if self.current_test_metrics:
            self.current_test_metrics.steps_passed += 1
        return True

    def on_step_execution_failed(self, event: StepExecutionFailedEvent) -> bool:
        """Handle step failed event."""
        if self.current_test_metrics:
            self.current_test_metrics.steps_failed += 1
        return True

    def on_step_skipped(self, event: StepSkippedEvent) -> bool:
        """Handle step skipped event."""
        if self.current_test_metrics:
            self.current_test_metrics.steps_skipped += 1
        return True

    def on_metrics_summary(self, event: MetricsSummaryEvent) -> bool:
        """Handle metrics snapshot event."""
        if not self.current_test_metrics:
            return True

        snapshot_data = event.metrics if hasattr(event, "metrics") else {}
        if "cpu" in snapshot_data and "memory" in snapshot_data:
            snapshot = MetricsSnapshot(
                timestamp=datetime.now(),
                cpu_percent=snapshot_data.get("cpu", {}).get("percent", 0.0),
                memory_mb=snapshot_data.get("memory", {}).get("used_mb", 0.0),
                disk_io_read=snapshot_data.get("disk_io", {}).get("read_bytes", 0),
                disk_io_write=snapshot_data.get("disk_io", {}).get("write_bytes", 0),
                network_sent=snapshot_data.get("network", {}).get("sent_bytes", 0),
                network_recv=snapshot_data.get("network", {}).get("received_bytes", 0),
            )
            self._record_snapshot(self.current_test_metrics, snapshot)

        return True

    @staticmethod
    def _record_snapshot(
        test_metrics: TestCaseMetrics, snapshot: MetricsSnapshot
    ) -> None:
        """Add a snapshot to a test's metrics and update its peaks and averages."""
        # Update peak values
        test_metrics.peak_cpu_percent = max(
            test_metrics.peak_cpu_percent, snapshot.cpu_percent
        )
        test_metrics.peak_memory_mb = max(
            test_metrics.peak_memory_mb, snapshot.memory_mb
        )

        # Add to snapshots list
        test_metrics.snapshots.append(snapshot)

        # Calculate running averages
        cpu_values = [s.cpu_percent for s in test_metrics.snapshots]
        memory_values = [s.memory_mb for s in test_metrics.snapshots]

        test_metrics.avg_cpu_percent = sum(cpu_values) / len(cpu_values)
        test_metrics.avg_memory_mb = sum(memory_values) / len(memory_values)

    def on_metric_collected(self, event: MetricCollectedEvent) -> bool:
        """Handle custom metric recorded event."""
        if (
            self.current_test_metrics
            and hasattr(event, "metric_name")
            and hasattr(event, "metric_value")
        ):
            self.current_test_metrics.custom_metrics[event.metric_name] = (
                event.metric_value
            )
            self.logger.debug(
                "Recorded custom metric: %s = %s", event.metric_name, event.metric_value
            )

        # Also record in the metrics collector if available
        if self._ensure_metrics_collector() and hasattr(event, "metric_name"):
            self.metrics_collector.record_metric(
                name=event.metric_name,
                metric_type=MetricType.GAUGE,
                value=getattr(event, "metric_value", 0),
                component=getattr(event, "component", None),
            )
        return True

    def is_interested(self, event_type: str) -> bool:
        """Check if this observer is interested in metrics and test lifecycle events."""
        interested_prefixes = ("metrics.", "test.", "step.")
        return any(event_type.startswith(p) for p in interested_prefixes)

    def _ensure_metrics_collector(self) -> bool:
        """Ensure a metrics collector is available, creating one lazily if needed.

        Returns:
            True if a collector is available, False otherwise.
        """
        if self.metrics_collector:
            return True
        if self._collector_creation_failed:
            return False
        try:
            from panther.core.metrics.metrics_collector import MetricsCollector

            self.metrics_collector = MetricsCollector(
                self.experiment_name,
                self.output_dir,
                self.metric_collection_interval,
            )
            self.logger.info(
                "Lazily created MetricsCollector for experiment: %s",
                self.experiment_name,
            )
            return True
        except Exception as e:
            self._collector_creation_failed = True
            self.logger.error(
                "Failed to create MetricsCollector (will not retry): %s", e
            )
            return False

    def on_counter_metric(self, event: CounterMetricEvent) -> bool:
        """Handle counter metric event."""
        if self._ensure_metrics_collector():
            # Record the counter metric in the metrics collector
            self.metrics_collector.record_metric(
                name=event.counter_name,
                metric_type=MetricType.COUNTER,
                value=event.value,
                component=event.component,
                labels=None,
                metadata={"increment": event.increment},
            )
            self.logger.debug(
                "Recorded counter metric: %s = %s (increment: %s)",
                event.counter_name,
                event.value,
                event.increment,
            )
        return True

    def on_resource_metric(self, event: ResourceMetricEvent) -> bool:
        """Handle resource metric event."""
        if self._ensure_metrics_collector():
            # Record the resource metric in the metrics collector
            self.metrics_collector.record_metric(
                name=f"resource.{event.resource_type}",
                metric_type=MetricType.GAUGE,
                value=event.usage_value,
                component=event.component,
                metadata=event.metadata or {},
            )
            self.logger.debug(
                "Recorded resource metric: %s = %s",
                f"resource.{event.resource_type}",
                event.usage_value,
            )
        return True

    def on_timing_metric(self, event: TimingMetricEvent) -> bool:
        """Handle timing metric event."""
        if self._ensure_metrics_collector():
            # Record the timing metric in the metrics collector
            self.metrics_collector.record_metric(
                name=f"timing.{event.operation_name}",
                metric_type=MetricType.TIMING,
                value=event.duration,
                component=event.component,
                metadata=event.metadata or {},
            )
            self.logger.debug(
                "Recorded timing metric: %s = %s",
                f"timing.{event.operation_name}",
                event.duration,
            )
        return True

    def _check_publish_interval(self):
        """Check if it's time to publish metrics summary."""
        current_time = time.time()
        if current_time - self.last_publish_time >= self.publish_interval:
            self.publish_metrics_summary()
            self.last_publish_time = current_time

    def start_monitoring(self):
        """Start real-time resource monitoring.

        This method activates the real-time monitoring of system resources,
        which will collect metrics at regular intervals and can trigger alerts
        when thresholds are exceeded.

        A first collection that fails, or a sampler that cannot start, is
        logged as an ERROR, and the start goes on: the timer of the next
        collection is armed and the other samplers start. When nothing that
        samples could be started, or an error leaves the first collection all
        the same (an interrupt, or a log line that fails), monitoring is off
        again and a later call starts it; such an error reaches the caller.
        Only a start settles this: monitoring that loses its last sampler later
        still reads as on.
        """
        with self._monitoring_lock:
            if self.monitoring_active:
                self.logger.debug("Monitoring already active")
                return

            self.logger.info("Starting real-time resource monitoring")
            self.monitoring_active = True
            # A loop or collection left from an earlier start keeps reading
            # its own event, which that start's stop has set
            stopped = threading.Event()
            self._monitoring_stopped = stopped

        # Collect initial metrics. An error that gets out ends the start: its
        # caller may be the constructor's, which holds no observer to stop
        try:
            self._collect_and_rearm(stopped, "Error in first metrics collection")
        except BaseException:
            self._switch_off(stopped)
            raise

        # The constructor builds the resource monitor unless the metrics
        # collector arrived only later. Built here, before the lock is taken: a
        # new monitor reads the machine's counters, and a stop would wait for it.
        # A start that a stop overtakes here drops its monitor, whose first two
        # readings the collector keeps
        late_monitor = None
        if (
            self.collect_system_metrics
            and self.metrics_collector
            and self.resource_monitor is None
            and not stopped.is_set()
        ):
            late_monitor = self._build_resource_monitor()

        # Under the lock stop_monitoring takes, so a stop falls either before
        # the check, and no thread starts, or after the starts, and it stops them
        with self._monitoring_lock:
            if stopped.is_set():
                return

            if self.resource_monitor is None and late_monitor is not None:
                self._attach_resource_monitor(late_monitor)

            # The first collection armed the timer, unless its thread could
            # not start. Each sampler's own state says whether it runs: its
            # start may also fail after its thread has started
            sampling = self.collection_timer is not None

            # Start resource monitor
            if self.resource_monitor:
                if self._start_sampler(
                    stopped, "ResourceMonitor", self.resource_monitor.start
                ):
                    self.logger.info("Started ResourceMonitor")
                sampling = sampling or self.resource_monitor.monitoring

            # Start metrics collection thread if metrics_collector is available
            if self.metrics_collector:
                if self.metrics_collector.collection_running:
                    # An experiment's collector runs before it reaches this
                    # observer, at the interval its own section sets
                    self.logger.debug(
                        "MetricsCollector already collects every %s seconds",
                        self.metrics_collector.collection_interval,
                    )
                else:
                    self._start_sampler(
                        stopped,
                        "MetricsCollector's thread",
                        lambda: self.metrics_collector.start_collection_thread(
                            interval=self.publish_interval
                        ),
                    )
                sampling = sampling or self.metrics_collector.collection_running
            else:
                # Create a dedicated monitoring thread
                self.monitoring_thread = threading.Thread(
                    target=self._monitoring_loop,
                    args=(stopped,),
                    daemon=True,
                    name="MetricsObserverMonitor",
                )
                if self._start_sampler(
                    stopped, "monitoring thread", self.monitoring_thread.start
                ):
                    self.logger.debug("Started monitoring thread")
                if self.monitoring_thread.is_alive():
                    sampling = True
                else:
                    # A thread that never started is not one to wait for
                    self.monitoring_thread = None

            if not sampling and not stopped.is_set():
                self._switch_off(stopped)
                self.logger.error(
                    "Real-time monitoring is off: nothing that samples could be started"
                )

    def _switch_off(self, stopped: threading.Event) -> None:
        """Switch monitoring off for a start that launched no sampler.

        Left on, the flag would make every later start return at once. A
        MetricsCollector that already ran before the start goes on.

        Args:
            stopped: The start's stop event; once it is set, a stop has switched
                that start off already, and a later one may be on.
        """
        with self._monitoring_lock:
            if stopped.is_set():
                return
            self.monitoring_active = False
            stopped.set()
            if self.collection_timer is not None:
                self.collection_timer.cancel()
                self.collection_timer = None

    def _start_sampler(
        self, stopped: threading.Event, name: str, start: Callable[[], None]
    ) -> bool:
        """Start one of monitoring's samplers, or log an ERROR that names it.

        Args:
            stopped: The stop event of the monitoring start this belongs to. A
                signal handler may set it on this very thread; once it is set,
                the sampler is not started and no ERROR is logged.
            name: What the log calls the sampler.
            start: The call that starts it.

        Returns:
            Whether the call returned without an error.
        """
        if stopped.is_set():
            return False
        try:
            start()
        except Exception as e:
            if not stopped.is_set():
                self.logger.error(
                    "Could not start the %s: %s", name, self._error_text(e)
                )
            return False
        return True

    def _error_text(self, error: Exception) -> str:
        """Return an error's text, or its class name when the text cannot be built.

        Args:
            error: The error to name in a log line.

        Returns:
            The error's text, or ``"<class> (message cannot be printed)"``.
        """
        try:
            return str(error)
        except Exception:
            self.logger.debug(
                "Could not print the message of a %s; naming it by class only",
                type(error).__name__,
                exc_info=True,
            )
            return f"{type(error).__name__} (message cannot be printed)"

    def stop_monitoring(self):
        """Stop real-time resource monitoring.

        Monitoring is switched off and the pending collection timer cancelled
        under the lock its scheduling holds, so no collection timer starts
        afterwards. Under the same lock the ResourceMonitor and the
        MetricsCollector are told to end, whoever started them, so a start that
        comes after finds them off and launches threads of its own, which this
        stop leaves alone. Each is waited for once the lock is released. The
        monitoring thread is then waited for, at most
        publish_interval + 1 seconds; a collection still running at that point
        ends on its own and logs nothing more, even once monitoring starts
        again, since it reads the stop event of the start it belongs to. A
        collection running on a timer's thread is not waited for. Either one
        looks at that event before it writes, and records nothing once it finds
        it set; a write that follows its last look may still finish after the
        stop.
        """
        with self._monitoring_lock:
            if not self.monitoring_active:
                self.logger.debug("Monitoring not active")
                return

            self.logger.info("Stopping real-time resource monitoring")
            self.monitoring_active = False
            self._monitoring_stopped.set()

            # Cancel any collection timer; one that has ended is dropped too
            if self.collection_timer is not None:
                self.collection_timer.cancel()
                self.collection_timer = None

            # Tell each sampler to end; the waits come after the release
            finish_monitor = finish_collection = None
            if self.resource_monitor:
                finish_monitor = self.resource_monitor.begin_stop()
            if self.metrics_collector:
                finish_collection = self.metrics_collector.begin_stop()
            monitoring_thread = getattr(self, "monitoring_thread", None)

        # Wait for the resource monitor, which then records its final snapshot
        if finish_monitor:
            try:
                finish_monitor()
                self.logger.info("Stopped ResourceMonitor")
            except Exception as err:
                self.logger.warning("Error stopping ResourceMonitor: %s", str(err))

        # Wait for the metrics collection thread
        if finish_collection:
            finish_collection()

        # Wait for our monitoring thread to stop if we created one
        if monitoring_thread:
            if monitoring_thread.is_alive():
                monitoring_thread.join(timeout=self.publish_interval + 1)
            if monitoring_thread.is_alive():
                self.logger.warning(
                    "Monitoring thread still running after waiting %d s; "
                    "it logs nothing more",
                    self.publish_interval + 1,
                )
            else:
                self.logger.debug("Monitoring thread stopped")

    def close(self) -> None:
        """Stop the observer's monitoring and remove its own metrics log handler.

        Every MetricsObserver logs through the one 'MetricsObserver' logger, so
        the handler that writes this observer's metrics_observer.log must leave
        that logger once the observer is done; otherwise a later observer's
        lines also reach this observer's file. Monitoring stops first, while
        the handler is still in place, so the stop's lines reach this
        observer's own file. The stop waits for the monitoring thread at most
        publish_interval + 1 seconds and cancels the collection timer; a
        collection still running after that wait (a WARNING says so) ends on
        its own and logs nothing more. A collection running on a timer's thread
        is not waited for, and no WARNING says so. Either one looks for the
        stop before it writes, and records nothing once it finds it; a write
        that follows its last look may still finish after the stop. The
        logger's other handlers stay. The observer stays subscribed to any
        event manager it is registered with.
        Calling it again stops monitoring only if it was started again, and
        otherwise writes nothing.
        """
        if self.monitoring_active:
            self.stop_monitoring()
        self._release_log_file_handler()

    def _collect_current_metrics(self, stopped: Optional[threading.Event] = None):
        """Collect metrics from all registered collectors and aggregate them.

        Args:
            stopped: The stop event of the monitoring start this collection
                belongs to, by default the current one. The collection looks at
                it before it writes: once it finds it set, it logs nothing,
                records no further metric and schedules no further collection,
                even if monitoring has started again meanwhile. A write that
                follows its last look may still finish after the stop: the
                sample's entry in the history and in the test's snapshots,
                which one look covers, or one metric.
        """
        if stopped is None:
            stopped = self._monitoring_stopped
        if stopped.is_set():
            return

        all_metrics = {}

        # Collect metrics from each collector
        for collector in self.collectors:
            try:
                collector_metrics = collector.collect()
                if collector_metrics:
                    all_metrics[collector.get_name()] = collector_metrics
            except Exception as e:
                # A collection that outlives stop_monitoring logs nothing: the
                # observer's own log file may be gone, and the shared logger
                # would carry the line into a later observer's file
                if not stopped.is_set():
                    self.logger.error(
                        "Error collecting metrics from %s: %s",
                        collector.get_name(),
                        self._error_text(e),
                    )

        # Monitoring stopped while the collectors ran: drop the sample, as the
        # metrics may be exported already
        if stopped.is_set():
            return

        # Add to aggregator
        if all_metrics:
            self.aggregator.add_metrics(all_metrics)

            # Feed the current test's snapshots from the system sample. The
            # handlers clear current_test_metrics on another thread, so read it once.
            system = all_metrics.get("system")
            test_metrics = self.current_test_metrics
            if system and test_metrics:
                self._record_snapshot(
                    test_metrics,
                    MetricsSnapshot(
                        timestamp=datetime.now(),
                        cpu_percent=system.get("process_cpu_percent", 0.0),
                        memory_mb=system.get("process_memory_mb", 0.0),
                        disk_io_read=system.get("disk_read_bytes", 0),
                        disk_io_write=system.get("disk_write_bytes", 0),
                        network_sent=system.get("network_sent_bytes", 0),
                        network_recv=system.get("network_recv_bytes", 0),
                    ),
                )

            # Store in metrics collector if available
            if self.metrics_collector:
                for category, metrics in all_metrics.items():
                    for name, value in metrics.items():
                        if stopped.is_set():
                            return
                        if isinstance(value, (int, float)):
                            self.metrics_collector.record_metric(
                                name=f"{category}.{name}",
                                value=value,
                                metric_type=(
                                    MetricType.COUNTER
                                    if name.endswith("_count")
                                    else MetricType.GAUGE
                                ),
                                phase=Phase.TEST_EXECUTION,
                            )

        self._schedule_next_collection(stopped)

    def _collect_and_rearm(self, stopped: threading.Event, failure: str) -> None:
        """Collect metrics, and arm the timer of the next collection even on failure.

        Args:
            stopped: The stop event of the monitoring start the collection
                belongs to; once it is set, a failure is neither logged nor
                followed by a timer.
            failure: The start of the ERROR line that a failure is logged with.
        """
        try:
            self._collect_current_metrics(stopped)
        except Exception as e:
            # The failed collection armed no timer, and no loop may be there to
            # collect again: log, as the monitoring loop does, and keep the
            # chain going, whatever becomes of the log line
            try:
                if not stopped.is_set():
                    self.logger.error("%s: %s", failure, self._error_text(e))
            finally:
                self._schedule_next_collection(stopped)

    def _schedule_next_collection(self, stopped: threading.Event) -> None:
        """Arm the timer of the next collection, in place of the pending one.

        A timer whose thread cannot start is dropped and logged as an ERROR,
        and one more is tried. When that one cannot start either, the ERROR
        says that timed collection has ended. While monitoring stays on, the
        next collection from elsewhere (the monitoring loop, a test's end, a
        summary) arms a timer again; an observer that publishes nothing and has
        a MetricsCollector makes no such collection.

        Args:
            stopped: The stop event of the monitoring start the collection
                belongs to; once it is set, no timer is armed and no ERROR is
                logged.
        """

        def next_collection():
            if not stopped.is_set():
                self._collect_and_rearm(stopped, "Error in timed metrics collection")

        # Schedule next collection if this collection's monitoring is still
        # on; under the lock stop_monitoring takes, so a stop cannot fall
        # between the check and the timer's start
        with self._monitoring_lock:
            for failure in (
                "Could not start the timer of the next metrics collection, "
                "trying once more",
                "Timed metrics collection has ended",
            ):
                if stopped.is_set():
                    return
                # Replace the pending timer, whoever collected: cancelling a
                # timer that has fired does nothing, and a timer is still alive
                # inside its own callback, so liveness cannot say whether one is
                # pending. A collection from elsewhere (the monitoring loop, a
                # test's end, a summary) must not start a second chain of timers
                if self.collection_timer is not None:
                    self.collection_timer.cancel()

                timer = threading.Timer(
                    self.metric_collection_interval, next_collection
                )
                timer.daemon = True
                self.collection_timer = timer
                try:
                    timer.start()
                except Exception as e:
                    # A stop on this thread, a signal handler's, has dropped it
                    if stopped.is_set():
                        return
                    # Its thread may run all the same: end it with the timer
                    timer.cancel()
                    if self.collection_timer is timer:
                        self.collection_timer = None
                    self.logger.error("%s: %s", failure, self._error_text(e))
                    continue

                self.logger.debug(
                    "Scheduled next metrics collection in %s seconds",
                    self.metric_collection_interval,
                )
                return

    def publish_metrics_summary(self):
        """Publish a summary of collected metrics.

        This method aggregates and publishes a summary of all collected metrics,
        which can be useful for monitoring and debugging purposes.
        """
        if not self.publish_metrics:
            return

        self._collect_current_metrics()

        cpu_trend = self.aggregator.get_trend_analysis("system.process_cpu_percent")
        memory_trend = self.aggregator.get_trend_analysis("system.process_memory_mb")
        if cpu_trend and memory_trend:
            self.logger.info(
                "Process trend: CPU %s (mean %.2f%%, latest %.2f%%), "
                "memory %s (mean %.2f MB, latest %.2f MB)",
                cpu_trend["trend"],
                cpu_trend["mean"],
                cpu_trend["latest"],
                memory_trend["trend"],
                memory_trend["mean"],
                memory_trend["latest"],
            )

        # Create a summary if we have a current test
        test_metrics = self.current_test_metrics
        if test_metrics and test_metrics.snapshots:
            self._publish_test_summary(test_metrics)

    def _publish_test_summary(self, test_metrics: TestCaseMetrics) -> None:
        """Log a test's summary and record its statistics as gauges.

        Each gauge's name carries the test's name
        (``summary.<test>.<category>.<stat>``), and its ``test_case`` is the
        test's name too. The exported gauge map keeps only the latest value per
        name, so the name is what keeps each test's summary apart in
        ``metrics.json``.

        Args:
            test_metrics: The test whose snapshots the summary describes.
        """
        prefix = f"summary.{test_metrics.test_name or 'unnamed_test'}"
        stats = test_metrics.calculate_statistics(
            include_histograms=self.include_histograms,
            include_percentiles=self.include_percentiles,
            percentiles=self.percentiles,
        )

        self.logger.info("Metrics summary for %s:", test_metrics.test_name)
        self.logger.info(
            "  CPU: %.2f%% avg, %.2f%% peak",
            test_metrics.avg_cpu_percent,
            test_metrics.peak_cpu_percent,
        )
        self.logger.info(
            "  Memory: %.2f MB avg, %.2f MB peak",
            test_metrics.avg_memory_mb,
            test_metrics.peak_memory_mb,
        )
        self.logger.info(
            "  Steps: %d total, %d passed, %d failed, %d skipped",
            test_metrics.steps_executed,
            test_metrics.steps_passed,
            test_metrics.steps_failed,
            test_metrics.steps_skipped,
        )

        # Publish statistics if we have a metrics collector
        if self.metrics_collector:
            for category, metrics in stats.items():
                if isinstance(metrics, dict):
                    for name, value in metrics.items():
                        if isinstance(value, (int, float)):
                            self.metrics_collector.record_metric(
                                name=f"{prefix}.{category}.{name}",
                                value=value,
                                metric_type=MetricType.GAUGE,
                                phase=Phase.TEST_EXECUTION,
                                test_case=test_metrics.test_name,
                            )
                elif isinstance(metrics, (int, float)):
                    self.metrics_collector.record_metric(
                        name=f"{prefix}.{category}",
                        value=metrics,
                        metric_type=MetricType.GAUGE,
                        phase=Phase.TEST_EXECUTION,
                        test_case=test_metrics.test_name,
                    )

    def _monitoring_loop(self, stopped: threading.Event):
        """Background loop for periodic metrics collection when not using MetricsCollector's thread.

        Args:
            stopped: The stop event of the monitoring start that made this
                loop; the loop ends once it is set, even if monitoring has
                started again meanwhile.
        """
        self.logger.debug("Metrics observer monitoring loop started")

        while not stopped.is_set():
            start_time = time.time()

            try:
                self._collect_current_metrics(stopped)
            except Exception as e:
                # Log but continue - we don't want to crash the monitoring
                # thread. Once its monitoring is stopped the thread logs
                # nothing, as a later observer's file shares this logger
                if not stopped.is_set():
                    self.logger.error(
                        "Error in metrics collection loop: %s", self._error_text(e)
                    )

            # Calculate how long to sleep to maintain the interval
            elapsed = time.time() - start_time
            sleep_duration = max(0, self.publish_interval - elapsed)

            # Sleep in small increments to allow quick shutdown
            sleep_time = 0
            while sleep_time < sleep_duration and not stopped.is_set():
                time.sleep(min(0.1, sleep_duration - sleep_time))
                sleep_time += 0.1
        # No closing line: the loop ends after stop_monitoring, which says
        # whether the thread stopped within its wait, and a line logged here
        # could reach a later observer's file through the shared logger

    def initialize_resource_monitor(self) -> Optional["ResourceMonitor"]:
        """Initialize the ResourceMonitor if metrics_collector is available.

        This method creates and configures a ResourceMonitor instance that will
        collect detailed system resource metrics at regular intervals. A monitor
        built this way runs while monitoring is on, whatever
        collect_system_metrics says.

        Returns:
            The monitor, or None when there is no MetricsCollector or the
            monitor cannot be built.
        """
        resource_monitor = self._build_resource_monitor()
        if resource_monitor is not None:
            self._attach_resource_monitor(resource_monitor)
        return resource_monitor

    def _attach_resource_monitor(self, resource_monitor):
        """Put a ResourceMonitor on the observer, and log that it has one."""
        self.resource_monitor = resource_monitor
        self.logger.info(
            "ResourceMonitor initialized with interval=%d seconds",
            self.resource_collection_interval,
        )

    def _build_resource_monitor(self):
        """Build a ResourceMonitor without putting it on the observer.

        Returns:
            The monitor, or None when there is no MetricsCollector or the
            monitor cannot be built.
        """
        if not self.metrics_collector:
            self.logger.warning(
                "Cannot initialize ResourceMonitor without a MetricsCollector"
            )
            return None

        try:
            return ResourceMonitor(
                metrics_collector=self.metrics_collector,
                interval=self.resource_collection_interval,
                detailed_monitoring=True,
            )
        except Exception as e:
            self.logger.warning(
                "Failed to initialize ResourceMonitor: %s", self._error_text(e)
            )
            return None
