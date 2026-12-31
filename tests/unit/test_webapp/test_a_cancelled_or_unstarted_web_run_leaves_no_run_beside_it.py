"""A cancelled web run, or one whose setup fails, leaves no run beside it.

When the task awaiting ``run_experiment`` is cancelled while its worker thread
runs, the thread cannot be stopped from outside.  The run therefore stays
active until that worker has ended and the run's cleanup has run after it, and
the cancel asks the worker to stop at its next checkpoint.  A Run click in the
meantime is refused, and the cleanup runs on the event loop's thread.  When the
loop has closed by the time the worker ends, the worker turns batching off and
ends the run itself.  A run cancelled before its worker starts ends at once,
and its worker never runs.  A run whose coroutine other code closes is taken as
a cancelled one.  A failure in the setup before the worker starts
(the batching or the flush timer) ends the run, so the next one is accepted,
and so does a run started with no running event loop.  A worker that raises
``SystemExit`` leaves its run active until the cleanup after it has run.

Each run here goes through the real ``asyncio.to_thread`` on a real thread.
The worker's lazy imports are patched, and ``load_experiment`` parks the
worker until the test lets it go.
"""

import asyncio
import contextlib
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Iterator, Optional
from unittest import mock

import pytest

from panther.webapp.services.experiment_service import ExperimentService

#: The longest any wait here lasts; a staged worker never parks longer.
_WAIT_S = 10.0


class _SetupFailed(BaseException):
    """The error a test makes the run's setup raise."""


class _FakeTimer:
    """A stand-in for ``app.timer`` that records whether it was cancelled."""

    def __init__(self) -> None:
        """Start uncancelled."""
        self.cancelled = False

    def cancel(self) -> None:
        """Record the cancel."""
        self.cancelled = True


class _TrackingExecutor(ThreadPoolExecutor):
    """A default executor that says when each call it runs starts and returns.

    With a gate, each call waits for the gate after it has started, so a test
    can cancel a run whose worker thread has been picked but not yet run.
    """

    def __init__(self, gate: Optional[threading.Event] = None) -> None:
        """Make a pool of four threads, with an optional gate.

        Args:
            gate: When given, each call waits until it is set.
        """
        super().__init__(max_workers=4)
        self.gate = gate
        #: Set once any call has started on a thread of the pool.
        self.started = threading.Event()
        #: One event per call, in submission order, set when the call returns.
        self.returned: list[threading.Event] = []

    def submit(self, fn, /, *args, **kwargs):
        """Submit ``fn``, recording when it starts and when it returns.

        Args:
            fn: The callable to run.
            *args: Its positional arguments.
            **kwargs: Its keyword arguments.

        Returns:
            The call's future.
        """
        returned = threading.Event()
        self.returned.append(returned)

        def call():
            self.started.set()
            try:
                if self.gate is not None:
                    self.gate.wait(_WAIT_S)
                return fn(*args, **kwargs)
            finally:
                returned.set()

        return super().submit(call)


@pytest.fixture
def service_log(caplog):
    """Capture the service's own WARNING records, whatever its propagation."""
    logger = logging.getLogger(ExperimentService.__module__)
    logger.addHandler(caplog.handler)
    caplog.set_level(logging.WARNING, logger=ExperimentService.__module__)
    yield caplog
    logger.removeHandler(caplog.handler)


async def _until(event: threading.Event) -> bool:
    """Wait on ``event`` without blocking the event loop or its executor.

    Args:
        event: The event to wait for.

    Returns:
        Whether the event was set within the wait.
    """
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=1) as pool:
        return await loop.run_in_executor(pool, event.wait, _WAIT_S)


