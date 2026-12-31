"""A Run click before the last run's cleanup is refused.

``run_experiment`` cancels the run's batch-flush timer, turns batching off and
saves the observer state after its worker returns.  That cleanup has no await,
so nothing else runs on the event loop while it runs: the window lies between
the worker's return and ``run_experiment`` resuming to its cleanup.  The run
stays active until its cleanup ends, so a second run started in that window is
refused: it cannot have its batching turned off by the first run's cleanup.  A
run started after the cleanup keeps its batching while its worker runs, and a
cleanup that raises still ends the run.  The worker's own cleanup is checked
too: when the web observer's ``subscribe`` or its registration raises, the
observer is unregistered from the event manager and the run ends with that
error.  Each step of that cleanup runs also when one before it raised, and the
run ends with the first error, its own before the cleanup's.
"""

import asyncio
from unittest import mock

import pytest

import panther.webapp.services.experiment_service as experiment_service
from panther.core.events.step.events import StepExecutionStartedEvent
from panther.webapp.services.experiment_service import ExperimentService


class FakeTimer:
    """A stand-in for ``app.timer`` that records whether it was cancelled."""

    def __init__(self) -> None:
        """Start uncancelled."""
        self.cancelled = False

    def cancel(self) -> None:
        """Record the cancel."""
        self.cancelled = True


class CleanupFailed(Exception):
    """The error a test makes the cleanup raise."""


class SubscribeFailed(Exception):
    """The error a test makes the web observer's ``subscribe`` raise."""


class RecordingEventManager:
    """A stand-in for the global ``EventManager`` that lists who is registered."""

    def __init__(self) -> None:
        """Start with no observer registered."""
        self.registered: list = []

    def register_observer(self, observer, *args, **kwargs) -> None:
        """Record the observer as registered."""
        self.registered.append(observer)

    def unregister_observer(self, observer, *args, **kwargs) -> None:
        """Forget every registration of the observer."""
        self.registered = [kept for kept in self.registered if kept is not observer]


def fake_timer(interval, callback) -> FakeTimer:
    """Return a fresh ``FakeTimer`` in place of ``app.timer``."""
    return FakeTimer()


