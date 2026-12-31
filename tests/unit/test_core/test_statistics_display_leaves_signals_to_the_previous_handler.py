"""A statistics display leaves Ctrl-C and SIGTERM to the handler it found.

``LogStatisticsDisplay`` takes SIGINT and SIGTERM only while it runs:
``start_display`` installs its handler on both signals and ``stop_display``
gives each signal back to the handler it replaced. A display that is built but
never started, or started and then stopped, leaves both signals as they were.

While a display runs, one signal stops it, prints its final summary, and is
then handed on to the handler the display replaced: one Ctrl-C under Python's
default handler raises ``KeyboardInterrupt``, a signal set to be ignored stays
ignored, one SIGTERM under the default action ends the process once the output
printed so far has left Python's buffers, and the handler before it sees each
signal once, even when two displays were started one over the other.

A copy of the display's handler that other code saved while the display ran
still hands each signal on to the handler the display gave it back to, when
called after the stop or reinstalled under a restarted display. A display that
holds a signal again hands it on to the handler it replaced, not to an older
given-back one; and when the handlers two displays were given back to point at
each other, the signal goes to the default action instead of round them. A
given-back chain that passes a display started off the main thread stops it.

A signal that goes round a display's handler any other way, through the same
interrupted frame, ends by the default action too: through a function of other
code that calls a saved copy of a display's handler, with that frame or with
none, or through a display that holds a handler leading back to it, whether it
still runs or was stopped from another thread, which leaves its handler
installed as a loop that ends on its own does. So does a chain through a
handler of other code that guards its own re-entry, before that handler can
fall back to the handler it was given. A wrapper that passes a new frame each
time is not ended. A second signal raised while the first is in the replaced
handler still reaches that handler, as does a call from another thread or the
other stop signal through the same frame, and calls from two threads that
finish out of order leave nothing behind. A handler called with no Python frame
beneath it, as from C, hands the signal on too, and a handler method that other
code wrapped before a display installed its handler, or before a copy of it was
saved, gives the same outcomes. An error raised at any line the display's module
runs for a delivery, those of a running display's stop included, leaves nothing
that would send a later signal to the default action.

Under the default action, a stdout or a stderr whose flush fails still lets the
other stream be flushed and the default action run.
"""

import _thread
import functools
import io
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from panther.core.utils.log_statistics_collector import LogStatisticsCollector
from panther.core.utils.log_statistics_display import LogStatisticsDisplay

ROOT = Path(__file__).resolve().parents[3]

STOP_SIGNALS = [signal.SIGINT, signal.SIGTERM]

# Delivers a real signal, with a real interrupted frame, after a test has
# replaced signal.raise_signal to keep the default action from ending pytest
_deliver = signal.raise_signal

# A child process whose stdout is a pipe, so Python buffers what it prints
SIGTERM_UNDER_THE_DEFAULT_ACTION = """\
import signal

from panther.core.utils.log_statistics_collector import LogStatisticsCollector
from panther.core.utils.log_statistics_display import LogStatisticsDisplay

signal.signal(signal.SIGTERM, signal.SIG_DFL)
display = LogStatisticsDisplay(
    LogStatisticsCollector(track_performance=False), interval=3600, auto_clear=False
)
display.start_display()
signal.raise_signal(signal.SIGTERM)
print("still running after SIGTERM")
"""


class _SignalRecorder:
    """A signal handler that keeps every signal number it receives."""

    def __init__(self):
        self.received = []

    def __call__(self, signum, frame):
        self.received.append(signum)


class _FlushBrokenStream(io.StringIO):
    """A replaced stdout whose flush fails with an error the display lets through."""

    def flush(self):
        raise TypeError("flush() takes no stream here")


class _FlushRefusedStream(io.StringIO):
    """A replaced standard stream whose flush fails, as a closed pipe's does."""

    def flush(self):
        raise OSError("flush refused")


class _SignalRaisedAgain:
    """A signal handler whose first call raises the same signal again, for real."""

    def __init__(self):
        self.received = []

    def __call__(self, signum, frame):
        self.received.append(signum)
        if len(self.received) == 1:
            _deliver(signum)


