"""Log Statistics Display.

Real-time display system for logging statistics with threading support
and configurable display modes for live monitoring during experiments.
"""

import logging
import signal
import sys
import threading
import time
from datetime import datetime
from typing import Any, Dict, FrozenSet, List, Optional, Union

from .log_statistics_collector import LogStatisticsCollector
from .log_statistics_reporter import LogStatisticsReporter

logger = logging.getLogger(__name__)


def _already_in_hand(display: Any, signum: int, frame: Any) -> bool:
    """Tell whether a display's handler is already handing on this delivery.

    It is when a call of the display's handler for the same signal and the
    same interrupted frame is still running further up the calling thread's
    stack. Nothing is recorded, so a call that an exception ends leaves
    nothing behind.

    Args:
        display: The display whose handler is called.
        signum: The signal number received.
        frame: The interrupted stack frame, compared by identity.

    Returns:
        True if an outer call on this thread hands the same delivery on.
    """
    # The handler call that asks; its own code is what an outer call runs,
    # even when other code has wrapped or replaced the class's method
    asking = sys._getframe(1)
    handler_code = asking.f_code
    # Start above this function and the handler call that asks; a handler
    # called with no Python frame beneath it (from C) has no caller
    caller = asking.f_back
    while caller is not None:
        if caller.f_code is handler_code:
            outer = caller.f_locals
            if (
                outer.get("self") is display
                and outer.get("signum") == signum
                and outer.get("frame") is frame
            ):
                return True
        caller = caller.f_back
    return False


def _hand_on(previous: Any, signum: int, frame: Any) -> None:
    """Pass a signal on to the handler a display replaced.

    Before the default action runs, standard output and standard error are
    flushed, so the stop line and the final summary are not lost when output
    goes to a pipe or a file.

    Args:
        previous: The handler ``signal.signal`` returned when the display
            installed its own: a callable, ``SIG_IGN``, ``SIG_DFL``, or ``None``
            for a handler that was not installed from Python.
        signum: The signal number received.
        frame: The interrupted stack frame, as the signal module passes it.
    """
    if callable(previous):
        previous(signum, frame)
    elif previous == signal.SIG_IGN:
        return
    else:
        # SIG_DFL, or a handler set outside Python: let the default action run.
        # It ends the process without flushing Python's buffers, so flush them
        # first, each stream on its own; whatever a flush raises, the other
        # stream is still flushed and the default action still runs
        try:
            sys.stdout.flush()
        finally:
            try:
                sys.stderr.flush()
            finally:
                signal.signal(signum, signal.SIG_DFL)
                signal.raise_signal(signum)