class _Staging:
    """The patches a staged run needs, and the worker's park."""

    def __init__(self, tmp_path) -> None:
        """Write the config the worker reads and make the park.

        Args:
            tmp_path: The test's temporary directory.
        """
        self.config = tmp_path / "config.yaml"
        self.config.write_text("metadata:\n  name: staged\n")
        self.parked = threading.Event()
        self.release = threading.Event()
        self.timers: list[_FakeTimer] = []

    def load_experiment(self, *args, **kwargs):
        """Park the worker until the test releases it.

        Returns:
            A stand-in experiment config.
        """
        self.parked.set()
        self.release.wait(_WAIT_S)
        return mock.MagicMock()

    def timer(self, interval, callback) -> _FakeTimer:
        """Return a recorded ``_FakeTimer`` in place of ``app.timer``.

        Returns:
            The new timer.
        """
        timer = _FakeTimer()
        self.timers.append(timer)
        return timer

    @contextlib.contextmanager
    def patches(self) -> Iterator[None]:
        """Patch the worker's lazy imports and the flush timer.

        Yields:
            Nothing; the patches hold until the context ends.
        """
        # Imported first, so that patching their names does not go through
        # panther.core's lazy attribute lookup.
        import panther.core.experiment_manager  # noqa: F401
        import panther.core.observer.management.event_manager  # noqa: F401

        manager = mock.MagicMock()
        manager.__enter__ = mock.MagicMock(return_value=manager)
        manager.__exit__ = mock.MagicMock(return_value=False)
        manager.run_tests.return_value = True
        manager.passed_test_count = 1
        manager.failed_test_count = 0
        with (
            mock.patch("panther.config.load_experiment", self.load_experiment),
            mock.patch(
                "panther.core.experiment_manager.ExperimentManager",
                return_value=manager,
            ),
            mock.patch("panther.config.core.manager.get_config_manager"),
            mock.patch(
                "panther.core.observer.management.event_manager.get_event_manager",
                return_value=mock.MagicMock(),
            ),
            mock.patch("nicegui.app.timer", self.timer),
        ):
            yield


def _cancel_a_running_run(tmp_path, *, click_again: bool) -> dict:
    """Cancel a run while its worker is parked, then let the worker go.

    Args:
        tmp_path: The test's temporary directory.
        click_again: Whether to start a second run while the worker is parked
            after the cancel.

    Returns:
        What the test saw, by name.
    """
    staging = _Staging(tmp_path)
    service = ExperimentService()
    statuses: list[str] = []
    service.register_callbacks(on_log=lambda line: None, on_status=statuses.append)
    observer = service.web_observer
    real_disable = observer.disable_batching
    seen: dict = {"running_in_disable": [], "threads_in_disable": []}

    def disable_batching(*args, **kwargs):
        seen["running_in_disable"].append(service.is_running)
        seen["threads_in_disable"].append(threading.get_ident())
        return real_disable(*args, **kwargs)

    async def main() -> None:
        seen["loop_thread"] = threading.get_ident()
        executor = _TrackingExecutor()
        asyncio.get_running_loop().set_default_executor(executor)
        second_runs: list[asyncio.Future] = []
        try:
            run = asyncio.ensure_future(service.run_experiment(str(staging.config)))
            assert await _until(staging.parked)
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run
            seen["running_after_cancel"] = service.is_running
            seen["timers_after_cancel"] = [t.cancelled for t in staging.timers]
            if click_again:
                second_runs.append(
                    asyncio.ensure_future(service.run_experiment(str(staging.config)))
                )
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                (second,) = second_runs
                seen["second_done"] = second.done()
                seen["second_error"] = second.exception() if second.done() else None
        finally:
            staging.release.set()
            await asyncio.gather(*second_runs, return_exceptions=True)
        assert await _until(executor.returned[0])
        # The worker's last act hands the cleanup to the loop; one more turn
        # lets it run.
        await asyncio.sleep(0)
        seen["running_after_worker"] = service.is_running
        seen["timers_after_worker"] = [t.cancelled for t in staging.timers[:1]]
        seen["status_after_worker"] = service.status
        if not click_again:
            await service.run_experiment(str(staging.config))
            seen["next_status"] = service.status
            seen["running_after_next"] = service.is_running

    with (
        staging.patches(),
        mock.patch.object(observer, "disable_batching", disable_batching),
    ):
        asyncio.run(main())
    seen["statuses"] = statuses
    return seen


def test_a_run_click_while_a_cancelled_runs_worker_runs_is_refused(tmp_path):
    seen = _cancel_a_running_run(tmp_path, click_again=True)

    assert seen["running_after_cancel"] is True
    assert seen["second_done"] is True
    error = seen["second_error"]
    assert isinstance(error, RuntimeError)
    assert str(error) == "An experiment is already running"


def test_a_cancelled_run_is_cleaned_up_only_after_its_worker_ends(tmp_path):
    seen = _cancel_a_running_run(tmp_path, click_again=False)

    assert seen["timers_after_cancel"] == [False]
    assert seen["running_in_disable"][:1] == [True]
    assert seen["timers_after_worker"] == [True]
    assert seen["running_after_worker"] is False


def test_a_cancelled_runs_cleanup_runs_on_the_event_loops_thread(tmp_path):
    seen = _cancel_a_running_run(tmp_path, click_again=False)

    assert seen["threads_in_disable"][:1] == [seen["loop_thread"]]


def test_a_cancel_asks_the_worker_to_stop(tmp_path):
    seen = _cancel_a_running_run(tmp_path, click_again=False)

    assert seen["status_after_worker"] == "Stopped"