class _FlushRecorder(io.StringIO):
    """A replaced standard stream that notes each flush in a shared event list."""

    def __init__(self, events, name):
        super().__init__()
        self.events = events
        self.name = name

    def flush(self):
        self.events.append(self.name)
        super().flush()


class _WriteAndFlushRecorder(io.StringIO):
    """A replaced stdout that notes each write and flush in a shared event list."""

    def __init__(self, events):
        super().__init__()
        self.events = events

    def write(self, text):
        self.events.append("write")
        return super().write(text)

    def flush(self):
        self.events.append("flush")
        super().flush()


@pytest.fixture
def previous_handler():
    """Install a recording handler on both signals; restore the saved ones after."""
    saved = {signum: signal.getsignal(signum) for signum in STOP_SIGNALS}
    recorder = _SignalRecorder()
    for signum in STOP_SIGNALS:
        signal.signal(signum, recorder)
    yield recorder
    for signum, handler in saved.items():
        signal.signal(signum, handler)


def _display():
    return LogStatisticsDisplay(
        LogStatisticsCollector(track_performance=False),
        interval=3600,
        auto_clear=False,
    )


def _stop_off_the_main_thread(display):
    # Off the main thread the restore fails: the display stops and its
    # handler stays installed, as when its loop ends on its own
    worker = threading.Thread(target=display.stop_display)
    worker.start()
    worker.join()
    assert display.running is False


@pytest.mark.parametrize("signum", STOP_SIGNALS)
def test_a_display_that_never_started_leaves_the_signal_to_the_previous_handler(
    previous_handler, signum
):
    _display()

    assert signal.getsignal(signum) is previous_handler
    signal.raise_signal(signum)
    assert previous_handler.received == [signum]


@pytest.mark.parametrize("signum", STOP_SIGNALS)
def test_a_stopped_display_gives_the_signal_back_to_the_previous_handler(
    previous_handler, signum
):
    display = _display()
    assert display.start_display() is True
    display.stop_display()

    assert signal.getsignal(signum) is previous_handler
    signal.raise_signal(signum)
    assert previous_handler.received == [signum]


def test_sigterm_stops_a_running_display_then_reaches_the_previous_handler(
    previous_handler, capsys, monkeypatch
):
    raised = []
    display = _display()
    assert display.start_display() is True
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    _deliver(signal.SIGTERM)

    assert raised == []
    assert display.running is False
    assert previous_handler.received == [signal.SIGTERM]
    assert signal.getsignal(signal.SIGTERM) is previous_handler
    assert "FINAL LOGGING STATISTICS SUMMARY" in capsys.readouterr().out


def test_ctrl_c_during_a_running_display_raises_keyboard_interrupt(
    previous_handler, monkeypatch
):
    raised = []
    signal.signal(signal.SIGINT, signal.default_int_handler)
    display = _display()
    assert display.start_display() is True
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    with pytest.raises(KeyboardInterrupt):
        _deliver(signal.SIGINT)

    assert raised == []
    assert display.running is False
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_two_displays_started_one_over_the_other_hand_one_signal_on_once(
    previous_handler, monkeypatch
):
    raised = []
    first = _display()
    second = _display()
    assert first.start_display() is True
    assert second.start_display() is True
    first.stop_display()
    assert first.start_display() is True
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    _deliver(signal.SIGINT)

    assert raised == []
    assert previous_handler.received == [signal.SIGINT]
    assert first.running is False
    assert second.running is False
    assert signal.getsignal(signal.SIGINT) is previous_handler


def test_three_displays_started_one_over_the_other_hand_one_signal_on_once(
    previous_handler, monkeypatch
):
    raised = []
    displays = [_display(), _display(), _display()]
    for display in displays:
        assert display.start_display() is True
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    _deliver(signal.SIGTERM)

    assert raised == []
    assert previous_handler.received == [signal.SIGTERM]
    assert [display.running for display in displays] == [False, False, False]
    assert signal.getsignal(signal.SIGTERM) is previous_handler