class LogStatisticsDisplay:
    """Real-time display system for logging statistics.

    Provides live statistics updates in a separate thread during experiment
    execution with configurable display modes and update intervals.
    """

    def __init__(
        self,
        collector: LogStatisticsCollector,
        interval: int = 10,
        display_mode: str = "detailed",
        auto_clear: bool = True,
    ):
        """Initialize the real-time display system.

        Args:
            collector: The statistics collector to display from
            interval: Update interval in seconds
            display_mode: Display mode ('compact', 'detailed', 'minimal', 'dashboard')
            auto_clear: Whether to clear screen between updates
        """
        self.collector = collector
        self.reporter = LogStatisticsReporter(collector)
        self.interval = interval
        self.display_mode = display_mode
        self.auto_clear = auto_clear

        # Threading control. Each start gives its loop a stop event of its
        # own, the current one kept here; under the lock, only the loop whose
        # event is the current one counts an update or clears running, so a
        # loop that outlives stop_display's wait leaves a later start alone.
        # The lock is re-entrant: a signal handler that interrupts its holder
        # on the main thread may start or stop this display again. No such
        # handler runs inside a single assignment, so what must not come
        # apart is read and set in one
        self.running = False
        self.thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._loop_lock = threading.RLock()
        # The threads of the loops, of any start: each joins just before it is
        # started and leaves as it ends, or when its start fails
        self._loops: FrozenSet[threading.Thread] = frozenset()

        # Display state, of the latest start. The count is in a list that each
        # start makes anew, so a stop still has the count of the run it closes
        # when another start comes during its wait
        self._updates = [0]
        self.start_time: Optional[datetime] = None
        self.last_update: Optional[datetime] = None

        # Display customization
        self.show_features = True
        self.show_performance = True

        # The SIGINT and SIGTERM handlers this display replaced, by signal. A
        # display started on the main thread takes the signals from
        # start_display until stop_display gives them back; started on another
        # thread, it installs nothing
        self._previous_handlers: Dict[int, Any] = {}
        # The handler each signal was last given back to, never cleared: a copy
        # of this display's handler that other code saved and calls later still
        # hands the signal on there
        self._given_back_handlers: Dict[int, Any] = {}

    @property
    def update_count(self) -> int:
        """The number of updates counted since the latest start."""
        return self._updates[0]

    def start_display(self) -> bool:
        """Start real-time statistics display in separate thread.

        While the display runs, SIGINT and SIGTERM stop it and are then handed
        on to the handlers it replaced. Started on a thread other than the main
        one, the display installs nothing: the signals then stop it only when
        they reach a handler that leads to it. That is its own handler still
        installed from an earlier start on the main thread (a stop made from
        another thread or while another handler was installed over it, or a
        loop that ended on its own, leaves it there), or a handler that hands
        the signal on to it, such as another display's handler or other code's
        function that calls a saved copy of its own handler or of another
        display's.

        The update count, the start time and the time of the last update are
        those of this start. A loop of an earlier start that is still inside an
        update, because the update outlasted stop_display's wait, ends when
        that update returns: once it has read the statistics it prints nothing
        and counts nothing. Only an update that was already printing when the
        wait ended still prints the rest of its view.

        Returns:
            True if started successfully, False if already running, also when
            another thread, or a signal handler that interrupts this call,
            starts the display first

        Raises:
            RuntimeError: If the system can start no thread. The display is
                then stopped and the signals are given back.
        """
        if self.running:
            return False

        self._setup_signal_handlers()
        stop_event = threading.Event()
        loop = threading.Thread(
            target=self._display_loop,
            args=(stop_event,),
            name="LogStatisticsDisplay",
            daemon=True,
        )
        started = datetime.now()
        with self._loop_lock:
            already, self.running = self.running, True
            # A signal handler can run where a jump is taken. Written this way
            # none is before the assignments, so a handler that stops the
            # display finds this run, not the one before
            if not already:
                replaced, self._stop_event = self._stop_event, stop_event
                self._loops = self._loops | {loop}
                self.thread = loop
                self.start_time = started
                self.last_update = None
                self._updates = [0]
        if already:
            return False
        # Only one loop is the current one: whichever loop still waits on the
        # event this start replaced, if any, ends
        replaced.set()
        try:
            loop.start()
        finally:
            # The loop has not begun to run: the system could start no thread,
            # or an error came first. Should its thread still come up, the
            # set event ends it at once
            if loop.ident is None:
                stop_event.set()
                with self._loop_lock:
                    self._loops = self._loops - {loop}
                    current = self._stop_event is stop_event
                    if current:
                        self.running = False
                # Another start that has come since keeps the signals
                if current:
                    self._restore_signal_handlers()

        return True

    def stop_display(self) -> None:
        """Stop real-time display and cleanup.

        SIGINT and SIGTERM go back to the handlers the display replaced, each
        where this display's handler is still the one installed and the call
        runs on the main thread. Otherwise (another display's handler installed
        over it, the call made from another thread, or a display whose loop
        ended on its own) the handler stays and passes each signal on.

        The call waits up to two seconds, in all, for the loops of this start
        and of earlier ones to end. The final summary names, in one line, those
        still running then. A loop that itself makes the call, from inside its
        update, is neither waited for nor named.
        """
        with self._loop_lock:
            was_running, self.running, stopped, known, updates = (
                self.running,
                False,
                self._stop_event,
                self._loops,
                self._updates,
            )
        if not was_running:
            return
        stopped.set()
        caller = threading.current_thread()
        loops = [loop for loop in known if loop.is_alive() and loop is not caller]
        self._restore_signal_handlers()

        deadline = time.monotonic() + 2.0
        for loop in loops:
            loop.join(timeout=max(0.0, deadline - time.monotonic()))

        # The wait is over: an update that has not returned yet is late, so the
        # event of its loop is no longer the current one. The new event is made
        # first: a signal handler, which may start the display, runs at a call
        retired = threading.Event()
        with self._loop_lock:
            if self._stop_event is stopped:
                self._stop_event = retired

        # Final update
        late_loops = [loop for loop in loops if loop.is_alive()]
        self._print_final_summary(late_loops, updates[0])

    def _display_loop(self, stop_event: threading.Event) -> None:
        """Main display loop running in separate thread.

        Args:
            stop_event: This loop's own stop event. Once stop_display has
                given up waiting for this loop, or the display has been
                started again, another event is the current one: this loop
                then prints and counts no update and leaves ``running`` as it
                is.
        """
        try:
            while self.running and not stop_event.wait(self.interval):
                self._update_display(stop_event)
                with self._loop_lock:
                    if stop_event is self._stop_event:
                        self._updates[0] += 1
                        self.last_update = datetime.now()

        except Exception as e:
            print(f"Error in statistics display loop: {e}")
        finally:
            with self._loop_lock:
                self._loops = self._loops - {threading.current_thread()}
                if stop_event is self._stop_event:
                    self.running = False

    def _update_display(self, stop_event: threading.Event) -> None:
        """Update the display with current statistics.

        Args:
            stop_event: The stop event of the loop that updates. When it is no
                longer the current one once the statistics are read, the update
                is late and prints nothing; its error goes to the debug log.
        """
        try:
            # Get current statistics
            stats = self.collector.get_real_time_stats()

            # Not checked under the lock, which a blocked print would then hold
            if stop_event is not self._stop_event:
                return

            # Clear screen if requested
            if self.auto_clear and self.display_mode != "minimal":
                self._clear_screen()

            # Display based on mode
            if self.display_mode == "compact":
                self._display_compact(stats)
            elif self.display_mode == "detailed":
                self._display_detailed(stats)
            elif self.display_mode == "minimal":
                self._display_minimal(stats)
            elif self.display_mode == "dashboard":
                self._display_dashboard(stats)
            else:
                self._display_detailed(stats)  # Default fallback

        except Exception as e:
            if stop_event is self._stop_event:
                print(f"Error updating statistics display: {e}")
            else:
                logger.debug("Late update of the statistics display failed: %s", e)

    def _display_compact(self, stats: Dict[str, Any]) -> None:
        """Display compact one-line statistics."""
        session = stats["session_info"]
        errors = stats["error_statistics"]
        perf = stats["performance_metrics"]

        timestamp = datetime.now().strftime("%H:%M:%S")

        print(
            f"\r[{timestamp}] 📊 Logs: {session['total_messages']} | "
            f"Rate: {session['messages_per_second']:.1f}/s | "
            f"Errors: {errors['total_errors']} ({errors['error_rate_percent']:.1f}%) | "
            f"Memory: {perf.get('memory_usage_mb', 0):.1f}MB",
            end="",
            flush=True,
        )

    def _display_minimal(self, stats: Dict[str, Any]) -> None:
        """Display minimal statistics (no clearing, just append)."""
        session = stats["session_info"]
        timestamp = datetime.now().strftime("%H:%M:%S")

        print(
            f"[{timestamp}] Logs: {session['total_messages']}, Rate: {session['messages_per_second']:.1f}/s"
        )

    def _display_detailed(self, stats: Dict[str, Any]) -> None:
        """Display detailed multi-section statistics."""
        self.reporter.print_real_time_stats(
            show_features=self.show_features,
            show_performance=self.show_performance,
            compact=False,
            stats=stats,
        )

        # Add display metadata
        print(
            f"\n🕐 Last Update: {datetime.now().strftime('%H:%M:%S')} | "
            f"Update #{self.update_count} | "
            f"Display Mode: {self.display_mode.title()}"
        )

        if self.interval > 1:
            print(f"⏱️  Next update in {self.interval} seconds...")

    def _display_dashboard(self, stats: Dict[str, Any]) -> None:
        """Display dashboard-style statistics with visual elements."""
        session = stats["session_info"]
        distribution = stats["message_distribution"]
        errors = stats["error_statistics"]
        performance = stats["performance_metrics"]

        # Header with visual separator
        print("┌" + "─" * 78 + "┐")
        print("│" + "🐾 PANTHER LOGGING DASHBOARD".center(78) + "│")
        print("├" + "─" * 78 + "┤")

        # Main metrics in columns
        duration = session["duration_seconds"]
        total_msgs = session["total_messages"]
        rate = session["messages_per_second"]
        error_rate = errors["error_rate_percent"]

        print(
            f"│ Duration: {duration:8.1f}s │ Messages: {total_msgs:8d} │ Rate: {rate:8.1f}/s │ Errors: {error_rate:6.1f}% │"
        )

        # Visual level distribution
        print("├" + "─" * 78 + "┤")
        print("│ Level Distribution" + " " * 60 + "│")

        total = max(session["total_messages"], 1)
        for level, count in distribution["by_level"].items():
            percentage = (count / total) * 100
            bar = self._create_visual_bar(percentage, 50)
            print(f"│ {level:8s}: {bar} {percentage:5.1f}% ({count:6d}) │")

        # Feature activity
        if self.show_features and distribution["by_feature"]:
            print("├" + "─" * 78 + "┤")
            print("│ Top Features" + " " * 66 + "│")

            features = list(distribution["by_feature"].items())[:3]  # Top 3
            for feature, count in features:
                percentage = (count / total) * 100
                bar = self._create_visual_bar(percentage, 40)
                print(f"│ {feature[:15]:15s}: {bar} {percentage:5.1f}% │")

        # Performance indicators
        if self.show_performance:
            print("├" + "─" * 78 + "┤")
            memory_mb = performance.get("memory_usage_mb", 0)
            peak_rate = performance.get("peak_message_rate", 0)

            print(
                f"│ Memory: {memory_mb:6.1f}MB │ Peak Rate: {peak_rate:8.1f}/s │ Updates: {self.update_count:6d} │"
            )

        print("└" + "─" * 78 + "┘")

        # Status line
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"Last updated: {timestamp} | Next update in {self.interval}s")

    def _create_visual_bar(self, percentage: float, width: int) -> str:
        """Create a visual progress bar with Unicode characters."""
        filled = int((percentage / 100) * width)
        empty = width - filled

        # Use different characters for better visual appeal
        if filled == 0:
            return "░" * width
        elif filled == width:
            return "█" * width
        else:
            return "█" * filled + "▒" * min(1, empty) + "░" * max(0, empty - 1)

    def _clear_screen(self) -> None:
        """Clear the terminal screen."""
        try:
            # ANSI escape sequence to clear screen and move cursor to top
            sys.stdout.write("\033[2J\033[H")
            sys.stdout.flush()
        except (OSError, ValueError, AttributeError) as exc:
            # The display goes on without clearing the screen
            logger.warning("Could not clear the statistics display: %s", exc)

    def _print_final_summary(
        self, late_loops: List[threading.Thread], updates: int
    ) -> None:
        """Print final summary when display stops.

        Args:
            late_loops: The threads of the loops that outlasted the stop's wait,
                named in one line under the header.
            updates: The number of updates counted in the run that ends.
        """
        if self.auto_clear:
            self._clear_screen()

        print("\n" + "=" * 60)
        print("🏁 FINAL LOGGING STATISTICS SUMMARY")
        print("=" * 60)

        # Named before the statistics are read, which may block as the loop does
        if late_loops:
            names = ", ".join(
                f"{loop.name} (thread {loop.ident})" for loop in late_loops
            )
            print(f"⚠️  Display loop still running after the stop: {names}")

        try:
            final_stats = self.collector.get_real_time_stats()

            session = final_stats["session_info"]
            distribution = final_stats["message_distribution"]
            errors = final_stats["error_statistics"]

            print(f"📅 Total Duration: {session['duration_seconds']:.1f} seconds")
            print(f"📝 Total Messages: {session['total_messages']}")
            print(
                f"⚡ Average Rate: {session['messages_per_second']:.2f} messages/second"
            )
            print(
                f"❌ Total Errors: {errors['total_errors']} ({errors['error_rate_percent']:.2f}%)"
            )
            print(f"🔄 Display Updates: {updates}")

            if distribution["by_level"]:
                print(f"\n📊 Final Level Distribution:")
                total = session["total_messages"]
                for level, count in distribution["by_level"].items():
                    percentage = (count / max(total, 1)) * 100
                    print(f"  {level:10s}: {count:8d} ({percentage:6.2f}%)")

        except Exception as e:
            print(f"Error generating final summary: {e}")

        print("=" * 60)

    def _handle_stop_signal(self, signum: int, frame: Any) -> None:
        """Stop the running display, then hand the signal on.

        The signal reaches the handler this display replaced even when stopping
        the display fails. Once the display has given the signal back, it goes
        to the handler it was given back to; with neither, to the default
        action. When the handlers displays were given back to lead from
        display to display back to one already passed, no handler outside
        them is left to reach, and the default action runs instead.

        A delivery is known by the frame it interrupted, among the calls of
        this display's handler still running on the calling thread's stack;
        nothing is recorded, so a call that an exception ends, wherever it
        lands, leaves nothing behind. When a delivery reaches the handler
        again, it has come back through handlers that call one another (a
        display's held or given-back handler, or other code's function that
        calls a saved copy of a display's handler), and the default action
        runs. That ends a chain other code's handler would have ended itself,
        too: a handler that guards its own re-entry and calls a saved copy of
        a display's handler never sees the signal come back, and the default
        action runs before the handler it falls back to. Calls on one thread
        that pass None as the frame count as one delivery. A second signal,
        even one raised while the first is still being handed on, interrupts
        another frame and is handed on as usual, as is a call from another
        thread. Two chains are not ended: a handler that calls a display's
        handler with a new frame each time cannot be told from a second
        signal, and goes round until Python raises RecursionError; a handler
        that hands the same frame on through a new thread each time makes a
        new delivery at each hop, and goes round until no thread can be
        started.

        Args:
            signum: The signal number received.
            frame: The interrupted stack frame, as the signal module passes it.
        """
        if _already_in_hand(self, signum, frame):
            _hand_on(signal.SIG_DFL, signum, frame)
            return
        if signum in self._previous_handlers:
            previous = self._previous_handlers[signum]
        else:
            previous = self._given_back_handler(signum)
        try:
            if self.running:
                print("\n🛑 Stopping statistics display...")
                self.stop_display()
        finally:
            _hand_on(previous, signum, frame)

    def _given_back_handler(self, signum: int) -> Any:
        """Return the handler a signal this display no longer holds goes to.

        That is the handler the display last gave the signal back to, or the
        default action. When it is another display's handler that does not
        hold the signal either, that display hands it on to its own given-back
        handler, and so on; if that chain comes back to a display already in
        it, the displays' records point at each other, and the default action
        is returned instead.

        Args:
            signum: The signal number received.

        Returns:
            The handler to hand the signal on to.
        """
        handler = self._given_back_handlers.get(signum, signal.SIG_DFL)
        passed = {id(self)}
        current = handler
        while (
            getattr(current, "__func__", None)
            is LogStatisticsDisplay._handle_stop_signal
            and signum not in current.__self__._previous_handlers
        ):
            owner = current.__self__
            if id(owner) in passed:
                return signal.SIG_DFL
            passed.add(id(owner))
            current = owner._given_back_handlers.get(signum, signal.SIG_DFL)
        return handler

    def _setup_signal_handlers(self) -> None:
        """Install the stop handler on SIGINT and SIGTERM, keeping the old ones.

        A signal whose handler this display still holds is left alone, so a
        signal never passes through it twice: another handler, such as a
        second display's, was installed over it when it stopped, a restore
        failed off the main thread, or the display's loop ended on its own, so
        stop_display gave nothing back. Off the main thread nothing is
        installed. Where this display's own handler is already installed (a
        saved copy, reinstalled), the handler it last gave the signal back to,
        or the default action, is kept as the replaced one, never the display
        itself.
        """
        try:
            for signum in (signal.SIGINT, signal.SIGTERM):
                if signum in self._previous_handlers:
                    continue
                replaced = signal.signal(signum, self._handle_stop_signal)
                if replaced == self._handle_stop_signal:
                    replaced = self._given_back_handlers.get(signum, signal.SIG_DFL)
                self._previous_handlers[signum] = replaced
        except (ValueError, OSError) as exc:
            # Signal handling might not be available in all environments
            logger.debug("Statistics display signal handlers not installed: %s", exc)

    def _restore_signal_handlers(self) -> None:
        """Give each signal back to the handler this display replaced.

        A signal is given back only while this display's handler is the one
        installed. Otherwise another handler, such as a second display's, was
        installed over it and may still hand the signal on to it, so this
        display's handler stays where it is. Off the main thread the restore
        fails, and the handler stays too. The handler each signal is given back
        to is remembered, for a saved copy of this display's handler.
        """
        for signum, previous in list(self._previous_handlers.items()):
            # None is a handler set outside Python, which Python cannot
            # reinstall: the default action is the nearest
            handler = signal.SIG_DFL if previous is None else previous
            try:
                if signal.getsignal(signum) != self._handle_stop_signal:
                    continue
                signal.signal(signum, handler)
            except (ValueError, OSError) as exc:
                # Outside the main thread the handler cannot be replaced
                logger.debug("Statistics display signal handler not restored: %s", exc)
                continue
            # Recorded before the held one goes: an error between the two then
            # leaves a saved copy of this display's handler one to hand on to
            self._given_back_handlers[signum] = handler
            del self._previous_handlers[signum]

    def get_display_status(self) -> Dict[str, Any]:
        """Get current status of the display system.

        Returns:
            Dictionary containing display status information
        """
        return {
            "running": self.running,
            "display_mode": self.display_mode,
            "interval_seconds": self.interval,
            "update_count": self.update_count,
            "start_time": self.start_time,
            "last_update": self.last_update,
            # The loop of an earlier start counts while it still runs
            "thread_alive": any(loop.is_alive() for loop in self._loops),
            "auto_clear": self.auto_clear,
            "show_features": self.show_features,
            "show_performance": self.show_performance,
        }


