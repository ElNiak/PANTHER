"""A detailed statistics tick reads the collector once and prints that snapshot.

``LogStatisticsDisplay`` in ``detailed`` mode reads the collector's
``get_real_time_stats`` once per tick and hands that snapshot to
``LogStatisticsReporter.print_real_time_stats``, which prints it rather than
reading the collector a second time. Stopping the display reads once more, for
the final summary. Given no snapshot, the reporter reads the collector once
itself and prints what it read.
"""

import re
import signal
import threading

import pytest

from panther.core.utils.log_statistics_collector import LogStatisticsCollector
from panther.core.utils.log_statistics_display import LogStatisticsDisplay
from panther.core.utils.log_statistics_reporter import LogStatisticsReporter

REAL_TIME_HEADER = "PANTHER Logging Statistics - Real-time View"
FINAL_HEADER = "FINAL LOGGING STATISTICS SUMMARY"


class NumberedCollector(LogStatisticsCollector):
    """A collector whose every snapshot reports its own read number as the total."""

    def __init__(self):
        super().__init__(track_performance=False)
        self.reads = 0
        self.read_twice = threading.Event()

    def get_real_time_stats(self):
        stats = super().get_real_time_stats()
        self.reads += 1
        stats["session_info"]["total_messages"] = self.reads
        if self.reads >= 2:
            self.read_twice.set()
        return stats


@pytest.fixture
def keep_signal_handlers():
    """Give SIGINT and SIGTERM their handlers back: the display installs its own."""
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


@pytest.mark.usefixtures("keep_signal_handlers")
def test_each_detailed_tick_prints_the_snapshot_it_read(capsys):
    collector = NumberedCollector()
    display = LogStatisticsDisplay(
        collector, interval=0.01, display_mode="detailed", auto_clear=True
    )

    assert display.start_display() is True
    assert collector.read_twice.wait(timeout=5)
    display.stop_display()

    ticks = display.update_count
    assert ticks >= 1
    assert collector.reads == ticks + 1

    console = capsys.readouterr().out
    live, final = console.split(FINAL_HEADER)
    views = live.split(REAL_TIME_HEADER)[1:]
    assert len(views) == ticks
    printed = [int(re.search(r"Total Messages: (\d+)", view)[1]) for view in views]
    assert printed == list(range(1, ticks + 1))
    assert f"Total Messages: {ticks + 1}" in final


def test_the_reporter_given_no_snapshot_reads_the_collector_once(capsys):
    """With no ``stats``, the reporter reads one snapshot and prints that one."""
    collector = NumberedCollector()

    LogStatisticsReporter(collector).print_real_time_stats()

    assert collector.reads == 1
    console = capsys.readouterr().out
    assert REAL_TIME_HEADER in console
    assert re.findall(r"Total Messages: (\d+)", console) == ["1"]
