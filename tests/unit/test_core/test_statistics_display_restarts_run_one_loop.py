"""A statistics display runs one loop, however often and from where it is started.

A slow update can outlast the two seconds ``stop_display`` waits for the loop.
The final summary then names the loop that still runs, in one line, and the
display's status shows it until it ends. Its late update prints nothing, neither
under the summary nor into a display started again meanwhile, and is not
counted. Started again before that loop ends, the display still runs one loop:
the old one ends when its update returns and leaves the new display running, and
each update of the new loop is counted once, from zero. The final summary shows
the count of the run it closes, also when the display is started again during
the stop's wait or a signal handler stops it in the middle of a start. A late
update's error goes to the debug log. A loop whose own update stops the display
is neither waited for nor named.

Two starts at once, from two threads or from a signal handler that interrupts
the first, run one loop too: one answers True and the other False, and nothing
is printed after the final summary. A start that finds the display already
running when it begins leaves the signals as they are; one that loses the race
may have installed the display's handlers. A signal handler that stops the
display during a start or a stop gives one summary that names no idle loop, and
one that starts it during a stop leaves a display that runs until the next stop.
A start that gets no thread leaves the display stopped, keeps no loop and gives
the signals back; a thread that comes up after its start has failed ends at
once.

Pinned of the display's lock: that it may be taken twice, and that a stop waits
for a start that holds it. Not pinned is what it guards elsewhere: the end of a
stop's wait, a late loop's check and count, a loop's end, and a failed start.
"""

import contextlib
import dis
import gc
import io
import itertools
import signal
import sys
import threading
import time
import weakref

import pytest

from panther.core.utils import log_statistics_display as display_module
from panther.core.utils.log_statistics_collector import LogStatisticsCollector
from panther.core.utils.log_statistics_display import LogStatisticsDisplay

CLEAR_SCREEN = "\033[2J\033[H"
FINAL_HEADER = "FINAL LOGGING STATISTICS SUMMARY"
STILL_RUNNING = "Display loop still running after the stop: "
LOOP_NAME = "LogStatisticsDisplay"

# CPython runs a signal handler right after a call, or after a jump of these
# kinds when the jump is taken
JUMPS = ("JUMP", "POP_JUMP")


class _FirstReadBlocks(LogStatisticsCollector):
    """A collector whose first read waits until the test lets it go.

    Every read is recorded with the thread that made it. Once a thread other
    than the first reader and the test's own has read three times,
    ``later_loop_read`` is set.
    """

    def __init__(self):
        super().__init__(track_performance=False)
        self.entered = threading.Event()
        self.release = threading.Event()
        self.later_loop_read = threading.Event()
        self.readers = []

    def get_real_time_stats(self):
        reader = threading.current_thread()
        first = not self.readers
        self.readers.append(reader)
        if first:
            self.entered.set()
            self.release.wait(timeout=30)
        elif self.reads_by_later_loops() >= 3:
            self.later_loop_read.set()
        return super().get_real_time_stats()

    def reads_by(self, thread):
        return sum(1 for reader in self.readers if reader is thread)

    def reads_by_later_loops(self):
        first_reader = self.readers[0]
        return sum(
            1
            for reader in self.readers
            if reader is not first_reader and reader is not threading.main_thread()
        )


class _LoopReadsBlock(LogStatisticsCollector):
    """A collector that holds every read a loop makes until the test lets go.

    ``entered`` is released once per such read. The first ``free`` reads of the
    loops pass, as do the test's own, those of a final summary. ``then``, when
    set, is called once, by the first held read that is let go.
    """

    def __init__(self):
        super().__init__(track_performance=False)
        self.entered = threading.Semaphore(0)
        self.release = threading.Event()
        self.free = 0
        self.then = None

    def get_real_time_stats(self):
        if threading.current_thread() is threading.main_thread():
            pass
        elif self.free:
            self.free -= 1
        else:
            self.entered.release()
            self.release.wait(timeout=30)
            then, self.then = self.then, None
            if then is not None:
                then()
        return super().get_real_time_stats()


