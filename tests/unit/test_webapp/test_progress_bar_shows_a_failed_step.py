"""The Experiments page's progress bar says "Failed" when a step or the run fails.

The page is rendered with NiceGUI's ``ui`` replaced by mocks, except that the
progress bar's label and bar, the Run and Stop buttons and the log viewer are
plain objects, so the test reads what a user would see.  Real step and
experiment events go through the real ``WebObserver`` the page subscribes to;
the step events are batched and flushed as during a web run.  A step's start
names the step on the bar at 0.  A later failure in a run replaces neither the
first failing step's name nor its value.  The run's end event shows "Completed"
or "Failed", or the first failing step's name and value when a step failed,
also when that failure is flushed after the end event, and the bar moves for no
other step event after it until the next run starts.  A run that ends "Stopped"
shows "Stopped" on the bar, whether the status comes before or after the end
event, and no later step failure relabels it.  Every tab resets the bar, clears
its log and shows Stop when an accepted run sends its starting status, waiting
for an event the bar is handling; the progress callback the page subscribed for
the run before then changes nothing after it, and a tab whose client is deleted
subscribes no more.  A Run click while a run is active is not passed to the
service: it leaves the tab's log, bar and status label as they were, shows Stop
and warns that a run is already running, whatever the config path field holds.
The 2 s status poll shows Run or Stop from the service's ``is_running``.  The
real ``ExperimentService`` sends that starting status only once it has accepted
a run.  The toast after a run that returns follows the status the run ended
with, and a toast helper that raises then is not reported as a failed run.
"""

import asyncio
import importlib
import logging
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from panther.core.events.experiment.events import (
    ExperimentCompletedEvent,
    ExperimentFailedEvent,
)
from panther.core.events.step.events import (
    StepExecutionCompletedEvent,
    StepExecutionFailedEvent,
    StepExecutionStartedEvent,
    StepProgressEvent,
)
from panther.webapp.infra.web_observer import WebObserver

CONFIG_PATH = "experiment-config/base/loaded.yaml"
LIVE_LINES = ["Loaded config from experiment-config/base/live.yaml", "[step] wait"]
REFUSAL = "An experiment is already running"


class _Button:
    """Stand-in for a ``ui.button``: keeps its click handler and visibility."""

    def __init__(self, label, **kwargs):
        self.label = label
        self.visible = True
        self.handler = kwargs.get("on_click")

    def tooltip(self, _text):
        return self

    def on_click(self, handler):
        self.handler = handler
        return self

    def set_visibility(self, visible):
        self.visible = visible


class _LogViewer:
    """Stand-in for ``LogViewer``: keeps the lines a user would see."""

    def __init__(self, max_lines=1000):
        self.lines = []

    def clear(self):
        self.lines = []

    def push(self, line):
        self.lines.append(line)


class _RecordingObserver(WebObserver):
    """A real ``WebObserver`` that also keeps what the page subscribes.

    A callback kept here can be called after the page unsubscribed it, as a
    caller still holding it would.
    """

    def __init__(self):
        super().__init__()
        self.subscribed = []
        self.unsubscribed = []

    def subscribe(self, callback, **filters):
        handle = super().subscribe(callback, **filters)
        self.subscribed.append((handle, callback, filters.get("event_types")))
        return handle

    def unsubscribe(self, subscription):
        self.unsubscribed.append(subscription)
        super().unsubscribe(subscription)

    def progress_subscriptions(self):
        """Return (handle, callback) for each step-and-experiment subscription."""
        return [
            (handle, callback)
            for handle, callback, event_types in self.subscribed
            if event_types == {"step", "experiment"}
        ]