def test_a_failing_final_summary_still_hands_the_signal_on(
    previous_handler, monkeypatch
):
    display = LogStatisticsDisplay(
        LogStatisticsCollector(track_performance=False),
        interval=3600,
        auto_clear=True,
    )
    assert display.start_display() is True
    raised = []
    monkeypatch.setattr(signal, "raise_signal", raised.append)
    monkeypatch.setattr(sys, "stdout", _FlushBrokenStream())

    with pytest.raises(TypeError, match="flush\\(\\) takes no stream here"):
        _deliver(signal.SIGTERM)

    monkeypatch.undo()
    assert raised == []
    assert previous_handler.received == [signal.SIGTERM]
    assert signal.getsignal(signal.SIGTERM) is previous_handler


def test_sigterm_under_the_default_action_ends_the_process_after_the_summary_is_out():
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in ("PYTHONUNBUFFERED", "PYTHONPATH")
    }
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONIOENCODING"] = "utf-8"

    child = subprocess.run(
        [sys.executable, "-c", SIGTERM_UNDER_THE_DEFAULT_ACTION],
        cwd=ROOT,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )

    assert child.returncode == -signal.SIGTERM, child.stderr
    assert "Stopping statistics display" in child.stdout
    assert "FINAL LOGGING STATISTICS SUMMARY" in child.stdout
    assert "still running after SIGTERM" not in child.stdout


def test_the_default_action_runs_right_after_the_output_is_flushed(
    previous_handler, monkeypatch
):
    events = []
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    display = _display()
    assert display.start_display() is True
    stream = _WriteAndFlushRecorder(events)
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(
        signal, "raise_signal", lambda signum: events.append(("raise", signum))
    )

    signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    assert events[-2:] == ["flush", ("raise", signal.SIGTERM)]
    assert "FINAL LOGGING STATISTICS SUMMARY" in stream.getvalue()
    assert display.running is False
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def test_a_saved_copy_of_the_handler_reaches_the_handler_it_was_given_back_to(
    previous_handler, monkeypatch
):
    signal.signal(signal.SIGINT, signal.default_int_handler)
    display = _display()
    assert display.start_display() is True
    saved = signal.getsignal(signal.SIGINT)
    display.stop_display()
    monkeypatch.setattr(signal, "raise_signal", lambda signum: None)

    with pytest.raises(KeyboardInterrupt):
        saved(signal.SIGINT, None)

    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_a_display_restarted_under_its_reinstalled_handler_hands_ctrl_c_on(
    previous_handler, monkeypatch
):
    signal.signal(signal.SIGINT, signal.default_int_handler)
    display = _display()
    assert display.start_display() is True
    saved = signal.getsignal(signal.SIGINT)
    display.stop_display()
    monkeypatch.setattr(signal, "raise_signal", lambda signum: None)
    signal.signal(signal.SIGINT, saved)
    assert display.start_display() is True

    with pytest.raises(KeyboardInterrupt):
        signal.getsignal(signal.SIGINT)(signal.SIGINT, None)

    assert display.running is False
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_an_ignored_sigterm_stops_a_running_display_and_stays_ignored(
    previous_handler, monkeypatch
):
    raised = []
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    display = _display()
    assert display.start_display() is True
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    assert display.running is False
    assert raised == []
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN


def test_a_handler_set_outside_python_is_left_to_the_default_action(
    previous_handler, monkeypatch
):
    raised = []
    real_signal = signal.signal

    def signal_returning_none(signum, handler):
        real_signal(signum, handler)
        return None

    display = _display()
    with monkeypatch.context() as patched:
        patched.setattr(signal, "signal", signal_returning_none)
        assert display.start_display() is True
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    assert display.running is False
    assert raised == [signal.SIGTERM]
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
    assert signal.getsignal(signal.SIGINT) is signal.SIG_DFL