@pytest.fixture
def keep_signal_handlers():
    """Give SIGINT and SIGTERM their handlers back: the display installs its own."""
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


@pytest.fixture
def held(keep_signal_handlers):
    """Return a collector that holds its loops; let them go after the test."""
    collector = _LoopReadsBlock()
    yield collector
    collector.release.set()


def _display_held_in_an_update(collector, **options):
    """Start a display and return it with its loop, held in its first update."""
    display = LogStatisticsDisplay(collector, interval=0.01, **options)
    assert display.start_display() is True
    assert collector.entered.acquire(timeout=10)
    # The loop of a later start does not tick during the test
    display.interval = 3600
    return display, display.thread


def _display_that_has_counted():
    """Return a stopped display whose run counted an update, printing nothing."""
    collector = _LoopReadsBlock()
    collector.release.set()
    display = LogStatisticsDisplay(collector, interval=0.01, auto_clear=False)
    with contextlib.redirect_stdout(io.StringIO()):
        assert display.start_display() is True
        # The second read comes after the first update is counted
        assert collector.entered.acquire(timeout=10)
        assert collector.entered.acquire(timeout=10)
        display.stop_display()
    assert display.update_count >= 1
    display.interval = 3600
    return display


def _loops_besides(others):
    """Return the displays' loops that run and are not among ``others``.

    Each other thread is left out: a timer that an earlier test left can start one
    at any time.
    """
    return [
        thread
        for thread in threading.enumerate()
        if thread.name == LOOP_NAME and thread not in others
    ]


def _named(loop):
    return f"{loop.name} (thread {loop.ident})"


def test_a_display_restarted_while_its_old_loop_is_still_updating_runs_one_loop(
    keep_signal_handlers,
):
    collector = _FirstReadBlocks()
    display = LogStatisticsDisplay(
        collector, interval=0.01, display_mode="minimal", auto_clear=False
    )
    assert display.start_display() is True
    old_loop = display.thread
    try:
        assert collector.entered.wait(timeout=5)
        # The old loop is held in its update past the wait of stop_display
        display.stop_display()
        assert old_loop.is_alive()

        assert display.start_display() is True
        new_loop = display.thread
        collector.release.set()
        old_loop.join(timeout=5)

        assert not old_loop.is_alive()
        assert display.running is True
        assert new_loop.is_alive()
        assert collector.later_loop_read.wait(timeout=5)
    finally:
        collector.release.set()
        display.stop_display()
        old_loop.join(timeout=5)

    assert not new_loop.is_alive()
    # The old loop's late update is not counted; each of the new loop's is
    assert collector.reads_by(old_loop) == 1
    assert display.update_count == collector.reads_by(new_loop)


@pytest.mark.parametrize(
    ("restarted", "fails"),
    [(False, False), (True, False), (True, True)],
    ids=["stopped", "restarted", "restarted-and-the-read-fails"],
)
def test_a_late_update_prints_nothing(held, capsys, monkeypatch, restarted, fails):
    def fail():
        raise RuntimeError("the read failed")

    logged = []
    monkeypatch.setattr(
        display_module.logger, "debug", lambda text, *args: logged.append(text % args)
    )
    held.then = fail if fails else None
    display, old_loop = _display_held_in_an_update(held, display_mode="detailed")
    display.stop_display()
    assert old_loop.is_alive()
    if restarted:
        assert display.start_display() is True
    capsys.readouterr()

    held.release.set()
    old_loop.join(timeout=10)

    assert not old_loop.is_alive()
    # Not even the escape that would clear the final summary off a terminal
    assert capsys.readouterr().out == ""
    assert ["the read failed" in text for text in logged] == [True] * fails
    assert display.running is restarted
    display.stop_display()