def test_the_next_run_is_accepted_once_the_cancelled_runs_worker_ends(tmp_path):
    seen = _cancel_a_running_run(tmp_path, click_again=False)

    assert seen["next_status"] == "Completed"
    assert seen["running_after_next"] is False


def _cancel_a_run_before_its_worker_starts(tmp_path) -> dict:
    """Cancel a run whose worker thread is picked but held before it runs.

    Args:
        tmp_path: The test's temporary directory.

    Returns:
        What the test saw, by name.
    """
    staging = _Staging(tmp_path)
    staging.release.set()
    service = ExperimentService()
    statuses: list[str] = []
    lines: list[str] = []
    service.register_callbacks(on_log=lines.append, on_status=statuses.append)
    seen: dict = {}

    async def main() -> None:
        gate = threading.Event()
        executor = _TrackingExecutor(gate)
        asyncio.get_running_loop().set_default_executor(executor)
        try:
            run = asyncio.ensure_future(service.run_experiment(str(staging.config)))
            assert await _until(executor.started)
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run
            seen["running_after_cancel"] = service.is_running
            seen["statuses_at_cancel"] = len(statuses)
            seen["lines_at_cancel"] = len(lines)
        finally:
            gate.set()
        assert await _until(executor.returned[0])
        await asyncio.sleep(0)
        seen["late_statuses"] = statuses[seen["statuses_at_cancel"] :]
        seen["late_lines"] = lines[seen["lines_at_cancel"] :]
        seen["running_after_worker"] = service.is_running

    with staging.patches():
        asyncio.run(main())
    return seen


def test_a_run_cancelled_before_its_worker_starts_ends_at_once(tmp_path):
    seen = _cancel_a_run_before_its_worker_starts(tmp_path)

    assert seen["running_after_cancel"] is False
    assert seen["running_after_worker"] is False


def test_a_worker_that_starts_after_its_run_was_cancelled_does_nothing(tmp_path):
    seen = _cancel_a_run_before_its_worker_starts(tmp_path)

    assert seen["late_statuses"] == []
    assert seen["late_lines"] == []


def test_a_worker_that_ends_after_the_loop_closed_still_ends_the_run(
    tmp_path, service_log
):
    """The worker ends the run and turns batching off once the loop has closed.

    An event sent while the worker is parked is held back by batching.  When
    the worker ends after the loop has closed, it delivers that event, and
    the next event is delivered at once.
    """
    staging = _Staging(tmp_path)
    service = ExperimentService()
    received: list = []
    service.web_observer.subscribe(received.append)
    held_back = mock.MagicMock()
    held_back.get_type.return_value = "staged.held_back"
    sent_after = mock.MagicMock()
    sent_after.get_type.return_value = "staged.sent_after"
    loop = asyncio.new_event_loop()
    executor = _TrackingExecutor()
    loop.set_default_executor(executor)

    with staging.patches():
        try:
            run = loop.create_task(service.run_experiment(str(staging.config)))
            assert loop.run_until_complete(_until(staging.parked))
            service.web_observer.on_event(held_back)
            received_while_parked = list(received)
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                loop.run_until_complete(run)
        finally:
            loop.close()
            staging.release.set()
            executor.shutdown(wait=True)

    assert executor.returned[0].is_set()
    assert service.is_running is False
    assert received_while_parked == []
    assert received == [held_back]
    service.web_observer.on_event(sent_after)
    assert received == [held_back, sent_after]
    assert any(
        record.levelno == logging.WARNING
        and record.getMessage().startswith(
            "Event loop closed before a cancelled run's worker ended"
        )
        for record in service_log.records
    ), service_log.records


def test_a_worker_that_raises_system_exit_keeps_its_run_active_through_cleanup(
    tmp_path,
):
    staging = _Staging(tmp_path)
    service = ExperimentService()
    observer = service.web_observer
    real_disable = observer.disable_batching
    seen: dict = {"running_in_disable": []}

    def disable_batching(*args, **kwargs):
        seen["running_in_disable"].append(service.is_running)
        return real_disable(*args, **kwargs)

    async def main() -> None:
        with pytest.raises(SystemExit):
            await service.run_experiment(str(staging.config))
        seen["running_after"] = service.is_running

    with (
        staging.patches(),
        mock.patch("panther.config.load_experiment", side_effect=SystemExit(3)),
        mock.patch.object(observer, "disable_batching", disable_batching),
    ):
        asyncio.run(main())

    assert seen["running_in_disable"] == [True]
    assert seen["running_after"] is False