def test_a_failing_stdout_flush_still_flushes_stderr_and_runs_the_default_action(
    previous_handler, monkeypatch
):
    events = []
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    display = _display()
    assert display.start_display() is True
    monkeypatch.setattr(sys, "stdout", _FlushRefusedStream())
    monkeypatch.setattr(sys, "stderr", _FlushRecorder(events, "stderr flushed"))
    monkeypatch.setattr(
        signal, "raise_signal", lambda signum: events.append(("raise", signum))
    )

    with pytest.raises(OSError, match="flush refused"):
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    assert events == ["stderr flushed", ("raise", signal.SIGTERM)]
    assert display.running is False
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def test_a_display_that_holds_the_signal_hands_it_on_before_its_given_back_one(
    previous_handler, monkeypatch
):
    raised = []
    first = _display()
    second = _display()
    assert first.start_display() is True
    first.stop_display()
    assert second.start_display() is True
    assert first.start_display() is True
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    _deliver(signal.SIGTERM)

    assert raised == []
    assert first.running is False
    assert second.running is False
    assert previous_handler.received == [signal.SIGTERM]
    assert signal.getsignal(signal.SIGTERM) is previous_handler


def test_two_displays_given_back_to_each_other_leave_the_signal_to_the_default_action(
    previous_handler, monkeypatch
):
    raised = []
    first = _display()
    second = _display()
    assert second.start_display() is True
    assert first.start_display() is True
    saved = signal.getsignal(signal.SIGTERM)
    first.stop_display()
    second.stop_display()
    signal.signal(signal.SIGTERM, saved)
    assert second.start_display() is True
    second.stop_display()
    assert signal.getsignal(signal.SIGTERM) == saved
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    assert raised == [signal.SIGTERM]
    assert previous_handler.received == []
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def test_a_given_back_chain_ends_at_a_display_that_holds_the_signal_again(
    previous_handler, monkeypatch
):
    raised = []
    first = _display()
    second = _display()
    assert second.start_display() is True
    assert first.start_display() is True
    saved = signal.getsignal(signal.SIGTERM)
    first.stop_display()
    second.stop_display()
    signal.signal(signal.SIGTERM, saved)
    assert second.start_display() is True
    second.stop_display()
    signal.signal(signal.SIGTERM, previous_handler)
    assert second.start_display() is True
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    saved(signal.SIGTERM, None)

    assert raised == []
    assert second.running is False
    assert previous_handler.received == [signal.SIGTERM]
    assert signal.getsignal(signal.SIGTERM) is previous_handler


def test_a_failing_stderr_flush_still_runs_the_default_action(
    previous_handler, monkeypatch
):
    events = []
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    display = _display()
    assert display.start_display() is True
    monkeypatch.setattr(sys, "stdout", _FlushRecorder(events, "stdout flushed"))
    monkeypatch.setattr(sys, "stderr", _FlushRefusedStream())
    monkeypatch.setattr(
        signal, "raise_signal", lambda signum: events.append(("raise", signum))
    )

    with pytest.raises(OSError, match="flush refused"):
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    assert events[-2:] == ["stdout flushed", ("raise", signal.SIGTERM)]
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def test_a_given_back_chain_stops_a_running_display_it_passes_through(
    previous_handler, monkeypatch
):
    raised = []
    first = _display()
    second = _display()
    assert second.start_display() is True
    assert first.start_display() is True
    saved = signal.getsignal(signal.SIGTERM)
    first.stop_display()
    second.stop_display()
    worker = threading.Thread(target=second.start_display)
    worker.start()
    worker.join()
    assert second.running is True
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    saved(signal.SIGTERM, None)

    assert raised == []
    assert second.running is False
    assert previous_handler.received == [signal.SIGTERM]


def test_a_signal_raised_again_during_the_previous_handler_reaches_it_again(
    monkeypatch,
):
    # The display stopped off the main thread keeps its handler on both
    # signals, so both are put back
    saved = {signum: signal.getsignal(signum) for signum in STOP_SIGNALS}
    raised = []
    previous = _SignalRaisedAgain()
    signal.signal(signal.SIGTERM, previous)
    try:
        display = _display()
        assert display.start_display() is True
        _stop_off_the_main_thread(display)
        monkeypatch.setattr(signal, "raise_signal", raised.append)

        _deliver(signal.SIGTERM)
        assert previous.received == [signal.SIGTERM] * 2
        assert raised == []
        _deliver(signal.SIGTERM)

        assert previous.received == [signal.SIGTERM] * 3
        assert raised == []
    finally:
        for signum, handler in saved.items():
            signal.signal(signum, handler)


