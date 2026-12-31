"""ExperimentService -- experiment lifecycle management for the web UI.

This module bridges the gap between PANTHER's synchronous, blocking
ExperimentManager (PANTHER's central orchestrator that drives the
four-phase execution model: initialization, plugin loading, environment
deployment, and test execution) and the asynchronous NiceGUI event loop
that powers the web interface.

The core challenge is that experiment execution is CPU- and I/O-bound work
that can run for minutes (or longer when Docker builds are involved), while
NiceGUI requires the main asyncio event loop to remain responsive for UI
updates.  ExperimentService solves this by running the experiment in a
background thread via ``asyncio.to_thread`` and streaming status updates
and log lines back to the UI through registered callbacks.

Threading model:
    - The NiceGUI event loop runs on the **main thread**.
    - ``run_experiment`` is an ``async`` method called from the main thread;
      it offloads the actual work to a **background thread**.
    - Callbacks (``on_log``, ``on_status``) are invoked from the background
      thread.  UI components that receive these callbacks must handle
      cross-thread safety (e.g. via ``ui.notify`` or NiceGUI's built-in
      client-context wrappers).
    - A ``threading.Lock`` guards the ``_running``, ``_stop_requested`` and
      ``_tests_running`` flags, the log buffer and the callback lists.
      ``_running`` prevents concurrent experiment launches.  It is cleared
      when a run's cleanup ends, on the event loop's thread, or, when the
      run's coroutine is closed while no worker of it runs, on the thread
      that closes it.  One exception: when a run is cancelled or closed while
      its worker runs and the event loop has closed by the time that worker
      ends, the background thread turns batching off and clears it, with no
      timer cancelled and no observer state saved.

State management:
    A module-level singleton (accessed via ``get_experiment_service()``)
    persists in-memory log lines and status across page navigations within
    the same server process.  WebObserver GUI state can optionally be
    persisted to NiceGUI's ``app.storage.general`` between runs.
"""

import asyncio
import logging
import threading
from collections import deque
from typing import Callable, Optional

from panther.core.events.base.event_base import BaseEvent
from panther.webapp.infra.web_observer import WebObserver

logger = logging.getLogger(__name__)

# The status from just before the first test until the manager's reports are
# written; ``ExperimentService.tests_running`` says whether tests run
RUNNING_TESTS_STATUS = "Running tests..."


class _StopRequested(Exception):
    """Sentinel exception raised in the background thread when the user requests a stop.

    This is caught inside the worker's ``_work`` (in
    ``ExperimentService.run_experiment``) to cleanly abort the experiment
    without propagating to the caller.
    """

    pass