def _render(monkeypatch, running):
    """Render the Experiments page over a service whose run is live or not."""
    # Imported here, not at file top, so the page and the progress bar are the
    # modules now in sys.modules even after a test that reloads panther.
    experiments = importlib.import_module("panther.webapp.pages.experiments")
    progress_bar = importlib.import_module(
        "panther.webapp.components.status.progress_bar"
    )
    label = SimpleNamespace(text="")
    bar = SimpleNamespace(value=0.0)
    progress_ui = MagicMock()
    progress_ui.label.return_value.classes.return_value = label
    progress_ui.linear_progress.return_value.classes.return_value = bar
    monkeypatch.setattr(progress_bar, "ui", progress_ui)

    service = MagicMock()
    service.web_observer = _RecordingObserver()
    service.is_running = running
    service.status = "Running tests..." if running else "Idle"
    service.stop_requested = False
    service.config_path = CONFIG_PATH
    service.log_lines = list(LIVE_LINES)
    service.run_experiment = AsyncMock()
    config_service = MagicMock()
    config_service.return_value.list_configs_recursive.return_value = []
    page_ui = MagicMock()
    buttons = {}

    def make_button(label, **kwargs):
        buttons[label] = _Button(label, **kwargs)
        return buttons[label]

    page_ui.button.side_effect = make_button
    logs = []

    def make_log_viewer(**kwargs):
        logs.append(_LogViewer(**kwargs))
        return logs[-1]

    notify_success = MagicMock()
    notify_error = MagicMock()
    notify_warning = MagicMock()
    notify_info = MagicMock()
    monkeypatch.setattr(experiments, "ui", page_ui)
    monkeypatch.setattr(experiments, "app", MagicMock())
    monkeypatch.setattr(experiments, "get_experiment_service", lambda: service)
    monkeypatch.setattr(experiments, "ConfigService", config_service)
    monkeypatch.setattr(experiments, "live_status", MagicMock())
    monkeypatch.setattr(experiments, "LogViewer", make_log_viewer)
    monkeypatch.setattr(experiments, "notify_success", notify_success)
    monkeypatch.setattr(experiments, "notify_error", notify_error)
    monkeypatch.setattr(experiments, "notify_warning", notify_warning)
    monkeypatch.setattr(experiments, "notify_info", notify_info)

    experiments.content()
    config_input = page_ui.input.return_value.classes.return_value
    config_input.value = CONFIG_PATH
    assert len(logs) == 1
    [poll] = [c.args[1] for c in page_ui.timer.call_args_list if c.args[0] == 2.0]
    return SimpleNamespace(
        observer=service.web_observer,
        label=label,
        bar=bar,
        service=service,
        status=page_ui.label.return_value.classes.return_value,
        config_input=config_input,
        run=buttons["Run Experiment"],
        stop=buttons["Stop"],
        log=logs[0],
        notify_success=notify_success,
        notify_error=notify_error,
        notify_warning=notify_warning,
        notify_info=notify_info,
        poll=poll,
        on_run=buttons["Run Experiment"].handler,
        on_status=service.register_callbacks.call_args.args[1],
        client=page_ui.context.client,
    )


@pytest.fixture
def page(monkeypatch):
    """Render the Experiments page with no run active."""
    return _render(monkeypatch, running=False)


@pytest.fixture
def live_page(monkeypatch):
    """Render the Experiments page while another run is live."""
    return _render(monkeypatch, running=True)


def _wait_step_fails(observer):
    """Send the events a failing wait step sends, in TestExecutor's order.

    ``TestExecutor`` reports the wait step's own failure, then its wrapper's
    failure under "Execute test steps"; both reach the page in one flush.
    """
    observer.enable_batching(500)
    for event in (
        StepExecutionStartedEvent("execute_steps", "Execute test steps"),
        StepExecutionStartedEvent("wait", "wait"),
        StepProgressEvent(
            "wait",
            "wait",
            progress_percentage=0.0,
            progress_message="Starting wait for 10 seconds",
        ),
        StepProgressEvent(
            "wait",
            "wait",
            progress_percentage=40.0,
            progress_message="Waiting: 6.0 seconds remaining",
        ),
        StepExecutionFailedEvent("wait", "wait", error_message="interrupted"),
        StepExecutionFailedEvent(
            "execute_steps", "Execute test steps", error_message="interrupted"
        ),
    ):
        observer.on_event(event)
    observer.disable_batching()


def test_a_failed_step_shows_its_name_and_keeps_the_bar(page):
    """step.execution_failed labels the bar "Failed: <step>" at its last value."""
    observer = page.observer
    observer.enable_batching(500)
    observer.on_event(StepExecutionStartedEvent("wait", "wait_for_server"))
    observer.on_event(
        StepProgressEvent(
            "wait",
            "wait_for_server",
            progress_percentage=40.0,
            progress_message="waiting for the server",
        )
    )
    observer.on_event(
        StepExecutionFailedEvent("wait", "wait_for_server", error_message="timeout")
    )
    observer.disable_batching()

    assert page.label.text == "Failed: wait_for_server"
    assert page.bar.value == pytest.approx(0.4)