@pytest.mark.parametrize("stopped_off_the_main_thread", [False, True])
def test_one_display_under_a_function_calling_its_old_handler_ends_by_default(
    previous_handler, monkeypatch, stopped_off_the_main_thread
):
    raised = []
    display = _display()
    assert display.start_display() is True
    old = signal.getsignal(signal.SIGTERM)

    def chained(signum, frame):
        old(signum, frame)

    display.stop_display()
    signal.signal(signal.SIGTERM, chained)
    assert display.start_display() is True
    if stopped_off_the_main_thread:
        _stop_off_the_main_thread(display)
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    _deliver(signal.SIGTERM)

    assert raised == [signal.SIGTERM]
    assert previous_handler.received == []
    assert display.running is False
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def test_two_displays_reached_again_through_a_function_end_by_default(
    previous_handler, monkeypatch
):
    raised = []
    first = _display()
    second = _display()
    assert second.start_display() is True
    assert first.start_display() is True
    saved = signal.getsignal(signal.SIGTERM)
    first.stop_display()
    second.stop_display()

    def calls_the_saved_copy(signum, frame):
        saved(signum, frame)

    signal.signal(signal.SIGTERM, calls_the_saved_copy)
    assert second.start_display() is True
    second.stop_display()
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    _deliver(signal.SIGTERM)

    assert raised == [signal.SIGTERM]
    assert previous_handler.received == []
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL


def test_a_running_display_holding_a_given_back_handler_ends_by_default(
    previous_handler, monkeypatch
):
    raised = []
    first = _display()
    second = _display()
    assert first.start_display() is True
    assert second.start_display() is True
    saved_second = signal.getsignal(signal.SIGTERM)
    second.stop_display()
    first.stop_display()
    signal.signal(signal.SIGTERM, saved_second)
    assert first.start_display() is True
    signal.signal(signal.SIGTERM, saved_second)
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    _deliver(signal.SIGTERM)

    assert raised == [signal.SIGTERM]
    assert previous_handler.received == []
    assert first.running is False


def test_a_stopped_display_holding_a_handler_loop_ends_by_default(
    previous_handler, monkeypatch
):
    raised = []
    first = _display()
    second = _display()
    assert first.start_display() is True
    saved_first = signal.getsignal(signal.SIGTERM)
    first.stop_display()
    signal.signal(signal.SIGTERM, saved_first)
    assert second.start_display() is True
    saved_second = signal.getsignal(signal.SIGTERM)
    second.stop_display()
    signal.signal(signal.SIGTERM, saved_second)
    assert first.start_display() is True
    _stop_off_the_main_thread(first)
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    _deliver(signal.SIGTERM)

    assert raised == [signal.SIGTERM]
    assert previous_handler.received == []


def test_a_function_passing_no_frame_to_a_display_it_leads_back_to_ends_by_default(
    previous_handler, monkeypatch
):
    raised = []
    hops = []
    display = _display()
    assert display.start_display() is True
    old = signal.getsignal(signal.SIGTERM)

    def without_a_frame(signum, frame):
        hops.append(None if frame is None else "frame")
        old(signum, None)

    display.stop_display()
    signal.signal(signal.SIGTERM, without_a_frame)
    assert display.start_display() is True
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    _deliver(signal.SIGTERM)

    # The display's own call without a frame is another delivery, handed on
    # once; it ends when that one comes back
    assert hops == ["frame", None]
    assert raised == [signal.SIGTERM]
    assert previous_handler.received == []
    assert display.running is False