@pytest.mark.parametrize("restarted", [False, True], ids=["stopped", "restarted"])
def test_a_late_update_is_not_counted(held, restarted):
    display, old_loop = _display_held_in_an_update(held)
    display.stop_display()
    if restarted:
        assert display.start_display() is True
    before = (display.update_count, display.last_update)

    held.release.set()
    old_loop.join(timeout=10)

    assert not old_loop.is_alive()
    assert (display.update_count, display.last_update) == before
    display.stop_display()


def test_the_final_summary_names_the_loop_that_still_runs(held, capsys):
    display, old_loop = _display_held_in_an_update(held, auto_clear=True)

    display.stop_display()

    assert old_loop.is_alive()
    shown = capsys.readouterr().out
    assert shown.count(STILL_RUNNING) == 1
    # After the last clearing of the screen, so it stays on a terminal
    summary = shown[shown.rindex(CLEAR_SCREEN) :]
    assert FINAL_HEADER in summary
    assert f"{STILL_RUNNING}{_named(old_loop)}\n" in summary


def test_a_stop_in_time_names_no_loop(keep_signal_handlers, capsys):
    display = LogStatisticsDisplay(_LoopReadsBlock(), interval=3600)
    assert display.start_display() is True

    display.stop_display()

    assert not display.thread.is_alive()
    shown = capsys.readouterr().out
    assert FINAL_HEADER in shown
    assert STILL_RUNNING not in shown


def test_the_status_and_a_later_stop_see_the_loop_of_an_earlier_start(held, capsys):
    display, old_loop = _display_held_in_an_update(held)
    display.stop_display()
    after_the_stop = display.get_display_status()
    assert (after_the_stop["running"], after_the_stop["thread_alive"]) == (False, True)

    assert display.start_display() is True
    new_loop = display.thread
    capsys.readouterr()
    display.stop_display()

    assert not new_loop.is_alive()
    # The later stop names the old loop alone
    assert f"{STILL_RUNNING}{_named(old_loop)}\n" in capsys.readouterr().out
    assert display.get_display_status()["thread_alive"] is True

    held.release.set()
    old_loop.join(timeout=10)

    assert display.get_display_status()["thread_alive"] is False


def test_a_stop_waits_two_seconds_in_all_for_two_loops(held, capsys, monkeypatch):
    # Joining a held loop takes, on this clock, the whole time it is given
    clock = [0.0]
    waited = []

    def join(loop, timeout=None):
        waited.append(timeout)
        clock[0] += timeout

    with monkeypatch.context() as patched:
        patched.setattr(time, "monotonic", lambda: clock[0])
        patched.setattr(threading.Thread, "join", join)
        display, first = _display_held_in_an_update(held)
        display.stop_display()
        display.interval = 0.01
        assert display.start_display() is True
        second = display.thread
        assert held.entered.acquire(timeout=10)
        capsys.readouterr()
        waited.clear()

        display.stop_display()

    assert waited == [2.0, 0.0]
    lines = capsys.readouterr().out.splitlines()
    named = [line for line in lines if STILL_RUNNING in line]
    assert len(named) == 1
    assert sorted(named[0].partition(STILL_RUNNING)[2].split(", ")) == sorted(
        [_named(first), _named(second)]
    )


def test_the_final_summary_shows_the_count_of_the_run_it_closes(
    held, capsys, monkeypatch
):
    held.free = 3
    display, first = _display_held_in_an_update(held)
    answers = []
    capsys.readouterr()

    # The display is started again while the stop waits for the held update
    with monkeypatch.context() as patched:
        patched.setattr(
            threading.Thread,
            "join",
            lambda loop, timeout: answers.append(display.start_display()),
        )
        display.stop_display()

    assert answers == [True]
    shown = capsys.readouterr().out
    assert "Display Updates: 3\n" in shown
    assert f"{STILL_RUNNING}{_named(first)}\n" in shown
    display.stop_display()
    assert "Display Updates: 0\n" in capsys.readouterr().out


