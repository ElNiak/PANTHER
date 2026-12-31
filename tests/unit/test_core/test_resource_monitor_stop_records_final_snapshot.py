"""``ResourceMonitor.stop()`` records one final resource snapshot.

The snapshot is taken after the monitoring thread has joined and carries the
phase given to ``start()``, so the ``*_total`` gauges cover the whole run. A
second ``stop()`` records nothing. psutil is mocked (the sandbox denies some of
its calls); the monitoring thread is the real one.
"""

import threading
from collections import namedtuple
from unittest.mock import MagicMock, patch

import pytest

from panther.core.metrics.enums import Phase
from panther.core.metrics.resource_monitor import ResourceMonitor

MB = 1024 * 1024
VirtualMemory = namedtuple("svmem", ["total", "available", "percent", "used"])
DiskIO = namedtuple("sdiskio", ["read_bytes", "write_bytes"])
NetIO = namedtuple("snetio", ["bytes_sent", "bytes_recv"])


@pytest.fixture
def mock_psutil():
    """Patch the monitor's psutil with fixed counters.

    Yields:
        The patched psutil module mock.
    """
    with patch("panther.core.metrics.resource_monitor.psutil") as ps:
        ps.cpu_percent.return_value = 25.0
        ps.cpu_count.return_value = 4
        ps.virtual_memory.return_value = VirtualMemory(
            total=8192 * MB, available=4096 * MB, percent=50.0, used=4096 * MB
        )
        ps.disk_io_counters.return_value = DiskIO(read_bytes=0, write_bytes=0)
        ps.net_io_counters.return_value = NetIO(bytes_sent=0, bytes_recv=0)
        ps.pids.return_value = list(range(10))
        ps.getloadavg.return_value = (1.0, 0.5, 0.25)
        ps.process_iter.return_value = []
        yield ps


def snapshot_calls(collector, name):
    """Return the ``record_metric`` calls of one snapshot metric.

    Args:
        collector: The mocked metrics collector.
        name: The metric name.

    Returns:
        The keyword arguments of each matching call, in order.
    """
    return [
        c.kwargs
        for c in collector.record_metric.call_args_list
        if c.kwargs.get("name") == name
    ]


def test_stop_records_one_final_snapshot_after_the_thread_joins(mock_psutil):
    collector = MagicMock()
    monitor = ResourceMonitor(collector, interval=60.0, detailed_monitoring=False)
    first_tick_done = threading.Event()
    recorded_while_alive = []

    def record(**kwargs):
        """Note, at each snapshot's last metric, whether the thread still runs."""
        if kwargs.get("name") == "load_average_3min":
            recorded_while_alive.append(monitor.monitor_thread.is_alive())
            first_tick_done.set()

    collector.record_metric.side_effect = record

    monitor.start(phase=Phase.TEST_EXECUTION)
    assert first_tick_done.wait(timeout=10), "the monitoring loop never ticked"
    mock_psutil.disk_io_counters.return_value = DiskIO(
        read_bytes=30 * MB, write_bytes=10 * MB
    )
    mock_psutil.net_io_counters.return_value = NetIO(
        bytes_sent=5 * MB, bytes_recv=7 * MB
    )

    monitor.stop()

    assert not monitor.monitor_thread.is_alive()
    assert recorded_while_alive == [True, False]
    reads = snapshot_calls(collector, "disk_read_mb_total")
    assert [r["value"] for r in reads] == [0.0, 30.0]
    assert reads[-1]["phase"] is Phase.TEST_EXECUTION
    assert snapshot_calls(collector, "disk_write_mb_total")[-1]["value"] == 10.0
    assert snapshot_calls(collector, "network_sent_mb_total")[-1]["value"] == 5.0
    assert snapshot_calls(collector, "network_recv_mb_total")[-1]["value"] == 7.0


def test_a_repeated_stop_records_nothing(mock_psutil):
    collector = MagicMock()
    monitor = ResourceMonitor(collector, interval=60.0, detailed_monitoring=False)
    monitor.start()
    monitor.stop()
    calls_after_first_stop = collector.record_metric.call_count

    monitor.stop()

    assert collector.record_metric.call_count == calls_after_first_stop


def test_stop_without_start_records_nothing(mock_psutil):
    collector = MagicMock()
    monitor = ResourceMonitor(collector, interval=60.0, detailed_monitoring=False)
    calls_after_init = collector.record_metric.call_count

    monitor.stop()

    assert collector.record_metric.call_count == calls_after_init
    assert snapshot_calls(collector, "cpu_percent") == []