def test_a_handler_that_guards_its_own_reentry_is_ended_by_default_first(
    previous_handler, monkeypatch
):
    # Other code's dispatcher calls a saved copy of the display's handler and,
    # reached again, would fall back to the handler it was given; the signal
    # comes back to the display first, which runs the default action.
    raised = []
    events = []
    busy = []
    display = _display()
    assert display.start_display() is True
    saved = signal.getsignal(signal.SIGTERM)
    display.stop_display()

    def dispatcher(signum, frame):
        if busy:
            events.append("fallback")
            previous_handler(signum, frame)
            return
        busy.append(True)
        try:
            saved(signum, frame)
            events.append("cleanup")
        finally:
            busy.clear()

    signal.signal(signal.SIGTERM, dispatcher)
    assert display.start_display() is True
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    _deliver(signal.SIGTERM)

    assert raised == [signal.SIGTERM]
    assert events == ["cleanup"]
    assert previous_handler.received == []
    assert display.running is False


def test_a_call_from_another_thread_is_handed_on_as_its_own_delivery(
    previous_handler, monkeypatch
):
    # The main thread's call, with no frame, is still being handed on when the
    # handler it reaches calls the display's saved handler from a worker
    # thread, also with no frame: that is another delivery, handed on too,
    # not the main thread's coming back.
    raised = []
    errors = []
    on_main = []

    def from_a_worker():
        try:
            saved(signal.SIGTERM, None)
        except Exception as exc:  # kept for the assertion below
            errors.append(exc)

    def replaced(signum, frame):
        on_main.append(threading.current_thread() is threading.main_thread())
        if len(on_main) == 1:
            worker = threading.Thread(target=from_a_worker)
            worker.start()
            worker.join()

    signal.signal(signal.SIGTERM, replaced)
    display = _display()
    assert display.start_display() is True
    saved = signal.getsignal(signal.SIGTERM)
    display.stop_display()
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    saved(signal.SIGTERM, None)

    assert errors == []
    assert raised == []
    assert on_main == [True, False]


def test_calls_from_two_threads_that_finish_out_of_order_leave_nothing_behind(
    previous_handler, monkeypatch
):
    # The main thread's call, with no frame, starts a worker whose own call,
    # also with no frame, waits in the replaced handler; the main thread's
    # call returns first. Neither call may leave the other's delivery behind:
    # later calls from the main thread still reach the replaced handler.
    raised = []
    errors = []
    release = threading.Event()
    waiting = threading.Event()
    workers = []

    def from_a_worker():
        try:
            saved(signal.SIGTERM, None)
        except Exception as exc:  # kept for the assertion below
            errors.append(exc)

    def replaced(signum, frame):
        if threading.current_thread() is threading.main_thread():
            if not workers:
                worker = threading.Thread(target=from_a_worker)
                workers.append(worker)
                worker.start()
                assert waiting.wait(10)
        else:
            waiting.set()
            assert release.wait(10)

    signal.signal(signal.SIGTERM, replaced)
    display = _display()
    assert display.start_display() is True
    saved = signal.getsignal(signal.SIGTERM)
    display.stop_display()
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    saved(signal.SIGTERM, None)
    saved(signal.SIGTERM, None)
    release.set()
    workers[0].join(10)
    saved(signal.SIGTERM, None)

    assert not workers[0].is_alive()
    assert errors == []
    assert raised == []


def test_the_other_signal_through_the_same_frame_is_handed_on_as_its_own_delivery(
    previous_handler, monkeypatch
):
    # While SIGTERM is handed on from a frame, the replaced handler passes
    # SIGINT, with the same frame, to the display's saved SIGINT handler:
    # another signal, handed on too, not SIGTERM coming back.
    raised = []
    seen = []

    def replaced(signum, frame):
        seen.append(signum)
        if signum == signal.SIGTERM:
            saved_int(signal.SIGINT, frame)

    for signum in STOP_SIGNALS:
        signal.signal(signum, replaced)
    display = _display()
    assert display.start_display() is True
    saved_int = signal.getsignal(signal.SIGINT)
    saved_term = signal.getsignal(signal.SIGTERM)
    display.stop_display()
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    saved_term(signal.SIGTERM, sys._getframe())

    assert raised == []
    assert seen == [signal.SIGTERM, signal.SIGINT]