def test_a_step_start_names_the_step_at_zero(page):
    """step.execution_started labels the bar with the step's name at 0."""
    observer = page.observer
    observer.on_event(
        StepProgressEvent(
            "execute_steps",
            "Execute test steps",
            progress_percentage=40.0,
            progress_message="running the steps",
        )
    )
    observer.on_event(StepExecutionStartedEvent("wait", "wait"))

    assert (page.label.text, page.bar.value) == ("wait", 0.0)


def test_a_failed_wait_step_keeps_its_name_over_the_wrappers_failure(page):
    """The label names the first failing step, not the wrapper that fails after it."""
    _wait_step_fails(page.observer)

    assert page.label.text == "Failed: wait"
    assert page.bar.value == pytest.approx(0.4)


def test_an_accepted_run_resets_the_bar_on_its_start_status(page):
    """A second run starts at 0 and names its own first failing step."""
    _wait_step_fails(page.observer)
    seen_at_start = []

    async def second_run(config_path):
        # The service accepts the run, sends its starting status to every tab,
        # then the run's events arrive while run_experiment is awaited.
        page.on_status("Loading config...")
        seen_at_start.append((page.label.text, page.bar.value))
        page.observer.on_event(
            StepExecutionFailedEvent(
                "config_check", "config_check", error_message="bad config"
            )
        )

    page.service.run_experiment.side_effect = second_run
    asyncio.run(page.on_run())

    page.service.run_experiment.assert_awaited_once_with(config_path=CONFIG_PATH)
    assert seen_at_start == [("Idle", 0)]
    assert page.label.text == "Failed: config_check"
    assert page.bar.value == 0


def test_the_clicking_tab_changes_only_its_label_until_the_start_status(page):
    """Before the start status, a Run click leaves the log and buttons alone.

    Then the start status clears the log to the run's config path and shows
    Stop; once the run is over, Run is back.
    """
    seen = []

    def tab():
        return (page.status.text, list(page.log.lines), page.run.visible)

    async def accepted_run(config_path):
        seen.append(tab())
        page.on_status("Loading config...")
        seen.append(tab() + (page.stop.visible,))

    page.service.run_experiment.side_effect = accepted_run
    asyncio.run(page.on_run())

    start_line = f"Starting experiment with config: {CONFIG_PATH}"
    assert seen == [
        ("Status: Starting...", LIVE_LINES, True),
        ("Status: Loading config...", [start_line], False, True),
    ]
    assert (page.run.visible, page.stop.visible) == (True, False)


def _accept_any_run(tab):
    """Make *tab*'s stand-in service accept a run it is asked for.

    The accepted run sends its starting status, which resets the bar, clears
    the log and replaces the status label, so a click passed on to the
    service shows; only the page's own refusal leaves the tab as it was.
    """

    async def accepted_run(config_path):
        tab.on_status("Loading config...")

    tab.service.run_experiment.side_effect = accepted_run


def test_a_refused_run_click_leaves_the_live_runs_bar(live_page):
    """A Run click while a run is active resets nothing: the page refuses it."""
    _wait_step_fails(live_page.observer)
    _accept_any_run(live_page)

    asyncio.run(live_page.on_run())

    assert live_page.label.text == "Failed: wait"
    assert live_page.bar.value == pytest.approx(0.4)
    live_page.service.run_experiment.assert_not_awaited()


def test_a_refused_run_click_keeps_the_log_and_stop_of_a_tab_watching_a_live_run(
    live_page,
):
    """A click while a run is active warns that a run is already running.

    The service is not asked to run, the label keeps the live run's status
    the poll showed, and the log and Stop stay; nothing says the experiment
    failed.
    """
    assert (live_page.run.visible, live_page.stop.visible) == (False, True)
    live_page.poll()
    _accept_any_run(live_page)

    asyncio.run(live_page.on_run())

    live_page.notify_error.assert_not_called()
    live_page.notify_warning.assert_called_once_with(REFUSAL)
    assert live_page.status.text == "Status: Running tests..."
    assert live_page.log.lines == LIVE_LINES
    assert (live_page.run.visible, live_page.stop.visible) == (False, True)
    live_page.service.run_experiment.assert_not_awaited()