class StatisticsDisplayManager:
    """Manager class for handling multiple display instances and configurations."""

    def __init__(self):
        """Start with no displays and no default display."""
        self.displays: Dict[str, LogStatisticsDisplay] = {}
        self.default_display: Optional[LogStatisticsDisplay] = None

    def create_display(
        self,
        name: str,
        collector: LogStatisticsCollector,
        **kwargs: Union[int, str, bool],
    ) -> LogStatisticsDisplay:
        """Create a new display instance.

        Args:
            name: Unique name for the display
            collector: Statistics collector instance
            **kwargs: Display configuration options

        Returns:
            Created display instance
        """
        display = LogStatisticsDisplay(collector, **kwargs)
        self.displays[name] = display

        if self.default_display is None:
            self.default_display = display

        return display

    def start_display(self, name: str) -> bool:
        """Start a specific display by name.

        Args:
            name: Name of display to start

        Returns:
            True if started successfully
        """
        if name in self.displays:
            return self.displays[name].start_display()
        return False

    def stop_display(self, name: str) -> None:
        """Stop a specific display by name.

        Args:
            name: Name of display to stop
        """
        if name in self.displays:
            self.displays[name].stop_display()

    def stop_all_displays(self) -> None:
        """Stop all running displays."""
        for display in self.displays.values():
            if display.running:
                display.stop_display()

    def get_display(self, name: str) -> Optional[LogStatisticsDisplay]:
        """Get a display instance by name.

        Args:
            name: Name of display to get

        Returns:
            Display instance or None if not found
        """
        return self.displays.get(name)

    def list_displays(self) -> Dict[str, Dict[str, Any]]:
        """List all displays and their status.

        Returns:
            Dictionary mapping display names to their status
        """
        return {
            name: display.get_display_status()
            for name, display in self.displays.items()
        }


# Global display manager instance
display_manager = StatisticsDisplayManager()