def test_a_handler_called_with_no_python_frame_beneath_it_hands_the_signal_on(
    previous_handler, monkeypatch
):
    # A thread whose target is the display's saved handler itself runs it with
    # no Python frame beneath, as a call from C does.
    raised = []
    errors = []
    done = threading.Event()
    display = _display()
    assert display.start_display() is True
    saved = signal.getsignal(signal.SIGTERM)
    display.stop_display()
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    # An error in a thread started this way reaches sys.unraisablehook
    def unraisable(hook_args):
        errors.append(hook_args.exc_value)

    monkeypatch.setattr(sys, "unraisablehook", unraisable)
    received = len(previous_handler.received)

    def target(signum, frame):
        try:
            saved(signum, frame)
        except BaseException as exc:  # kept for the assertion below
            errors.append(exc)
        finally:
            done.set()

    # The target is the handler, so its call has no Python caller
    _thread.start_new_thread(saved, (signal.SIGTERM, None))
    _thread.start_new_thread(target, (signal.SIGTERM, None))
    assert done.wait(10)
    for _ in range(100):
        if errors or len(previous_handler.received) >= received + 2:
            break
        threading.Event().wait(0.05)

    assert errors == []
    assert raised == []
    assert previous_handler.received[received:] == [signal.SIGTERM] * 2


def _wrapped_with_its_own_parameters(handler):
    def wrapped(self, signum, frame):
        return handler(self, signum, frame)

    return wrapped


def _wrapped_with_functools_wraps(handler):
    @functools.wraps(handler)
    def wrapped(*args, **kwargs):
        return handler(*args, **kwargs)

    return wrapped


@pytest.fixture(
    params=[_wrapped_with_its_own_parameters, _wrapped_with_functools_wraps],
    ids=["its-own-parameters", "functools-wraps"],
)
def wrapped_handler_method(request, monkeypatch):
    """Replace the display's handler method with a wrapper around it.

    Other code does this when it decorates, profiles or spies on the method;
    no public route replaces it, so the test does it directly.
    """
    handler = LogStatisticsDisplay._handle_stop_signal
    monkeypatch.setattr(
        LogStatisticsDisplay, "_handle_stop_signal", request.param(handler)
    )


def test_a_wrapped_handler_method_stops_the_display_and_hands_the_signal_on(
    wrapped_handler_method, previous_handler, monkeypatch
):
    raised = []
    display = _display()
    assert display.start_display() is True
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    _deliver(signal.SIGTERM)

    assert raised == []
    assert display.running is False
    assert previous_handler.received == [signal.SIGTERM]


def test_a_wrapped_handler_method_still_ends_a_chain_through_a_saved_copy(
    wrapped_handler_method, previous_handler, monkeypatch
):
    # Other code's function calls a saved copy of the display's handler with
    # the same frame: the delivery comes back once and ends by the default
    # action. The hops are bounded, so a chain the display fails to end fails
    # the test instead of recursing until RecursionError.
    raised = []
    hops = []
    display = _display()
    assert display.start_display() is True
    old = signal.getsignal(signal.SIGTERM)

    def chained(signum, frame):
        hops.append(signum)
        if len(hops) <= 5:
            old(signum, frame)

    display.stop_display()
    signal.signal(signal.SIGTERM, chained)
    assert display.start_display() is True
    monkeypatch.setattr(signal, "raise_signal", raised.append)

    _deliver(signal.SIGTERM)

    assert raised == [signal.SIGTERM]
    assert hops == [signal.SIGTERM]
    assert previous_handler.received == []
    assert display.running is False


class _InjectedError(Exception):
    """An error a trace function raises inside the display's code."""