def test_a_run_click_with_no_path_during_a_run_says_a_run_is_already_running(
    live_page,
):
    """The busy check comes before the path check: an empty path still gets it.

    The tab shows Run (its buttons have not caught up with the live run yet);
    the click warns once that a run is already running, not that a path is
    missing, and swaps Run for Stop.
    """
    live_page.config_input.value = ""
    live_page.run.set_visibility(True)
    live_page.stop.set_visibility(False)

    asyncio.run(live_page.on_run())

    live_page.notify_warning.assert_called_once_with(REFUSAL)
    assert (live_page.run.visible, live_page.stop.visible) == (False, True)
    live_page.service.run_experiment.assert_not_awaited()


class _ListHandler(logging.Handler):
    """Keep every record a logger hands it."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.mark.parametrize(
    ("final_status", "helper", "message"),
    [
        ("Completed", "notify_success", "Experiment completed"),
        ("Stopped", "notify_info", "Experiment stopped"),
        ("Failed", "notify_error", "Experiment failed"),
        (
            "Failed: 1 of 2 tests failed",
            "notify_error",
            "Experiment failed: 1 of 2 tests failed",
        ),
        (
            "Failed: 2 of 2 tests failed",
            "notify_error",
            "Experiment failed: 2 of 2 tests failed",
        ),
        ("Error: boom", "notify_error", "Experiment failed: boom"),
        ("Error: ", "notify_error", "Experiment failed"),
        ("Error:  ", "notify_error", "Experiment failed"),
        ("Loading config...", "notify_info", "Experiment finished: Loading config..."),
    ],
)
def test_a_finished_run_shows_the_toast_of_its_final_status(
    page, monkeypatch, final_status, helper, message
):
    """The toast after a run that returns follows the status the run ended with.

    Only a completed run, in which every test passed, shows the success
    toast; a run in which any test failed ends "Failed: <f> of <n> tests
    failed" and its error toast gives the counts, while a bare "Failed"
    gives "Experiment failed" alone.  An "Error: " status with an empty or
    blank message gives "Experiment failed" alone.  Any other status shows
    a neutral info toast naming it.  The label keeps
    "Starting...": no status is reported as an exception.  The log line
    after the run names the status it ended with.
    """
    experiments = importlib.import_module("panther.webapp.pages.experiments")
    page_logger = logging.Logger("experiments page", logging.DEBUG)
    records = _ListHandler()
    page_logger.addHandler(records)
    monkeypatch.setattr(experiments, "logger", page_logger)

    async def finished_run(config_path):
        page.service.status = final_status

    page.service.run_experiment.side_effect = finished_run
    asyncio.run(page.on_run())

    toasts = {
        name: getattr(page, name).call_args_list
        for name in ("notify_success", "notify_info", "notify_error", "notify_warning")
    }
    assert toasts == {
        name: ([call(message)] if name == helper else []) for name in toasts
    }
    assert page.status.text == "Status: Starting..."
    assert [r.getMessage() for r in records.records if r.levelno == logging.INFO] == [
        f"User launched experiment with config: {CONFIG_PATH}",
        f"Experiment finished for config {CONFIG_PATH} with status {final_status}",
    ]


def test_a_toast_that_raises_after_a_run_is_not_reported_as_a_failed_run(page):
    """A toast helper's error after a completed run leaves on_run as it is.

    The label is not set to an error and no error toast follows: the run
    did not fail.  The buttons still follow the service.
    """

    async def finished_run(config_path):
        page.service.status = "Completed"

    page.service.run_experiment.side_effect = finished_run
    page.notify_success.side_effect = RuntimeError("the client was deleted")

    with pytest.raises(RuntimeError, match="the client was deleted"):
        asyncio.run(page.on_run())

    page.notify_success.assert_called_once_with("Experiment completed")
    page.notify_error.assert_not_called()
    assert page.status.text == "Status: Starting..."
    assert (page.run.visible, page.stop.visible) == (True, False)


def test_a_double_click_on_run_warns_instead_of_saying_the_run_failed(page):
    """The second click of a double click, while the first run starts, warns.

    The first click's run is accepted (the service now runs); the second click
    arrives before that run's starting status and is not passed on.  The
    stand-in service refuses a second run as the real one does.  The
    service's status is still the previous run's error, and the label keeps
    the first click's "Starting..." instead of showing it.
    """
    page.service.status = "Error: boom from the previous run"
    second_click = []

    async def accepted_run(config_path):
        if page.service.is_running:
            raise RuntimeError(REFUSAL)
        page.service.is_running = True
        await page.on_run()
        second_click.append(
            (
                page.status.text,
                page.run.visible,
                page.stop.visible,
                list(page.log.lines),
            )
        )
        page.on_status("Loading config...")
        # The accepted run ends with its own status, not the previous run's.
        page.service.status = "Completed"
        page.service.is_running = False

    page.service.run_experiment.side_effect = accepted_run
    asyncio.run(page.on_run())

    page.notify_error.assert_not_called()
    page.notify_warning.assert_called_once_with(REFUSAL)
    assert second_click == [("Status: Starting...", False, True, LIVE_LINES)]
    page.service.run_experiment.assert_awaited_once_with(config_path=CONFIG_PATH)


def test_the_status_poll_shows_stop_while_a_run_is_active(page):
    """A tab that missed the run's starting status still gets Stop from the poll.

    Its callbacks were dropped (a websocket blip), so the start status never
    reached it; the 2 s poll reads ``is_running`` and swaps Run for Stop, then
    back once the run is over.
    """
    assert (page.run.visible, page.stop.visible) == (True, False)
    page.service.is_running = True
    page.service.status = "Running tests..."

    page.poll()

    assert (page.run.visible, page.stop.visible) == (False, True)
    assert page.status.text == "Status: Running tests..."
    page.service.is_running = False
    page.poll()
    assert (page.run.visible, page.stop.visible) == (True, False)


def test_a_runs_start_status_resets_a_tab_that_did_not_click_run(page):
    """Every tab watching the service resets when a run starts, not only the clicker.

    A second tab never calls on_run; it learns of the run from the status the
    service sends every tab, and its first-failing-step memory starts empty.
    """
    _wait_step_fails(page.observer)

    page.on_status("Loading config...")

    assert (page.label.text, page.bar.value) == ("Idle", 0)
    page.observer.on_event(
        StepExecutionFailedEvent(
            "config_check", "config_check", error_message="bad config"
        )
    )
    assert page.label.text == "Failed: config_check"


def test_an_accepted_runs_start_status_clears_every_tabs_log(page):
    """A tab that did not click Run drops the last run's log and shows Stop."""
    assert page.log.lines == LIVE_LINES

    page.on_status("Loading config...")

    assert page.log.lines == [f"Starting experiment with config: {CONFIG_PATH}"]
    assert (page.run.visible, page.stop.visible) == (False, True)