class ExperimentService:
    """Async wrapper around ExperimentManager for use in the NiceGUI web interface.

    Wraps ExperimentManager (PANTHER's central orchestrator) to manage the
    full lifecycle of an experiment run from the web
    UI's perspective: loading the YAML config, instantiating the
    ExperimentManager, running tests in a background thread, streaming log
    lines and status updates to registered UI callbacks, and handling
    user-initiated stops.

    The singleton pattern is enforced by the module-level factory function
    ``get_experiment_service()``.  Because only one instance exists per
    server process, its in-memory log buffer and status string survive
    page navigations -- a user who leaves and returns to the experiment
    page will see the accumulated output.

    Threading model:
        - ``run_experiment`` is ``async`` but delegates blocking work to a
          background thread via ``asyncio.to_thread``.
        - ``_emit_log`` and ``_emit_status`` are called from the background
          thread; registered callbacks must be thread-safe.
        - ``_lock`` (a ``threading.Lock``, not re-entrant) serialises access
          to the ``_running``, ``_stop_requested`` and ``_tests_running``
          flags, the log buffer and the callback lists.  Callbacks are called
          outside it.

    Attributes:
        status: Current human-readable execution status (e.g. ``"Idle"``,
            ``"Running tests..."``, ``"Completed"``,
            ``"Failed: 1 of 2 tests failed"``).
        log_lines: Snapshot list of collected log line strings.
        config_path: Filesystem path of the currently loaded experiment
            config YAML.
        is_running: Whether a run is active: True from ``run_experiment``'s
            start until the end of its cleanup when the run returns, raises,
            is cancelled or is closed.  A run whose awaiting task is
            cancelled, or whose coroutine is closed, while its worker runs
            stays active until that worker has ended and the cleanup after it
            has run, or, when the event loop has closed by then, until that
            worker ends, with batching turned off but no timer cancelled and
            no state saved.
        stop_requested: Whether a run is active that was asked to stop.
        tests_running: Whether an active run is at its tests: not yet while
            it is set up, and no longer while its reports are written.
        web_observer: The ``WebObserver`` instance used for event bridging.

    Example::

        svc = get_experiment_service()
        svc.register_callbacks(on_log=print, on_status=print)
        await svc.run_experiment("experiment-config/base/my_config.yaml")
    """

    def __init__(self):
        """Initialise internal state and create the WebObserver."""
        self._lock = threading.Lock()
        self._running = False
        self._stop_requested = False
        self._tests_running = False
        self._log_lines: deque[str] = deque(maxlen=10000)
        self._max_log_lines: int = 10000
        self._status: str = "Idle"
        self._config_path: str = ""
        self._log_callbacks: list[Callable[[str], None]] = []
        self._status_callbacks: list[Callable[[str], None]] = []
        self._web_observer = WebObserver()

        # Restore observer state from NiceGUI app storage if available
        self._try_restore_observer_state()
        logger.debug("ExperimentService initialized")

    @property
    def status(self) -> str:
        """Current human-readable execution status string.

        Typical values: ``"Idle"``, ``"Loading config..."``,
        ``"Initializing..."``, ``"Running tests..."``, ``"Completed"``
        (every test passed), ``"Failed: <f> of <n> tests failed"`` (any test
        failed), ``"Stopped"``, or ``"Error: <message>"``.  A bare
        ``"Failed"`` ends a run that counted no test and did not pass.
        """
        return self._status

    @property
    def log_lines(self) -> list[str]:
        """Return a shallow copy of the accumulated log-line buffer.

        The copy is taken under the lock, so a line the worker thread appends
        meanwhile cannot change the buffer while it is copied.  The buffer is
        capped at ``_max_log_lines`` (default 10 000); older entries are
        evicted in FIFO order.
        """
        with self._lock:
            return list(self._log_lines)

    @property
    def config_path(self) -> str:
        """Filesystem path to the YAML config used by the current (or last) run."""
        return self._config_path

    def register_callbacks(
        self,
        on_log: Callable[[str], None],
        on_status: Callable[[str], None],
    ):
        """Register a pair of UI callbacks for live log and status streaming.

        Callbacks are invoked from the **background thread** that runs the
        experiment.  If the callback updates NiceGUI UI elements, it must
        be wrapped with the appropriate client-context guard (e.g.
        ``client.connected``).

        Multiple callback pairs may be registered (e.g. one per connected
        browser tab).

        Args:
            on_log: Called with each new log line string.
            on_status: Called with the new status string whenever the
                execution phase changes.
        """
        with self._lock:
            self._log_callbacks.append(on_log)
            self._status_callbacks.append(on_status)
        logger.debug("Registered UI callbacks")

    def unregister_callbacks(
        self,
        on_log: Callable[[str], None],
        on_status: Callable[[str], None],
    ):
        """Remove a previously registered callback pair.

        Should be called when a browser tab's client is deleted to avoid
        leaking references; a tab that only lost its connection can come back
        to its client.  Silently ignores callbacks that are not currently
        registered.

        Args:
            on_log: The log callback to remove.
            on_status: The status callback to remove.
        """
        with self._lock:
            try:
                self._log_callbacks.remove(on_log)
            except ValueError:
                pass
            try:
                self._status_callbacks.remove(on_status)
            except ValueError:
                pass
        logger.debug("Unregistered UI callbacks")

    def _emit_log(self, line: str):
        """Append a line to the buffer and notify all log callbacks.

        The append and the copy of the callback list happen under the lock;
        the callbacks are called outside it.
        """
        with self._lock:
            self._log_lines.append(line)
            cbs = list(self._log_callbacks)
        for cb in cbs:
            try:
                cb(line)
            except Exception:
                logger.warning("Log callback failed", exc_info=True)

    def _emit_status(self, s: str):
        """Update the status string and notify all status callbacks."""
        self._status = s
        with self._lock:
            cbs = list(self._status_callbacks)
        for cb in cbs:
            try:
                cb(s)
            except Exception:
                logger.warning("Status callback failed", exc_info=True)

    async def run_experiment(
        self,
        config_path: str,
    ):
        """Load a PANTHER experiment config and execute it in a background thread.

        This is the main entry point for the web UI's "Run" button.  The
        method performs the following steps:

        1. Under the lock, mark the run active and clear any earlier stop
           request, so a Stop clicked before this run is forgotten; then
           clear the log buffer, under the lock again, and record
           ``config_path``.
           The status is not reset: it keeps the previous run's last value
           until the worker sends ``"Loading config..."``.
        2. Enable event batching on the ``WebObserver`` and start a timer
           of NiceGUI's app to periodically flush batched events.  It
           belongs to no tab, so it goes on when the tab that clicked Run
           is closed or loaded anew.
        3. Offload the blocking work to a background thread via
           ``asyncio.to_thread``:
           a. Load the experiment from the YAML config, then its global
              settings with ``load_global_config``: a global section the file
              leaves out takes its defaults, the seven environment variables
              ``GlobalConfigBuilder`` maps (``PANTHER_FAST_FAIL`` is one)
              override the file, and a global section the loader refuses,
              such as a null one, ends the run with an error, also when such
              a variable sets a value in it.  When the ``metrics`` section is
              enabled, start the experiment's metrics collector.
           b. Instantiate ``ExperimentManager`` (PANTHER's four-phase
              orchestrator) as a context manager.  Its cleanup finalizes the
              metrics collector; when building the manager raises, the
              worker finalizes the collector itself, so its sampling thread
              stops.
           c. Register the ``WebObserver`` with the global
              ``EventManager`` so that all core events are forwarded to
              the UI.  It is unregistered however the steps after it end,
              and also when registering it or subscribing to it raises.  Its
              last batch is then delivered and this run's subscription
              removed, each also when the step before it raised; an error of
              theirs ends the run only when the run had none of its own.
           d. Call ``manager.initialize_experiments`` and
              ``manager.run_tests``.
           e. At each stage, check for a user-requested stop.  While the
              tests run, the manager asks before each test and replay: the one
              at work ends as it would, no further one starts, and the manager
              ends the run as after a Ctrl-C.
        4. On completion (or error), the worker updates the status: from the
           manager's test counts, "Completed" when every test passed and
           "Failed: <f> of <n> tests failed" when any test failed, though
           others passed; a run that counted no test ends "Completed" when
           ``run_tests`` returned True and "Failed" otherwise.  The log line
           after it says the same.
        5. Cancel the flush timer, turn batching off and save the observer
           state; only then mark the run inactive.  This holds when the run
           returns, raises, is cancelled or is closed: a failure in step 2
           runs this cleanup too, and so does a cancel or a close (below),
           unless the event loop has closed before the worker of a cancelled
           or closed run ends.

        Only one experiment may run at a time.  Calling this method while
        another run is active raises ``RuntimeError``; that includes the gap
        between the other run's worker returning and its cleanup in step 5,
        which itself has no await.  When the task awaiting this method is
        cancelled, or other code closes this coroutine (``GeneratorExit``),
        the exception is re-raised at once, but a worker thread that has
        started cannot be stopped from outside, so the run stays active while
        it runs: the cancel or close requests a stop, as the Stop button
        does, and the worker ends at its next stop check.  The cleanup then
        runs on the event loop.  When the loop has closed by then, the worker
        thread itself turns batching off and marks the run inactive as it
        ends; no timer is cancelled and no state is saved, since both belong
        to the loop.  A worker that has not started when the cancel or close
        arrives never runs, and the cleanup runs at once.

        Args:
            config_path: Filesystem path to the experiment config YAML
                file.

        Raises:
            RuntimeError: If an experiment is already running, or when no
                event loop is running.
        """
        # Before the run is marked active: with no running loop this raises,
        # and no run is left active with no cleanup to end it.
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._running:
                raise RuntimeError("An experiment is already running")
            self._running = True
            self._stop_requested = False
        # A local, not an attribute: the cleanup below cancels this run's
        # timer and no other.
        batch_timer = None
        # This run's worker, read and written only under the lock.  "phase"
        # goes from "queued" to "running" when the worker thread starts and
        # to "ended" when it returns.  When the wait for it ends before it does
        # (a cancel, or a close of the coroutine), "abandoned" is set for a
        # worker that has not started, which then never runs, or "hand_back"
        # for a running one, which then hands the cleanup to the loop as it
        # ends.
        worker = {"phase": "queued", "abandoned": False, "hand_back": False}
        try:
            with self._lock:
                self._log_lines.clear()
            self._config_path = config_path
            logger.info("Starting experiment run with config: %s", config_path)

            # Enable event batching for the duration of the experiment
            self._web_observer.enable_batching(500)
            try:
                from nicegui import app
            except ImportError:
                # Outside NiceGUI context (e.g. in tests)
                batch_timer = None
            else:
                try:
                    # Not ui.timer: that one ends with the client of the tab
                    # that clicked Run, and every tab needs these events
                    batch_timer = app.timer(
                        self._web_observer.batch_interval_ms / 1000,
                        self._web_observer._flush_batch,
                    )
                except Exception:
                    logger.error("Failed to create batch timer", exc_info=True)
                    batch_timer = None
        except BaseException:
            self._end_run(batch_timer)
            raise

        def _run():
            with self._lock:
                if worker["abandoned"]:
                    return
                worker["phase"] = "running"
            try:
                _work()
            finally:
                with self._lock:
                    worker["phase"] = "ended"
                    hand_back = worker["hand_back"]
                if hand_back:
                    try:
                        # The loop can close between this call's closed check
                        # and its enqueue, or stop before it runs the enqueued
                        # cleanup and then close; the cleanup then never runs,
                        # and the run stays active with batching on.  A
                        # process shutdown, or a loop stopped and closed by
                        # hand, reaches this.
                        loop.call_soon_threadsafe(self._end_run, batch_timer)
                    except RuntimeError:
                        # The event loop has closed: nothing can run the
                        # cleanup there.  Turn batching off, which flushes the
                        # buffer here, as each event is delivered on this
                        # thread once batching is off; the timer and the
                        # observer state are the loop's, so leave them.
                        logger.warning(
                            "Event loop closed before a cancelled run's worker "
                            "ended; turning batching off and marking the run "
                            "inactive, with no timer cancelled and no observer "
                            "state saved",
                            exc_info=True,
                        )
                        try:
                            self._web_observer.disable_batching()
                        except Exception:
                            logger.warning(
                                "Failed to turn batching off after the event "
                                "loop closed",
                                exc_info=True,
                            )
                        finally:
                            with self._lock:
                                self._running = False

        def _work():
            def _is_stop_requested():
                with self._lock:
                    return self._stop_requested

            def _check_stop():
                if _is_stop_requested():
                    raise _StopRequested()

            try:
                import yaml as _yaml

                from panther.config import load_experiment
                from panther.config.core.manager import get_config_manager
                from panther.core.experiment_manager import ExperimentManager

                # Only the imports above come before this status.  If one
                # raises, "Error: ..." is the run's only status (its log also
                # gets "ERROR: ..."), so no tab resets on this run; a broken
                # install fails the next run's imports the same way.
                self._emit_status("Loading config...")

                # 1. Load experiment config (tests, services, protocols)
                experiment_config = load_experiment(
                    config_path, validate=True, auto_fix=True
                )

                # 2. Load the global settings as panther run does.  Right after
                # load_experiment, on the manager it uses and with the same
                # path: a load in between, or another manager, would warn
                # about the file's unknown sections a second time
                global_config = get_config_manager().load_global_config(config_path)

                # 3. Load the raw YAML for the experiment's name: a metadata
                # section without a name would load with the model's default
                # name
                with open(config_path) as f:
                    config_dict = _yaml.safe_load(f)
                if not isinstance(config_dict, dict):
                    config_dict = {}

                _check_stop()

                logger.info("Experiment config loaded, initializing ExperimentManager")
                self._emit_status("Initializing...")
                self._emit_log(f"Loaded config from {config_path}")

                from panther.core.observer.management.event_manager import (
                    get_event_manager,
                )

                experiment_name = (config_dict.get("metadata") or {}).get(
                    "name"
                ) or "web_experiment"
                # The metrics section starts the experiment's collector; the
                # manager's cleanup exports and stops it
                metrics_collector = global_config.metrics.start_collector(
                    experiment_name, global_config.paths.output_dir
                )

                # The manager's cleanup finalizes the collector; until a
                # manager is built to take it over, the finally below does
                manager = None
                try:
                    # 4. Use context manager for proper cleanup
                    with ExperimentManager(
                        global_config=global_config,
                        experiment_name=experiment_name,
                        metrics_collector=metrics_collector,
                    ) as manager:
                        event_manager = get_event_manager()
                        # Set before the try, so that the cleanup removes a
                        # subscription only once subscribe has returned one,
                        # and the error of a subscribe that raises is the one
                        # the run ends with.
                        subscription = None
                        work_done = False

                        try:
                            # Register web observer with EventManager as
                            # global observer, inside the try that
                            # unregisters it
                            event_manager.register_observer(self._web_observer)
                            subscription = self._web_observer.subscribe(self._on_event)

                            # 5. Initialize experiments (populates test_cases!)
                            manager.initialize_experiments(experiment_config)

                            _check_stop()

                            self._emit_status(RUNNING_TESTS_STATUS)
                            with self._lock:
                                self._tests_running = True
                            try:
                                success = manager.run_tests(
                                    stop_requested=_is_stop_requested
                                )
                            except KeyboardInterrupt:
                                # How the manager ends a run it was asked to stop
                                _check_stop()
                                raise
                            finally:
                                with self._lock:
                                    self._tests_running = False
                            # Any failed test fails the run, though another
                            # passed
                            passed = manager.passed_test_count
                            failed = manager.failed_test_count
                            if failed > 0:
                                total = passed + failed
                                status = f"Failed: {failed} of {total} tests failed"
                            elif passed > 0:
                                status = "Completed"
                            else:
                                # No test counted: the run's own result decides
                                status = "Completed" if success else "Failed"
                            logger.info(
                                "Experiment run finished (success=%s) for config: %s",
                                status == "Completed",
                                config_path,
                            )

                            _check_stop()
                            work_done = True
                        finally:
                            self._detach_observer(
                                event_manager, subscription, raise_error=work_done
                            )
                finally:
                    if metrics_collector is not None and manager is None:
                        metrics_collector.finalize()

                self._emit_status(status)
                if status == "Completed":
                    self._emit_log("Experiment succeeded")
                else:
                    # "Experiment failed", with the counts when the status has them
                    self._emit_log("Experiment failed" + status.removeprefix("Failed"))

            except _StopRequested:
                self._emit_log("Experiment stopped by user")
                self._emit_status("Stopped")
            except Exception as e:
                logger.error("Experiment error: %s", e, exc_info=True)
                self._emit_log(f"ERROR: {e}")
                self._emit_status(f"Error: {e}")

        try:
            await asyncio.to_thread(_run)
        finally:
            # A finally, not a handler of CancelledError: a close of the
            # coroutine arrives as GeneratorExit.  The worker has ended here
            # unless the wait for it was cut short.
            with self._lock:
                handed_back = worker["phase"] == "running"
                if handed_back:
                    # The thread cannot be stopped from outside: ask it to
                    # stop, and let it end the run when it returns.
                    worker["hand_back"] = True
                    self._stop_requested = True
                elif worker["phase"] == "queued":
                    worker["abandoned"] = True
            if not handed_back:
                self._end_run(batch_timer)

    def _detach_observer(self, event_manager, subscription, *, raise_error: bool):
        """Take the web observer off a run whose work has ended.

        Unregisters the observer from the event manager, delivers its last
        batch and removes the run's subscription.  Each step runs also when
        one before it raised: a subscription left behind would give the next
        run's log each of its events twice.

        Args:
            event_manager: The event manager the observer was registered with.
            subscription: The run's subscription, or ``None`` when subscribing
                did not return one.
            raise_error: Whether the first error of these steps ends the run.
                False when the run's work raised: its own error, or the stop it
                was asked for, then stays the one the run ends with.  An error
                that is not raised is logged at WARNING.

        Raises:
            BaseException: The first error of the three steps, when
                ``raise_error`` is true.
        """
        steps = [
            (
                "unregister the web observer",
                lambda: event_manager.unregister_observer(self._web_observer),
            ),
            # Deliver the last partial batch while this run's subscription
            # still receives it.  A timer flush already in flight when this
            # runs may still be delivering this run's last events after the
            # unsubscribe below, so the service's log can miss them, and page
            # handlers can run on this thread and on the event loop at the same
            # time.
            ("deliver the last events", self._web_observer._flush_batch),
        ]
        if subscription is not None:
            steps.append(
                (
                    "remove the run's subscription",
                    lambda: self._web_observer.unsubscribe(subscription),
                )
            )
        first_error = None
        for what, step in steps:
            try:
                step()
            except BaseException as e:
                if raise_error and first_error is None:
                    first_error = e
                else:
                    logger.warning("Failed to %s after a run", what, exc_info=True)
        if first_error is not None:
            raise first_error

    def _end_run(self, batch_timer):
        """Run a run's cleanup, then mark the run inactive.

        Cancels the run's flush timer, turns batching off and saves the
        observer state; the run is marked inactive even when one of these
        raises.  It has no await, so it can also run as a plain event-loop
        callback, as it does when the worker of a cancelled or closed run
        hands it back.

        Args:
            batch_timer: The run's flush timer, or ``None`` when it has none.
        """
        try:
            # Stop batch timer and flush remaining events
            if batch_timer is not None:
                try:
                    batch_timer.cancel()
                except Exception:
                    logger.warning("Failed to cancel batch timer", exc_info=True)
            self._web_observer.disable_batching()

            # Persist observer state
            self._save_observer_state()
        finally:
            # The run stays active until its cleanup ends.  The cleanup
            # has no await, so the window this closes lies between the
            # worker's return and run_experiment resuming to the cleanup:
            # a Run click in it is refused rather than having its batching
            # turned off by this cleanup.
            with self._lock:
                self._running = False

    def _try_restore_observer_state(self):
        """Restore WebObserver gui_state from NiceGUI app storage if available."""
        try:
            from nicegui import app
        except ImportError:
            return
        try:
            saved = app.storage.general.get("web_observer_state")
            if saved:
                self._web_observer.restore_state(saved)
        except Exception:
            logger.warning("Failed to restore observer state", exc_info=True)

    def _save_observer_state(self):
        """Persist WebObserver gui_state to NiceGUI app storage."""
        try:
            from nicegui import app
        except ImportError:
            return
        try:
            app.storage.general["web_observer_state"] = self._web_observer.save_state()
        except Exception:
            logger.warning("Failed to save observer state", exc_info=True)

    def stop(self):
        """Request a graceful stop of the currently running experiment.

        Sets the ``_stop_requested`` flag under the lock.  The background
        thread checks this flag at defined checkpoints and raises
        ``_StopRequested`` to unwind cleanly.  While the tests run, the
        checkpoints lie between two tests or replays: the one at work is not
        interrupted, however long it takes.  This method returns
        immediately -- it does not wait for the experiment to actually
        terminate.
        """
        with self._lock:
            self._stop_requested = True
        logger.info("Experiment stop requested")

    @property
    def stop_requested(self) -> bool:
        """Whether a run is active that was asked to stop.

        The Stop button asks for it, and so does a cancel of the task that
        awaits ``run_experiment``, or a close of its coroutine.
        """
        with self._lock:
            return self._running and self._stop_requested

    @property
    def tests_running(self) -> bool:
        """Whether an active run is at its tests, so that a stop waits for one.

        True only while the manager's ``run_tests`` runs.  The status
        "Running tests..." lasts longer: until the reports are written.
        """
        with self._lock:
            return self._running and self._tests_running

    def _on_event(self, event: BaseEvent):
        """Log each PANTHER core event to the log callbacks.

        No event sets the status: the worker sets it once the run ends, from
        the manager's test counts or the error that stopped the run, so an
        experiment.completed or experiment.failed event leaves it as it is.
        """
        event_type = event.get_type()
        self._emit_log(f"[{event_type}] {event}")

    @property
    def web_observer(self) -> WebObserver:
        """The ``WebObserver`` used to bridge core events to the UI.

        Exposed so that UI components can subscribe to events directly or
        access the event history and GUI state counters.
        """
        return self._web_observer

    @property
    def is_running(self) -> bool:
        """Whether a run is active.

        True from ``run_experiment``'s start until the end of its cleanup when
        the run returns, raises, is cancelled or is closed.  When the task
        awaiting ``run_experiment`` is cancelled, or its coroutine is closed,
        while the run's worker runs, it stays True until that worker has ended
        and the cleanup after it has run, or, when the event loop has closed
        by then, until that worker ends; batching is then turned off, but no
        timer is cancelled and no observer state is saved.  When the loop
        stops before it runs that cleanup, and is then closed, it stays True,
        and batching stays on.
        """
        with self._lock:
            return self._running


_instance: Optional[ExperimentService] = None
_instance_lock = threading.Lock()


def get_experiment_service() -> ExperimentService:
    """Return the module-level singleton ``ExperimentService`` instance.

    The singleton is lazily created on first call and persists for the
    lifetime of the server process.  This ensures that log buffers and
    execution state survive NiceGUI page navigations.

    Returns:
        The shared ``ExperimentService`` instance.
    """
    global _instance
    if _instance is None:
        with _instance_lock:
            if _instance is None:
                _instance = ExperimentService()
    return _instance