def test_a_run_started_with_no_running_event_loop_is_not_left_active(tmp_path):
    staging = _Staging(tmp_path)
    service = ExperimentService()
    run = service.run_experiment(str(staging.config))

    try:
        with pytest.raises(RuntimeError, match="no running event loop"):
            run.send(None)
    finally:
        run.close()

    assert service.is_running is False


def _fail_the_setup_then_run_again(tmp_path, patch_target) -> dict:
    """Make one setup step raise ``_SetupFailed`` once, then start another run.

    Args:
        tmp_path: The test's temporary directory.
        patch_target: A function taking the service and the staging that
            returns the context manager making the step raise once.

    Returns:
        What the test saw, by name.
    """
    staging = _Staging(tmp_path)
    staging.release.set()
    service = ExperimentService()
    seen: dict = {}

    async def main() -> None:
        with pytest.raises(_SetupFailed):
            await service.run_experiment(str(staging.config))
        seen["running_after_failure"] = service.is_running
        try:
            await service.run_experiment(str(staging.config))
        except RuntimeError as error:
            seen["next_error"] = error
        else:
            seen["next_error"] = None
        seen["running_after_next"] = service.is_running

    with staging.patches(), patch_target(service, staging):
        asyncio.run(main())
    return seen


def _raise_once(real):
    """Return a callable that raises ``_SetupFailed`` once, then calls ``real``.

    Args:
        real: The callable to call after the first call.

    Returns:
        The wrapping callable.
    """
    failures = [_SetupFailed("setup failed")]

    def wrapped(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real(*args, **kwargs)

    return wrapped


def test_a_batching_setup_that_raises_ends_the_run(tmp_path):
    def enable_batching_raises_once(service, staging):
        observer = service.web_observer
        return mock.patch.object(
            observer, "enable_batching", _raise_once(observer.enable_batching)
        )

    seen = _fail_the_setup_then_run_again(tmp_path, enable_batching_raises_once)

    assert seen["running_after_failure"] is False
    assert seen["next_error"] is None
    assert seen["running_after_next"] is False


def test_a_flush_timer_setup_that_raises_ends_the_run(tmp_path):
    def timer_raises_once(service, staging):
        return mock.patch("nicegui.app.timer", _raise_once(staging.timer))

    seen = _fail_the_setup_then_run_again(tmp_path, timer_raises_once)

    assert seen["running_after_failure"] is False
    assert seen["next_error"] is None
    assert seen["running_after_next"] is False


def _end_a_cancelled_run_after_the_loop_closed(tmp_path, *, disable=None) -> dict:
    """Cancel a running run, close the loop, then let its worker end.

    Args:
        tmp_path: The test's temporary directory.
        disable: When given, called in place of the observer's
            disable_batching.

    Returns:
        What the test saw, by name.
    """
    staging = _Staging(tmp_path)
    service = ExperimentService()
    observer = service.web_observer
    real_disable = observer.disable_batching
    seen: dict = {"running_in_disable": [], "saves": 0}

    def disable_batching(*args, **kwargs):
        seen["running_in_disable"].append(service.is_running)
        if disable is not None:
            return disable()
        return real_disable(*args, **kwargs)

    def save_observer_state():
        seen["saves"] += 1

    loop = asyncio.new_event_loop()
    executor = _TrackingExecutor()
    loop.set_default_executor(executor)
    with (
        staging.patches(),
        mock.patch.object(observer, "disable_batching", disable_batching),
        mock.patch.object(service, "_save_observer_state", save_observer_state),
    ):
        try:
            run = loop.create_task(service.run_experiment(str(staging.config)))
            assert loop.run_until_complete(_until(staging.parked))
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                loop.run_until_complete(run)
        finally:
            loop.close()
            staging.release.set()
            executor.shutdown(wait=True)
    seen["timers_cancelled"] = [timer.cancelled for timer in staging.timers]
    seen["running_after"] = service.is_running
    return seen


def test_after_the_loop_closed_the_worker_leaves_the_timer_and_state_alone(
    tmp_path,
):
    """Both belong to the closed loop: no timer is cancelled, no state saved."""
    seen = _end_a_cancelled_run_after_the_loop_closed(tmp_path)

    assert seen["timers_cancelled"] == [False]
    assert seen["saves"] == 0


def test_after_the_loop_closed_batching_goes_off_before_the_run_ends(tmp_path):
    seen = _end_a_cancelled_run_after_the_loop_closed(tmp_path)

    assert seen["running_in_disable"] == [True]
    assert seen["running_after"] is False


def test_after_the_loop_closed_a_raising_disable_still_ends_the_run(
    tmp_path, service_log
):
    def disable_raises():
        raise RuntimeError("disable failed")

    seen = _end_a_cancelled_run_after_the_loop_closed(tmp_path, disable=disable_raises)

    assert seen["running_after"] is False
    assert any(
        record.levelno == logging.WARNING
        and record.getMessage()
        == "Failed to turn batching off after the event loop closed"
        for record in service_log.records
    ), service_log.records


def test_after_the_loop_closed_a_base_exception_from_disable_still_ends_the_run(
    tmp_path,
):
    def disable_raises():
        raise _SetupFailed()

    seen = _end_a_cancelled_run_after_the_loop_closed(tmp_path, disable=disable_raises)

    assert seen["running_after"] is False


def _throw(coroutine) -> None:
    """Throw an error that is no cancel into the coroutine, which passes it on."""
    with pytest.raises(ValueError, match="thrown in"):
        coroutine.throw(ValueError("thrown in"))


@pytest.mark.parametrize(
    "end", (lambda coroutine: coroutine.close(), _throw), ids=("close", "throw")
)
def test_a_run_ended_from_outside_stays_active_until_its_worker_ends(tmp_path, end):
    """A close or a throw is taken as a cancel is: no second run starts beside it."""
    staging = _Staging(tmp_path)
    service = ExperimentService()
    seen: dict = {}

    async def main() -> None:
        executor = _TrackingExecutor()
        asyncio.get_running_loop().set_default_executor(executor)
        coroutine = service.run_experiment(str(staging.config))
        try:
            coroutine.send(None)
            assert await _until(staging.parked)
            end(coroutine)
            seen["running_after_close"] = service.is_running
            seen["stop_after_close"] = service.stop_requested
            seen["timers_after_close"] = [t.cancelled for t in staging.timers]
            with pytest.raises(RuntimeError, match="already running"):
                await service.run_experiment(str(staging.config))
        finally:
            staging.release.set()
        assert await _until(executor.returned[0])
        # The worker's last act hands the cleanup to the loop; one more turn
        # lets it run.
        await asyncio.sleep(0)
        seen["running_after_worker"] = service.is_running
        seen["timers_after_worker"] = [t.cancelled for t in staging.timers]
        seen["status_after_worker"] = service.status
        await service.run_experiment(str(staging.config))
        seen["next_status"] = service.status

    with staging.patches():
        asyncio.run(main())

    assert seen == {
        "running_after_close": True,
        "stop_after_close": True,
        "timers_after_close": [False],
        "running_after_worker": False,
        "timers_after_worker": [True],
        "status_after_worker": "Stopped",
        "next_status": "Completed",
    }


def test_a_closed_runs_worker_that_ends_after_the_loop_closed_ends_the_run(tmp_path):
    staging = _Staging(tmp_path)
    service = ExperimentService()
    loop = asyncio.new_event_loop()
    executor = _TrackingExecutor()
    loop.set_default_executor(executor)
    coroutine = service.run_experiment(str(staging.config))

    async def start_and_close() -> None:
        coroutine.send(None)
        assert await _until(staging.parked)
        coroutine.close()

    with staging.patches():
        try:
            loop.run_until_complete(start_and_close())
            running_after_close = service.is_running
        finally:
            loop.close()
            staging.release.set()
            executor.shutdown(wait=True)

    assert running_after_close is True
    assert service.is_running is False


def test_a_worker_queued_when_its_coroutine_is_closed_never_runs(tmp_path):
    """A close before the worker starts ends the run; the worker does nothing."""
    staging = _Staging(tmp_path)
    staging.release.set()
    service = ExperimentService()
    statuses: list[str] = []
    service.register_callbacks(on_log=lambda line: None, on_status=statuses.append)
    seen: dict = {}

    async def main() -> None:
        gate = threading.Event()
        executor = _TrackingExecutor(gate)
        asyncio.get_running_loop().set_default_executor(executor)
        coroutine = service.run_experiment(str(staging.config))
        try:
            coroutine.send(None)
            assert await _until(executor.started)
            coroutine.close()
            seen["running_after_close"] = service.is_running
            seen["statuses_at_close"] = len(statuses)
        finally:
            gate.set()
        assert await _until(executor.returned[0])
        await asyncio.sleep(0)
        seen["late_statuses"] = statuses[seen["statuses_at_close"] :]
        seen["running_after_worker"] = service.is_running

    with staging.patches():
        asyncio.run(main())

    assert seen["running_after_close"] is False
    assert seen["late_statuses"] == []
    assert seen["running_after_worker"] is False