def test_a_later_status_of_the_run_leaves_the_bar(page):
    """Only the run's starting status resets the bar; later statuses do not."""
    _wait_step_fails(page.observer)

    for status in ("Initializing...", "Running tests...", "Failed", "Stopped"):
        page.on_status(status)

    assert page.label.text == "Failed: wait"
    assert page.bar.value == pytest.approx(0.4)
    assert page.log.lines == LIVE_LINES


@pytest.fixture
def real_service():
    """Return a real ExperimentService and the statuses it sends a tab."""
    module = importlib.import_module("panther.webapp.services.experiment_service")
    service = module.ExperimentService()
    statuses = []
    service.register_callbacks(lambda _line: None, statuses.append)
    return SimpleNamespace(service=service, statuses=statuses)


def test_the_real_service_sends_no_status_on_a_run_it_refuses(real_service):
    """With a run active, run_experiment raises before any status reaches a tab."""
    service = real_service.service
    with service._lock:
        service._running = True

    with pytest.raises(RuntimeError, match=REFUSAL):
        asyncio.run(service.run_experiment(config_path=CONFIG_PATH))

    assert real_service.statuses == []
    assert service.is_running is True


def test_the_real_service_sends_the_start_status_first_on_a_run_it_accepts(
    real_service, monkeypatch
):
    """An accepted run's first status is the one every tab resets on."""
    experiments = importlib.import_module("panther.webapp.pages.experiments")

    def load_experiment(*_args, **_kwargs):
        raise OSError("no experiment is started")

    # The config load is the first step towards a real experiment: it fails.
    monkeypatch.setattr("panther.config.load_experiment", load_experiment)
    monkeypatch.setattr("nicegui.app.timer", MagicMock())

    asyncio.run(real_service.service.run_experiment(config_path=CONFIG_PATH))

    assert real_service.statuses[0] == experiments.RUN_START_STATUS
    assert real_service.statuses[1:] == ["Error: no experiment is started"]