@pytest.mark.parametrize("restarted", [False, True], ids=["current", "earlier"])
def test_a_loop_whose_own_update_stops_the_display_is_not_waited_for(
    held, capsys, restarted
):
    display, caller = _display_held_in_an_update(held)
    if restarted:
        display.stop_display()
        assert display.start_display() is True
    returned = []
    held.then = lambda: returned.append(display.stop_display())
    capsys.readouterr()

    held.release.set()
    caller.join(timeout=10)

    assert not caller.is_alive()
    assert returned == [None]
    shown = capsys.readouterr().out
    assert shown.count(FINAL_HEADER) == 1
    assert STILL_RUNNING not in shown
    assert display.running is False
    assert not display.thread.is_alive()


def test_a_restarted_display_keeps_no_loop_that_has_ended(keep_signal_handlers):
    display = LogStatisticsDisplay(_collector(), interval=3600)
    display.start_display()
    first = weakref.ref(display.thread)
    display.stop_display()
    display.start_display()
    display.stop_display()
    gc.collect()

    assert first() is None


def test_a_restarted_display_counts_from_zero(keep_signal_handlers, capsys):
    collector = _LoopReadsBlock()
    collector.release.set()
    display = LogStatisticsDisplay(collector, interval=0.01)
    assert display.start_display() is True
    # The loop's second read comes after its first update was counted
    assert collector.entered.acquire(timeout=10)
    assert collector.entered.acquire(timeout=10)
    display.stop_display()
    first_run = display.get_display_status()
    assert first_run["update_count"] >= 1
    assert first_run["last_update"] is not None

    display.interval = 3600
    assert display.start_display() is True

    second_run = display.get_display_status()
    assert (second_run["update_count"], second_run["last_update"]) == (0, None)
    assert second_run["start_time"] > first_run["last_update"]
    capsys.readouterr()
    display.stop_display()
    assert "Display Updates: 0\n" in capsys.readouterr().out


def test_two_starts_at_once_run_one_loop_and_stop_it(
    keep_signal_handlers, capsys, monkeypatch
):
    # Each start is held in its signal setup until the other is there too, so
    # both have found the display not running
    both_in_setup = threading.Barrier(2)

    def refuse_off_the_main_thread(signum, handler):
        if signum == signal.SIGINT:
            both_in_setup.wait(timeout=10)
        raise ValueError("signal only works in main thread")

    display = LogStatisticsDisplay(
        _collector(), interval=0.2, display_mode="minimal", auto_clear=False
    )
    answers = []
    starts = [
        threading.Thread(target=lambda: answers.append(display.start_display()))
        for _ in range(2)
    ]
    others = {*threading.enumerate(), *starts}
    with monkeypatch.context() as patched:
        patched.setattr(display_module.signal, "signal", refuse_off_the_main_thread)
        for start in starts:
            start.start()
        for start in starts:
            start.join(timeout=20)
    loops = _loops_besides(others)

    display.stop_display()
    assert FINAL_HEADER in capsys.readouterr().out
    # A loop the stop did not wake prints once more before it ends
    for loop in loops:
        loop.join(timeout=10)
    after_the_summary = capsys.readouterr().out

    assert (sorted(answers), len(loops), after_the_summary) == ([False, True], 1, "")


def test_a_start_ends_a_loop_that_no_stop_has_woken(keep_signal_handlers):
    display = LogStatisticsDisplay(_collector(), interval=3600)
    assert display.start_display() is True
    first = display.thread
    display.running = False

    assert display.start_display() is True
    first.join(timeout=5)

    assert not first.is_alive()
    assert display.thread.is_alive()
    display.stop_display()