@pytest.fixture
def seen(tmp_path):
    """Run one experiment and start a second one as soon as its worker returns.

    The first run's worker runs on a real thread and fails fast on a config
    file that does not exist.  Once it has returned, and before
    ``run_experiment`` goes on to its cleanup, a second run is started and
    given two turns of the event loop.  A second run that is accepted parks in
    its worker until the first run has ended, and is then let go.
    """
    timers: list[FakeTimer] = []
    service = ExperimentService()
    seen: dict = {"timers": timers}
    real_to_thread = asyncio.to_thread

    def recording_timer(interval, callback):
        timer = FakeTimer()
        timers.append(timer)
        return timer

    async def main() -> None:
        release = asyncio.Event()
        workers = []
        # Bound before the try, so that the finally awaits every second run
        # started, even when the first run fails.
        second_runs: list[asyncio.Future] = []

        async def fake_to_thread(worker, *args, **kwargs):
            workers.append(worker)
            if len(workers) > 1:
                await release.wait()
                return None
            await real_to_thread(worker)
            seen["running_after_first_worker"] = service.is_running
            second_runs.append(
                asyncio.ensure_future(
                    service.run_experiment(str(tmp_path / "second-missing.yaml"))
                )
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return None

        with (
            mock.patch.object(experiment_service.asyncio, "to_thread", fake_to_thread),
            mock.patch("nicegui.app.timer", recording_timer),
        ):
            try:
                await service.run_experiment(str(tmp_path / "first-missing.yaml"))
                (second,) = second_runs
                seen["second_done"] = second.done()
                seen["second_error"] = second.exception() if second.done() else None
                seen["running_after_first_run"] = service.is_running
            finally:
                release.set()
                await asyncio.gather(*second_runs, return_exceptions=True)

    asyncio.run(main())
    return seen


def test_the_run_is_still_active_when_its_worker_returns(seen):
    assert seen["running_after_first_worker"] is True


def test_a_second_run_after_the_worker_returns_is_refused(seen):
    assert seen["second_done"] is True
    error = seen["second_error"]
    assert isinstance(error, RuntimeError)
    assert str(error) == "An experiment is already running"


def test_the_run_cancels_its_own_timer_and_no_other_is_made(seen):
    assert [timer.cancelled for timer in seen["timers"]] == [True]


def test_the_run_is_inactive_once_it_has_ended(seen):
    assert seen["running_after_first_run"] is False


def test_no_run_has_its_batching_turned_off_while_its_worker_runs(tmp_path):
    """Record the observer's batching calls across three Run clicks.

    Run 1's worker runs on a real thread.  After it returns, and before
    ``run_experiment`` resumes to its cleanup, run 2 is started; a run 2 that
    is accepted parks before its worker until run 3's ``run_experiment`` has
    returned or raised.  Run 3 starts the moment run 1's ``run_experiment``
    returns, with no await in between.  Each accepted run calls
    ``enable_batching`` and then its worker, so the n-th ``enable_batching``
    call and the n-th worker belong to the n-th accepted run.
    """
    service = ExperimentService()
    observer = service.web_observer
    real_enable = observer.enable_batching
    real_disable = observer.disable_batching
    real_to_thread = asyncio.to_thread
    calls: list[tuple] = []
    outcomes: dict = {}

    def enable_batching(*args, **kwargs):
        calls.append(("enable",))
        return real_enable(*args, **kwargs)

    def disable_batching(*args, **kwargs):
        calls.append(("disable",))
        return real_disable(*args, **kwargs)

    async def main() -> None:
        release = asyncio.Event()
        first_returned = asyncio.Event()
        second_runs: list[asyncio.Future] = []
        workers = []

        async def fake_to_thread(worker, *args, **kwargs):
            workers.append(worker)
            number = len(workers)
            calls.append(("worker start", number))
            if number > 1 and not first_returned.is_set():
                await release.wait()
            try:
                await real_to_thread(worker)
            finally:
                calls.append(("worker end", number))
            if number == 1:
                second_runs.append(
                    asyncio.ensure_future(
                        service.run_experiment(str(tmp_path / "second-missing.yaml"))
                    )
                )
                await asyncio.sleep(0)
                await asyncio.sleep(0)
            return None

        with (
            mock.patch.object(experiment_service.asyncio, "to_thread", fake_to_thread),
            mock.patch("nicegui.app.timer", fake_timer),
            mock.patch.object(observer, "enable_batching", enable_batching),
            mock.patch.object(observer, "disable_batching", disable_batching),
        ):
            try:
                await service.run_experiment(str(tmp_path / "first-missing.yaml"))
                calls.append(("returned", 1))
                first_returned.set()
                try:
                    await service.run_experiment(str(tmp_path / "third-missing.yaml"))
                except RuntimeError as error:
                    outcomes["third_error"] = error
                else:
                    outcomes["third_error"] = None
            finally:
                release.set()
                outcomes["second"] = await asyncio.gather(
                    *second_runs, return_exceptions=True
                )

    asyncio.run(main())

    enables = [index for index, call in enumerate(calls) if call == ("enable",)]
    disables = [index for index, call in enumerate(calls) if call == ("disable",)]
    for run in range(1, len(enables) + 1):
        assert ("worker end", run) in calls, calls
    turned_off = [
        (run, index)
        for run, start in enumerate(enables, start=1)
        for index in disables
        if start < index < calls.index(("worker end", run))
    ]
    assert turned_off == [], calls
    assert len(enables) == 2, calls
    # Run 1's batching is off before its run_experiment returns, not later.
    assert disables, calls
    assert disables[0] < calls.index(("returned", 1)), calls
    (second_error,) = outcomes["second"]
    assert isinstance(second_error, RuntimeError)
    assert str(second_error) == "An experiment is already running"
    assert outcomes["third_error"] is None
    assert ("worker end", 2) in calls


def test_the_run_is_still_active_while_its_cleanup_runs(tmp_path):
    """Code run by the cleanup sees the run active; the caller sees it ended."""
    service = ExperimentService()
    observer = service.web_observer
    real_disable = observer.disable_batching
    running_in_cleanup: list[bool] = []
    outcomes: dict = {}

    def disable_batching(*args, **kwargs):
        running_in_cleanup.append(service.is_running)
        return real_disable(*args, **kwargs)

    async def fake_to_thread(worker, *args, **kwargs):
        await asyncio.sleep(0)
        return None

    async def main() -> None:
        with (
            mock.patch.object(experiment_service.asyncio, "to_thread", fake_to_thread),
            mock.patch("nicegui.app.timer", fake_timer),
            mock.patch.object(observer, "disable_batching", disable_batching),
        ):
            await service.run_experiment(str(tmp_path / "first-missing.yaml"))
            outcomes["running_after_run"] = service.is_running

    asyncio.run(main())

    assert running_in_cleanup == [True]
    assert outcomes["running_after_run"] is False


def test_a_cleanup_that_raises_still_ends_the_run(tmp_path):
    """A cleanup that raises reaches the caller, and the next run is accepted."""
    service = ExperimentService()
    observer = service.web_observer
    real_disable = observer.disable_batching
    failures = [CleanupFailed("disable_batching failed")]
    workers = []

    def disable_batching(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real_disable(*args, **kwargs)

    async def fake_to_thread(worker, *args, **kwargs):
        workers.append(worker)
        await asyncio.sleep(0)
        return None

    async def main() -> None:
        with (
            mock.patch.object(experiment_service.asyncio, "to_thread", fake_to_thread),
            mock.patch("nicegui.app.timer", fake_timer),
            mock.patch.object(observer, "disable_batching", disable_batching),
        ):
            with pytest.raises(CleanupFailed, match="disable_batching failed"):
                await service.run_experiment(str(tmp_path / "first-missing.yaml"))
            assert service.is_running is False
            await service.run_experiment(str(tmp_path / "second-missing.yaml"))

    asyncio.run(main())

    assert len(workers) == 2
    assert service.is_running is False


def _run_with(service, event_manager, tmp_path, **manager_attributes):
    """Run the service over a stand-in manager until its worker has ended.

    Args:
        service: The service to run.
        event_manager: The stand-in for the global event manager.
        tmp_path: The test's temporary directory.
        **manager_attributes: Attributes to set on the stand-in manager.

    Returns:
        The stand-in ``ExperimentManager``.
    """
    # Imported before the patches below, which look these modules up by name.
    import panther.core.experiment_manager  # noqa: F401
    import panther.core.observer.management.event_manager  # noqa: F401

    config = tmp_path / "config.yaml"
    config.write_text("metadata:\n  name: staged\n", encoding="utf-8")
    manager = mock.MagicMock(passed_test_count=1, failed_test_count=0)
    manager.__enter__.return_value = manager
    manager.__exit__.return_value = False
    manager.configure_mock(**manager_attributes)

    with (
        mock.patch("panther.config.load_experiment", return_value=mock.MagicMock()),
        mock.patch("panther.config.core.manager.get_config_manager"),
        mock.patch(
            "panther.core.experiment_manager.ExperimentManager", return_value=manager
        ),
        mock.patch(
            "panther.core.observer.management.event_manager.get_event_manager",
            return_value=event_manager,
        ),
        mock.patch("nicegui.app.timer", fake_timer),
    ):
        asyncio.run(service.run_experiment(str(config)))
    return manager


def _subscribe_raises(service):
    """Make the web observer's ``subscribe`` raise while the patch holds."""
    return mock.patch.object(
        service.web_observer,
        "subscribe",
        side_effect=SubscribeFailed("subscribe failed"),
    )


def test_a_subscribe_that_raises_unregisters_the_observer(tmp_path):
    """A failing subscribe leaves no observer registered and names its error.

    The worker registers the web observer with the event manager and then
    subscribes to it.  When the subscribe raises, the observer is unregistered
    again, so later runs do not find it still registered, and the run ends
    with the subscribe's own error rather than one raised by the cleanup.
    """
    service = ExperimentService()
    event_manager = RecordingEventManager()

    with _subscribe_raises(service):
        manager = _run_with(service, event_manager, tmp_path)

    assert event_manager.registered == []
    assert service.status == "Error: subscribe failed"
    assert service.log_lines[-1] == "ERROR: subscribe failed"
    manager.initialize_experiments.assert_not_called()
    assert service.is_running is False


def test_a_register_that_raises_unregisters_the_observer(tmp_path):
    """A register that adds the observer and then raises leaves none registered."""

    class RegisterRaises(RecordingEventManager):
        def register_observer(self, observer, *args, **kwargs) -> None:
            super().register_observer(observer)
            raise CleanupFailed("register failed")

    service = ExperimentService()
    event_manager = RegisterRaises()

    manager = _run_with(service, event_manager, tmp_path)

    assert event_manager.registered == []
    assert service.status == "Error: register failed"
    manager.initialize_experiments.assert_not_called()
    assert service.is_running is False


@pytest.fixture
def fail_steps(monkeypatch):
    """Return a function that makes named steps of the worker's cleanup raise.

    It takes the service, the steps' names, "unregister" and "flush", and the
    error's class, and returns the event manager to run with.
    """

    def fail(service, *steps, error=CleanupFailed):
        event_manager = RecordingEventManager()
        observer = service.web_observer
        if "unregister" in steps:

            def unregister_observer(observer, *args, **kwargs):
                raise error("unregister failed")

            monkeypatch.setattr(
                event_manager, "unregister_observer", unregister_observer
            )
        if "flush" in steps:
            real_flush = observer._flush_batch
            failures = [error("flush failed")]

            def flush_batch():
                # Once: the run's own cleanup flushes again after the worker.
                if failures:
                    raise failures.pop()
                real_flush()

            monkeypatch.setattr(observer, "_flush_batch", flush_batch)
        return event_manager

    return fail


@pytest.mark.parametrize("step", ("unregister", "flush"))
def test_a_failing_cleanup_step_keeps_the_runs_own_error(tmp_path, fail_steps, step):
    """The run ends with the error of its work; the cleanup's is only logged."""
    service = ExperimentService()
    event_manager = fail_steps(service, step)

    with (
        _subscribe_raises(service),
        mock.patch.object(experiment_service.logger, "warning") as warning,
    ):
        _run_with(service, event_manager, tmp_path)

    assert service.status == "Error: subscribe failed"
    warning.assert_called_once()


@pytest.mark.parametrize("step", ("unregister", "flush"))
def test_a_failing_cleanup_step_leaves_a_stopped_run_stopped(
    tmp_path, fail_steps, step
):
    service = ExperimentService()
    event_manager = fail_steps(service, step)

    def run_tests(**kwargs):
        service.stop()
        return True

    _run_with(service, event_manager, tmp_path, run_tests=run_tests)

    assert service.status == "Stopped"


@pytest.mark.parametrize(
    ("steps", "first"),
    (
        (("unregister",), "unregister failed"),
        (("flush",), "flush failed"),
        (("unregister", "flush"), "unregister failed"),
    ),
)
def test_a_failing_cleanup_step_still_drops_the_runs_subscription(
    tmp_path, fail_steps, steps, first
):
    """With no error of its own the run ends with the cleanup's first one.

    The run's subscription goes too, so an event after the run is not logged.
    Each error after the first is logged.
    """
    service = ExperimentService()
    event_manager = fail_steps(service, *steps)

    with mock.patch.object(experiment_service.logger, "warning") as warning:
        _run_with(service, event_manager, tmp_path)

    assert service.status == f"Error: {first}"
    assert warning.call_count == len(steps) - 1
    lines = service.log_lines
    service.web_observer.on_event(StepExecutionStartedEvent("wait", "wait"))
    assert service.log_lines == lines


def test_a_cleanup_step_that_exits_still_drops_the_runs_subscription(
    tmp_path, fail_steps
):
    """The later steps run also after an error that is no ``Exception``."""
    service = ExperimentService()
    event_manager = fail_steps(service, "unregister", error=SystemExit)

    with pytest.raises(SystemExit):
        _run_with(service, event_manager, tmp_path)

    lines = service.log_lines
    service.web_observer.on_event(StepExecutionStartedEvent("wait", "wait"))
    assert service.log_lines == lines
    assert service.is_running is False