def _sending_at_70():
    return StepProgressEvent(
        "send",
        "send_requests",
        progress_percentage=70.0,
        progress_message="sending",
    )


def test_an_experiment_failed_event_shows_failed_and_keeps_the_bar(page):
    """experiment.failed, a failed run's end event, labels the bar "Failed"."""
    observer = page.observer
    observer.on_event(_sending_at_70())
    observer.on_event(ExperimentFailedEvent("exp", error_message="service crashed"))

    assert page.label.text == "Failed"
    assert page.bar.value == pytest.approx(0.7)


def test_an_experiment_completed_event_fills_the_bar(page):
    """experiment.completed, a passed run's end event, shows "Completed" at 1."""
    observer = page.observer
    observer.on_event(_sending_at_70())
    observer.on_event(ExperimentCompletedEvent("exp", summary={"total": 1}))

    assert (page.label.text, page.bar.value) == ("Completed", 1.0)


def test_a_buffered_step_event_flushed_after_the_failure_keeps_failed(page):
    """A step event batched before experiment.failed does not replace "Failed".

    experiment.failed is critical, so it is delivered at once while the step
    event waits in the batch; the flush delivers the step event after it.
    """
    observer = page.observer
    observer.enable_batching(500)
    observer.on_event(_sending_at_70())
    observer.on_event(ExperimentFailedEvent("exp", error_message="1 of 2 tests failed"))
    observer.disable_batching()

    assert page.label.text == "Failed"
    assert page.bar.value == 0


@pytest.mark.parametrize(
    "end_event",
    (
        ExperimentCompletedEvent("exp", summary={"total": 1}),
        ExperimentFailedEvent("exp", error_message="1 of 1 tests failed"),
    ),
)
def test_a_failed_steps_name_stays_over_the_runs_end_event(page, end_event):
    """After a failing step, either end event keeps "Failed: <step>" and the bar."""
    _wait_step_fails(page.observer)

    page.observer.on_event(end_event)

    assert page.label.text == "Failed: wait"
    assert page.bar.value == pytest.approx(0.4)


def test_the_next_runs_start_status_lets_step_events_drive_the_bar_again(page):
    """The end event's hold on the bar lasts until the next run starts."""
    observer = page.observer
    observer.on_event(ExperimentCompletedEvent("exp", summary={"total": 1}))
    observer.on_event(_sending_at_70())
    assert (page.label.text, page.bar.value) == ("Completed", 1.0)

    page.on_status("Loading config...")
    observer.on_event(_sending_at_70())

    assert page.label.text == "sending"
    assert page.bar.value == pytest.approx(0.7)


def test_a_step_failure_still_batched_when_the_run_fails_keeps_its_name(page):
    """A failing step's event flushed after experiment.failed still names the step.

    experiment.failed is critical, so it is delivered at once while the step's
    events wait in the batch; the flush then delivers the step's progress and
    its failure.  The progress moves nothing after the end event, but the
    failure's label names the step at the step's last value.
    """
    observer = page.observer
    observer.enable_batching(500)
    observer.on_event(StepExecutionStartedEvent("wait", "wait"))
    observer.on_event(
        StepProgressEvent(
            "wait",
            "wait",
            progress_percentage=40.0,
            progress_message="Waiting: 6.0 seconds remaining",
        )
    )
    observer.on_event(StepExecutionFailedEvent("wait", "wait", error_message="boom"))
    observer.on_event(ExperimentFailedEvent("exp", error_message="1 of 1 tests failed"))
    assert (page.label.text, page.bar.value) == ("Failed", 0)

    observer.disable_batching()

    assert page.label.text == "Failed: wait"
    assert page.bar.value == pytest.approx(0.4)


@pytest.mark.parametrize(
    ("late_event", "value"),
    (
        (StepExecutionStartedEvent("b", "B"), 0.0),
        (StepExecutionCompletedEvent("b", "B"), 1.0),
    ),
)
def test_a_late_failure_is_drawn_at_its_own_steps_last_value(page, late_event, value):
    """A step's start or completion flushed after the end event is still recorded.

    Step A stands at 40 %, and B's event and then B's failure wait in the
    batch when experiment.failed is delivered.  B's event moves nothing, but
    B's failure is drawn at B's value, not at A's.
    """
    observer = page.observer
    drawn = []

    def draw(event):
        observer.on_event(event)
        observer.disable_batching()
        drawn.append((page.label.text, page.bar.value))
        observer.enable_batching(500)

    observer.enable_batching(500)
    observer.on_event(
        StepProgressEvent("a", "A", progress_percentage=40.0, progress_message="A runs")
    )
    observer.on_event(ExperimentFailedEvent("exp", error_message="1 of 1 tests failed"))
    draw(late_event)
    draw(StepExecutionFailedEvent("b", "B", error_message="boom"))

    assert drawn == [("Failed", 0), ("Failed: B", value)]