def test_a_stop_waits_for_a_start_that_has_begun_to_change_the_display(
    keep_signal_handlers, capsys
):
    # The second start is held right after it has set the display running. A stop
    # that did not wait for it would close the first run once more
    display = _display_that_has_counted()
    begun = threading.Event()
    go_on = threading.Event()

    def hold(frame, event, arg):
        if event == "line" and display.running and not begun.is_set():
            begun.set()
            go_on.wait(timeout=30)
        return hold

    def start():
        code = LogStatisticsDisplay.start_display.__code__
        sys.settrace(lambda frame, *_: hold if frame.f_code is code else None)
        display.start_display()

    starter = threading.Thread(target=start)
    stopper = threading.Thread(target=display.stop_display)
    capsys.readouterr()
    starter.start()
    assert begun.wait(timeout=10)
    stopper.start()
    # Time for a stop that does not wait; one that does is unharmed by it
    stopper.join(timeout=1)
    go_on.set()
    starter.join(timeout=10)
    stopper.join(timeout=10)

    assert "Display Updates: 0\n" in capsys.readouterr().out
    assert display.running is False
    display.thread.join(timeout=5)
    assert not display.thread.is_alive()


def test_a_start_that_a_handler_interrupts_with_another_start_runs_one_loop():
    for point, display, answers, loops, _ in _interrupted(
        "start_display", by="start_display"
    ):
        assert sorted(answers) == [False, True], point
        for loop in loops:
            if loop is not display.thread:
                loop.join(timeout=2)
        assert [loop for loop in loops if loop.is_alive()] == [display.thread], point
        display.stop_display()


def test_a_stop_that_a_handler_interrupts_with_a_start_leaves_that_start_alone(
    capsys,
):
    for point, display, answers, loops, seconds in _interrupted(
        "stop_display", by="start_display"
    ):
        # No loop is held, so a stop that takes two seconds waited for the loop
        # the handler started
        assert seconds < 1.5, f"point {point}: the stop took {seconds:.2f} s"
        started = answers[-1]
        running = (display.running, display.thread.is_alive())
        assert running == (started, started), point
        display.stop_display()
        for loop in loops:
            loop.join(timeout=2)
        assert not any(loop.is_alive() for loop in loops), point
        # A loop the handler started is no loop that outlasted the first stop
        assert STILL_RUNNING not in capsys.readouterr().out, point


@pytest.mark.parametrize("interrupted", ["start_display", "stop_display"])
def test_a_call_that_a_handler_interrupts_with_a_stop_gives_one_summary(
    capsys, interrupted
):
    for point, display, _, loops, _ in _interrupted(interrupted, by="stop_display"):
        # Closes the run of a start that the handler came too early to stop
        display.stop_display()
        for loop in loops:
            loop.join(timeout=2)
        assert not any(loop.is_alive() for loop in loops), point
        assert display.running is False, point
        shown = capsys.readouterr().out
        assert shown.count(FINAL_HEADER) == 1, point
        assert "Display Updates: 0\n" in shown, point
        assert STILL_RUNNING not in shown, point


def _interrupted(method, by):
    """Call a method once for each point where a signal handler can interrupt it.

    A trace function stands in for the handler: at the point, it calls the method
    ``by``. A stop is made of a display that runs, a start of one whose earlier
    run counted an update. Both calls run on a worker thread, so one that waits
    for its own thread's lock fails here, not hangs.

    Yields:
        The point's number, the display, the answers of the outer and the inner
        call, the loops they left or started, and the outer call's seconds.
    """
    code = getattr(LogStatisticsDisplay, method).__code__
    names = {one.offset: one.opname for one in dis.get_instructions(code)}
    following = dict(itertools.pairwise(names))
    for point in itertools.count(1):
        if method == "start_display":
            display = _display_that_has_counted()
        else:
            display = LogStatisticsDisplay(
                _collector(), interval=3600, auto_clear=False
            )
        others = set(threading.enumerate())
        points = itertools.count(1)
        last = None
        inner = []
        outer = []
        seconds = []

        def at_an_instruction(frame, event, arg):
            nonlocal last
            if event == "opcode":
                here = frame.f_lasti
                name = names.get(last, "")
                jumped = name.startswith(JUMPS) and following[last] != here
                if (name.startswith("CALL") or jumped) and next(points) == point:
                    inner.append(getattr(display, by)())
                last = here
            return at_an_instruction

        def on_call(frame, event, arg):
            if frame.f_code is not code:
                return None
            frame.f_trace_opcodes = True
            return at_an_instruction

        def work():
            if method == "stop_display":
                display.start_display()
            began = time.monotonic()
            sys.settrace(on_call)
            try:
                outer.append(getattr(display, method)())
            finally:
                sys.settrace(None)
                seconds.append(time.monotonic() - began)

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        # Clearly longer than the two seconds a stop may itself wait
        worker.join(timeout=8)
        assert not worker.is_alive(), f"{method} does not return, point {point}"
        if not inner:
            # Past the method's last point: the loop must not have run over none
            assert point > 5
            display.stop_display()
            return
        loops = _loops_besides({*others, worker})
        yield point, display, outer + inner, loops, seconds[0]