def test_an_error_at_any_line_of_the_display_leaves_nothing_for_a_later_signal(
    previous_handler, monkeypatch
):
    # An error can reach the handler at any line, as a nested signal's
    # KeyboardInterrupt can. Raised in turn at each line the display's module
    # runs for one delivery, the replaced handler's own lines aside, in two
    # passes, it must leave nothing that sends a later signal from the same
    # frame to the default action.
    raised = []
    display = _display()
    assert display.start_display() is True
    saved = signal.getsignal(signal.SIGTERM)
    display.stop_display()
    module_file = sys.modules[LogStatisticsDisplay.__module__].__file__
    monkeypatch.setattr(signal, "raise_signal", raised.append)
    tracer = sys.gettrace()
    state = {"lines": [], "target": None, "seen": 0}

    def in_the_module(frame, event, arg):
        if event == "line":
            if state["target"] is None:
                state["lines"].append((frame.f_code.co_name, frame.f_lineno))
            else:
                state["seen"] += 1
                if state["seen"] == state["target"]:
                    raise _InjectedError(frame.f_code.co_name, frame.f_lineno)
        return in_the_module

    def on_call(frame, event, arg):
        return in_the_module if frame.f_code.co_filename == module_file else None

    signal.signal(signal.SIGTERM, saved)
    sys.settrace(on_call)
    try:
        _deliver(signal.SIGTERM)
    finally:
        sys.settrace(tracer)
    assert previous_handler.received == [signal.SIGTERM]
    lines = state["lines"]
    assert len(lines) > 10

    left_behind = []
    for _ in range(2):
        for target in range(1, len(lines) + 1):
            state["target"], state["seen"] = target, 0
            signal.signal(signal.SIGTERM, saved)
            sys.settrace(on_call)
            try:
                with pytest.raises(_InjectedError):
                    _deliver(signal.SIGTERM)
            finally:
                sys.settrace(tracer)
            # A later signal from the same frame must still reach the
            # replaced handler
            before = len(previous_handler.received)
            signal.signal(signal.SIGTERM, saved)
            _deliver(signal.SIGTERM)
            if raised or previous_handler.received[before:] != [signal.SIGTERM]:
                left_behind.append(lines[target - 1])
                raised.clear()
                # The default action put SIG_DFL in place: start again from
                # the recording handler and a new display
                signal.signal(signal.SIGTERM, previous_handler)
                display = _display()
                assert display.start_display() is True
                saved = signal.getsignal(signal.SIGTERM)
                display.stop_display()

    assert left_behind == []


def test_an_error_at_any_line_of_a_running_displays_stop_keeps_a_saved_copy_working(
    previous_handler, monkeypatch
):
    # The same errors, raised in turn at each line one delivery to a running
    # display runs, its stop and its final summary included, which swallows
    # some of them. Whatever the stop had done by then, a saved copy of the
    # handler must still hand a later signal on to the replaced handler.
    raised = []
    module_file = sys.modules[LogStatisticsDisplay.__module__].__file__
    monkeypatch.setattr(signal, "raise_signal", raised.append)
    tracer = sys.gettrace()
    state = {"target": 0, "seen": 0, "at": None}

    def in_the_module(frame, event, arg):
        if event == "line":
            state["seen"] += 1
            if state["seen"] == state["target"]:
                state["at"] = (frame.f_code.co_name, frame.f_lineno)
                raise _InjectedError(state["at"])
        return in_the_module

    def on_call(frame, event, arg):
        return in_the_module if frame.f_code.co_filename == module_file else None

    reached = []
    left_behind = []
    while True:
        state.update(target=state["target"] + 1, seen=0, at=None)
        signal.signal(signal.SIGTERM, previous_handler)
        display = _display()
        assert display.start_display() is True
        saved = signal.getsignal(signal.SIGTERM)
        try:
            sys.settrace(on_call)
            try:
                _deliver(signal.SIGTERM)
            except _InjectedError:
                pass
            finally:
                sys.settrace(tracer)
            if state["at"] is None:
                break
            reached.append(state["at"][0])
            before = len(previous_handler.received)
            signal.signal(signal.SIGTERM, saved)
            _deliver(signal.SIGTERM)
            if raised or previous_handler.received[before:] != [signal.SIGTERM]:
                left_behind.append(state["at"])
                raised.clear()
        finally:
            # A stop cut short may not have woken its loop
            display.running = True
            display.stop_display()

    assert {"stop_display", "_restore_signal_handlers"} <= set(reached)
    assert left_behind == []