@pytest.mark.parametrize("end_first", (False, True))
@pytest.mark.parametrize(
    "between",
    (
        (StepExecutionStartedEvent("b", "B"),),
        (StepExecutionStartedEvent("b", "B"), StepExecutionCompletedEvent("b", "B")),
    ),
)
def test_only_the_first_failing_step_gives_the_label_and_the_value(
    page, between, end_first
):
    """A fails at 40 %; what fails after it changes neither, before or after the end."""
    observer = page.observer
    later = [*between, StepExecutionFailedEvent("c", "C", error_message="boom")]
    end = ExperimentFailedEvent("exp", error_message="2 of 2 tests failed")
    observer.on_event(StepExecutionStartedEvent("a", "A"))
    observer.on_event(
        StepProgressEvent("a", "A", progress_percentage=40.0, progress_message="A runs")
    )
    observer.on_event(StepExecutionFailedEvent("a", "A", error_message="boom"))

    for event in [end, *later] if end_first else [*later, end]:
        observer.on_event(event)

    assert (page.label.text, page.bar.value) == ("Failed: A", pytest.approx(0.4))


@pytest.mark.parametrize(
    "end_event",
    (
        ExperimentCompletedEvent("exp", summary={"total": 2}),
        ExperimentFailedEvent("exp", error_message="1 of 2 tests failed"),
    ),
)
@pytest.mark.parametrize("after_the_end", ("nothing", "a later failure", "Stopped"))
def test_the_end_event_shows_the_first_failing_steps_value(
    page, end_event, after_the_end
):
    """A fails at 40 %, B completes, the run ends: the bar is at 40 % and stays."""
    observer = page.observer
    observer.on_event(StepExecutionStartedEvent("a", "A"))
    observer.on_event(
        StepProgressEvent("a", "A", progress_percentage=40.0, progress_message="A runs")
    )
    observer.on_event(StepExecutionFailedEvent("a", "A", error_message="boom"))
    observer.on_event(StepExecutionStartedEvent("b", "B"))
    observer.on_event(StepExecutionCompletedEvent("b", "B"))
    assert (page.label.text, page.bar.value) == ("B", 1.0)

    observer.on_event(end_event)
    at_the_end = (page.label.text, page.bar.value)
    if after_the_end == "a later failure":
        observer.on_event(StepExecutionFailedEvent("c", "C", error_message="boom"))
    elif after_the_end == "Stopped":
        page.on_status("Stopped")

    assert at_the_end == ("Failed: A", pytest.approx(0.4))
    label = "Stopped" if after_the_end == "Stopped" else "Failed: A"
    assert (page.label.text, page.bar.value) == (label, pytest.approx(0.4))


@pytest.mark.parametrize(
    "end_event",
    (
        ExperimentCompletedEvent("exp", summary={"total": 1}),
        ExperimentFailedEvent("exp", error_message="1 of 1 tests failed"),
    ),
)
def test_a_run_stopped_after_its_end_event_relabels_the_bar_stopped(page, end_event):
    """The bar agrees with a "Stopped" status that comes after the end event."""
    page.observer.on_event(_sending_at_70())
    page.observer.on_event(end_event)
    value = page.bar.value

    page.on_status("Stopped")

    assert (page.label.text, page.bar.value) == ("Stopped", value)


def test_a_step_failure_flushed_after_stopped_leaves_the_bar_stopped(page):
    """A step failure that a flush delivers after "Stopped" does not relabel it.

    The step's failure waits in the batch while experiment.failed is
    delivered at once; the run then ends "Stopped" before the flush.
    """
    observer = page.observer
    observer.on_event(_sending_at_70())
    observer.enable_batching(500)
    observer.on_event(StepExecutionFailedEvent("send", "send", error_message="boom"))
    observer.on_event(ExperimentFailedEvent("exp", error_message="1 of 1 tests failed"))
    page.on_status("Stopped")
    assert (page.label.text, page.bar.value) == ("Stopped", pytest.approx(0.7))

    observer.disable_batching()

    assert (page.label.text, page.bar.value) == ("Stopped", pytest.approx(0.7))