def test_a_start_interrupted_after_its_thread_runs_leaves_a_loop_a_stop_ends(
    keep_signal_handlers,
):
    display = LogStatisticsDisplay(_collector(), interval=3600)
    code = LogStatisticsDisplay.start_display.__code__

    def interrupt(frame, event, arg):
        if event == "line" and display.thread and display.thread.is_alive():
            raise KeyboardInterrupt
        return interrupt

    tracer = sys.gettrace()
    sys.settrace(lambda frame, *_: interrupt if frame.f_code is code else None)
    try:
        with pytest.raises(KeyboardInterrupt):
            display.start_display()
    finally:
        sys.settrace(tracer)

    status = display.get_display_status()
    assert (status["running"], status["thread_alive"]) == (True, True)
    display.stop_display()
    assert not display.thread.is_alive()


def test_a_start_that_gets_no_thread_leaves_the_display_stopped(
    keep_signal_handlers, monkeypatch
):
    def refuse(thread):
        raise RuntimeError("can't start new thread")

    display = LogStatisticsDisplay(_collector(), interval=3600)
    before = [signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)]
    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "start", refuse)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            display.start_display()

    status = display.get_display_status()
    assert (status["running"], status["thread_alive"]) == (False, False)
    after = [signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)]
    assert after == before
    assert display._loops == frozenset()
    assert display.start_display() is True
    display.stop_display()


def test_a_thread_that_comes_up_after_its_start_has_failed_ends_at_once(
    keep_signal_handlers, monkeypatch
):
    # An error, such as one a signal handler raises, can cut a start short while
    # the new thread is on its way. Here the loop is already at its wait then
    waiting = threading.Event()
    start, wait = threading.Thread.start, threading.Event.wait
    late = []

    def wait_and_tell(event, timeout=None):
        if timeout == 3600:
            waiting.set()
        return wait(event, timeout)

    def cut_short(thread):
        late.append(threading.Thread(target=thread.run, daemon=True))
        start(late[0])
        assert wait(waiting, 10)
        raise KeyboardInterrupt

    display = LogStatisticsDisplay(_collector(), interval=3600)
    with monkeypatch.context() as patched:
        patched.setattr(threading.Event, "wait", wait_and_tell)
        patched.setattr(threading.Thread, "start", cut_short)
        with pytest.raises(KeyboardInterrupt):
            display.start_display()

    late[0].join(timeout=5)
    assert not late[0].is_alive()
    assert display.running is False


def test_a_refused_start_leaves_the_signals_as_they_are(keep_signal_handlers):
    display = LogStatisticsDisplay(_collector(), interval=3600)
    start = threading.Thread(target=display.start_display)
    start.start()
    start.join(timeout=10)
    assert display.running is True
    before = [signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)]

    assert display.start_display() is False

    after = [signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)]
    assert after == before
    display.stop_display()


def _collector():
    return LogStatisticsCollector(track_performance=False)