def test_an_end_event_flushed_after_stopped_shows_stopped(page):
    """A batched experiment.completed delivered after "Stopped" shows "Stopped".

    The bar agrees with the run's "Stopped" status whichever of the two
    reaches the page first.
    """
    observer = page.observer
    observer.on_event(_sending_at_70())
    observer.enable_batching(500)
    observer.on_event(ExperimentCompletedEvent("exp", summary={"total": 1}))
    page.on_status("Stopped")
    assert (page.label.text, page.bar.value) == ("sending", pytest.approx(0.7))

    observer.disable_batching()

    assert (page.label.text, page.bar.value) == ("Stopped", pytest.approx(0.7))


def test_the_next_run_after_a_stopped_run_ends_with_its_own_label(page):
    """A "Stopped" status holds the bar only until the next run starts."""
    observer = page.observer
    observer.on_event(ExperimentCompletedEvent("exp", summary={"total": 1}))
    page.on_status("Stopped")

    page.on_status("Loading config...")
    observer.on_event(_sending_at_70())
    assert (page.label.text, page.bar.value) == ("sending", pytest.approx(0.7))
    observer.on_event(ExperimentCompletedEvent("exp", summary={"total": 1}))

    assert (page.label.text, page.bar.value) == ("Completed", 1.0)


def test_the_last_runs_progress_callback_leaves_the_next_runs_bar(page):
    """The last run's callback, called after the next run's reset, changes nothing.

    The next run's starting status subscribes a new progress callback and
    drops the last run's; an event that still reached the dropped callback
    would leave the new run's bar alone.  The guard is defensive: no
    interleaving that delivers such an event has been shown.
    """
    [(last_handle, last_runs_callback)] = page.observer.progress_subscriptions()

    page.on_status("Loading config...")
    last_runs_callback(ExperimentCompletedEvent("exp", summary={"total": 1}))
    page.observer.on_event(_sending_at_70())

    assert page.label.text == "sending"
    assert page.bar.value == pytest.approx(0.7)
    assert page.observer.unsubscribed == [last_handle]


def test_a_deleted_tab_drops_its_current_progress_subscription(page):
    """After a run's start, the client's deletion drops that run's subscription."""
    page.on_status("Loading config...")
    [_, (current_handle, _)] = page.observer.progress_subscriptions()

    for delete in page.client.on_delete.call_args_list:
        delete.args[0]()

    assert current_handle in page.observer.unsubscribed


def test_a_deleted_tab_subscribes_its_bar_no_more(page):
    """A run's starting status after the client's deletion makes no subscription."""
    for delete in page.client.on_delete.call_args_list:
        delete.args[0]()
    subscriptions = page.observer.progress_subscriptions()

    page.on_status("Loading config...")

    assert page.observer.progress_subscriptions() == subscriptions


class _EndEventHeldUnderTheLock:
    """An experiment.completed event whose type read waits for a release.

    The bar reads an event's type while it holds its lock, so the event keeps
    the lock held until the test sets ``release``.
    """

    data: dict = {}

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def get_type(self):
        self.entered.set()
        self.release.wait(5)
        return "experiment.completed"


def test_a_run_start_waits_for_the_event_the_bar_is_handling(page):
    """The next run's reset waits until the bar has handled the event it holds.

    One thread hands the bar the run's end event, which holds the bar's lock;
    the next run's starting status, on another thread, waits for it, so the
    end event is drawn first and the reset then clears it.
    """
    [(_, callback)] = page.observer.progress_subscriptions()
    event = _EndEventHeldUnderTheLock()
    handling = threading.Thread(target=callback, args=(event,), daemon=True)
    starting = threading.Thread(
        target=page.on_status, args=("Loading config...",), daemon=True
    )
    try:
        handling.start()
        assert event.entered.wait(5)
        starting.start()
        starting.join(0.2)
        waited = starting.is_alive()
    finally:
        event.release.set()
        handling.join(5)
        starting.join(5)

    assert waited
    assert (page.label.text, page.bar.value) == ("Idle", 0)
    assert page.log.lines == [f"Starting experiment with config: {CONFIG_PATH}"]
