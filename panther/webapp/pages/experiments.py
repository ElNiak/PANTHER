"""Experiments page -- launch, monitor, and manage experiment runs.

Provides a browser-based interface for running PANTHER (Protocol
ANalysis and Testing Harness for Extensible Research) experiments.

This page combines configuration selection with real-time experiment
execution monitoring in a single view.  The layout is split into
several vertically stacked sections:

**Configuration browser:**
    A filterable table (search + category dropdown) built from
    ``ConfigService.list_configs_recursive()``.  Selecting a row shows
    a preview card with test names, protocols, and services.  A *Use
    This Config* button copies the selected path into the launch input.

**Launch controls:**
    A config path input, a *Run* button, and a *Stop* button.
    ``ExperimentService.run_experiment()`` is called as an ``async``
    NiceGUI handler, allowing the UI to remain responsive.

**Real-time monitoring (WebObserver event flow):**
    Three components subscribe to the ``WebObserver`` event bus exposed
    by ``ExperimentService``:

    * ``ExperimentProgress`` -- listens for ``step.progress``,
      ``step.execution_started/completed/failed``, and the run's end
      events, ``experiment.completed`` and ``experiment.failed``, to drive
      a progress bar.  A failing step changes the label to
      "Failed: <step>" and leaves the bar where it was; a later failure in
      the same run shows the first failing step's name and value again.  The
      run's end event shows "Completed" at the end of the bar, or "Failed"
      where the bar was.  When a step failed, it shows the first failing
      step's name and value instead, also when that failure arrives after
      the end event; after it the bar moves for no other step event.  A run
      that ends "Stopped" shows "Stopped" on the bar, whether the status
      comes before or after the end event, and no later step failure
      relabels it.  Every tab resets the bar when an accepted run sends its
      starting status, and subscribes the bar anew for that run; the last
      run's callback then changes nothing, a defensive guard.
    * ``LogViewer`` -- receives log lines via a callback registered with
      ``experiment_svc.register_callbacks()``.  Historical lines are
      replayed on page load.  Every tab clears it, shows the run's
      config path and swaps Run for Stop when an accepted run sends its
      starting status; a Run click while a run is active leaves the tab's
      log as it was, shows Stop and says in a warning toast that a run is
      already running.
    * ``event_viewer`` -- a live event feed rebuilt on every incoming
      event, capped at the 200 most recent entries.

    All event callbacks capture ``ui.context.client`` so that UI
    mutations from background threads are safe.  Subscriptions and
    callbacks are unregistered on ``client.on_delete``, not when the
    connection is lost: NiceGUI keeps a client for its reconnect timeout
    after that, and the same tab can come back to it.  Until then the page
    goes on following the run, and NiceGUI sends the tab what it missed when
    it returns.  A tab that returns later finds its client deleted: the
    browser loads the page anew, which shows the service's status, log lines
    and events as they are then, with the bar at "Idle" until a step or end
    event is delivered.  The timer that delivers a run's batched events belongs
    to no tab, so every open page goes on following the run when the tab that
    clicked Run is closed or loaded anew.

**Status polling:**
    A 2-second ``ui.timer`` polls ``experiment_svc.status`` and
    ``experiment_svc.is_running`` to keep the status label and button
    visibility in sync: Stop while a run is active, Run otherwise.  This
    covers a run that finishes between event pushes, and a tab that
    missed the run's starting status.  Once a stop is requested while the
    tests run, the label says on every tab that the run stops after this
    test, until the tests have ended.

NiceGUI patterns used:
    * ``ui.card`` for section grouping.
    * ``ui.table`` with ``selection="single"`` and ``on_select``
      callback for the config browser.
    * ``ui.timer(2.0, ...)`` for status polling.
    * ``async def on_run()`` for non-blocking experiment launch.
    * ``ui.context.client`` capture for thread-safe UI updates.
"""

import logging
import threading
from typing import Any

from nicegui import app, ui

from panther.core.events.base.event_base import BaseEvent
from panther.webapp.components.display.event_viewer import event_viewer
from panther.webapp.components.display.highlight_label import (
    highlight_html,
    live_status,
)
from panther.webapp.components.display.log_viewer import LogViewer
from panther.webapp.components.status.notifications import (
    notify_error,
    notify_info,
    notify_success,
    notify_warning,
)
from panther.webapp.components.status.progress_bar import ExperimentProgress
from panther.webapp.services.config_service import ConfigService
from panther.webapp.services.experiment_service import (
    RUNNING_TESTS_STATUS,
    get_experiment_service,
)

logger = logging.getLogger(__name__)

# The first status ExperimentService sends when a run starts.  The service
# sends it only once it has accepted the run, and every open tab receives it,
# so each tab starts showing the run on it: the bar and the log reset, and Stop
# replaces Run.  A Run click while a run is active resets neither the bar nor
# the log.
RUN_START_STATUS = "Loading config..."


def content():
    """Render the experiments page content.

    Called by the NiceGUI router when the user navigates to
    ``/experiments``.  The function builds the entire page layout
    imperatively and wires up three event-driven subsystems:

    1. **Config browser** -- ``ConfigService.list_configs_recursive()``
       populates a ``ui.table``.  Category and text filters narrow the
       rows client-side.  A preview panel shows config metadata on
       selection.
    2. **Launch card** -- the config path input, run / stop buttons,
       and a status label.  ``on_run`` is an ``async`` handler that
       awaits ``ExperimentService.run_experiment()``.
    3. **Monitoring section** -- ``ExperimentProgress``,
       ``LogViewer``, and ``event_viewer`` components, each fed by
       their own ``WebObserver`` subscription or callback pair.

    All subscriptions and callbacks are cleaned up via
    ``client.on_delete`` to prevent stale references.
    """
    logger.info("Loading experiments page")
    config_path = app.storage.general.get("config_path")
    experiment_svc = get_experiment_service()
    config_svc = ConfigService()

    def _stop_waits_for_test(status: str) -> bool:
        """Return whether a stop would wait for a test, in a run of that status.

        The status alone does not say it: it also lasts while the reports are
        written, when no test is at work.
        """
        return status == RUNNING_TESTS_STATUS and experiment_svc.tests_running

    def _status_text(status: str) -> str:
        """Return the label's text for a status, with a stop that is waited for."""
        if experiment_svc.stop_requested and _stop_waits_for_test(status):
            status += " (stop requested: the run stops after this test)"
        return f"Status: {status}"

    ui.label("Experiment Management").classes("text-h5 q-mb-md")

    # Forward-declare config_input so closures in the browser card can reference it.
    config_input = None

    # ── Config browser section (above launch card) ───────────────────
    all_configs = config_svc.list_configs_recursive()
    categories = sorted({c["category"] for c in all_configs if c["category"]})
    logger.debug(
        "Found %d config files across %d categories", len(all_configs), len(categories)
    )

    with ui.card().classes("w-full q-pa-md q-mb-md"):
        ui.label("Available Configurations").classes("text-subtitle1 q-mb-sm")

        # Filter bar
        with ui.row().classes("w-full gap-3 q-mb-sm items-end"):
            search_input = (
                ui.input(placeholder="Search configs...")
                .props("outlined dense clearable")
                .classes("col-4")
            )
            category_select = (
                ui.select(
                    ["all"] + categories,
                    value="all",
                    label="Category",
                )
                .props("outlined dense")
                .classes("col-3")
            )

        # Table
        columns = [
            {
                "name": "name",
                "label": "Config File",
                "field": "name",
                "sortable": True,
                "align": "left",
            },
            {
                "name": "category",
                "label": "Category",
                "field": "category",
                "sortable": True,
                "align": "left",
            },
            {
                "name": "tests",
                "label": "Tests",
                "field": "test_count",
                "sortable": True,
                "align": "center",
            },
            {
                "name": "modified",
                "label": "Modified",
                "field": "modified",
                "sortable": True,
                "align": "left",
            },
        ]
        rows = [
            {
                "name": c["name"],
                "category": c["category"] or "root",
                "test_count": c["summary"]["test_count"],
                "modified": c["modified"].strftime("%Y-%m-%d %H:%M"),
                "path": c["path"],
            }
            for c in all_configs
        ]

        def _make_config_rows(search: str = "", category: str = "all"):
            query = search.strip()
            filtered_rows = []
            for row in rows:
                if category != "all" and row["category"] != category:
                    continue
                haystack = f"{row['name']} {row['category']} {row['path']}".lower()
                if query and query.lower() not in haystack:
                    continue
                display_row = row.copy()
                display_row["name_html"] = highlight_html(row["name"], query)
                display_row["category_html"] = highlight_html(row["category"], query)
                filtered_rows.append(display_row)
            return filtered_rows

        # Build a lookup for config summaries by path
        config_by_path = {c["path"]: c for c in all_configs}

        def _on_select(e):
            """Show a preview card when a config row is selected."""
            selected = e.selection
            if not selected:
                preview_card.set_visibility(False)
                return
            row = selected[0]
            path = row["path"]
            cfg = config_by_path.get(path)
            if not cfg:
                preview_card.set_visibility(False)
                return

            summary = cfg["summary"]
            preview_title.text = cfg["name"]
            preview_path.text = f"Path: {path}"
            preview_card.set_visibility(True)

            preview_details.clear()
            with preview_details:
                if summary["environment"]:
                    ui.label(f"Environment: {summary['environment']}").classes(
                        "text-body2"
                    )
                if summary["protocols"]:
                    ui.label(f"Protocols: {', '.join(summary['protocols'])}").classes(
                        "text-body2"
                    )
                ui.label(f"Tests: {summary['test_count']}").classes("text-body2")
                for tname in summary["test_names"]:
                    ui.label(f"  \u2022 {tname}").classes("text-body2 text-grey-8")
                if summary["services"]:
                    ui.label(f"Services: {', '.join(summary['services'])}").classes(
                        "text-body2"
                    )

        config_table = ui.table(
            columns=columns,
            rows=_make_config_rows(),
            row_key="path",
            selection="single",
            on_select=_on_select,
            pagination={"rowsPerPage": 10, "sortBy": "category"},
        ).classes("w-full")
        config_table.add_slot(
            "body-cell-name",
            r"""
            <q-td :props="props">
                <span v-html="props.row.name_html"></span>
            </q-td>
            """,
        )
        config_table.add_slot(
            "body-cell-category",
            r"""
            <q-td :props="props">
                <span v-html="props.row.category_html"></span>
            </q-td>
            """,
        )
        config_status = live_status(
            f"Search status: showing {len(rows)} of {len(rows)} configurations"
        )

        # Preview panel (hidden until a row is selected)
        preview_card = ui.card().classes("w-full q-pa-md q-mt-sm")
        preview_card.set_visibility(False)

        with preview_card:
            preview_title = ui.label("").classes("text-subtitle1")
            preview_path = ui.label("").classes("text-caption text-grey-7")
            preview_details = ui.column().classes("q-mt-sm")

            def _use_config():
                sel = config_table.selected
                if sel and config_input is not None:
                    config_input.value = sel[0]["path"]
                    notify_success(f"Config set: {sel[0]['name']}")

            ui.button(
                "Use This Config",
                icon="check_circle",
                color="primary",
                on_click=_use_config,
            ).tooltip("Copy the selected configuration into the launch field")

    def _apply_filters(search_override: str | None = None):
        """Filter the config table rows by search text and category."""
        search = (
            search_override
            if search_override is not None
            else (search_input.value or "")
        ).strip()
        cat = category_select.value
        filtered = _make_config_rows(search, cat)
        config_table.rows = filtered
        config_table.update()
        config_status.text = (
            f"Search status: showing {len(filtered)} of {len(rows)} configurations"
        )

    def _on_search_change(event):
        value = event.args if isinstance(event.args, str) else search_input.value
        _apply_filters(value or "")

    search_input.on("update:model-value", _on_search_change)
    category_select.on_value_change(lambda _: _apply_filters())

    # ── Launch experiment section ─────────────────────────────────────
    with ui.card().classes("w-full q-pa-md q-mb-md"):
        ui.label("Launch Experiment").classes("text-subtitle1 q-mb-sm")

        config_input = ui.input(
            label="Config file path",
            value=experiment_svc.config_path or config_path or "",
            placeholder="path/to/experiment_config.yaml",
        ).classes("w-full")

        status_label = ui.label(_status_text(experiment_svc.status)).classes(
            "text-body2 text-grey-7 q-mt-sm"
        )

        with ui.row().classes("gap-3 q-mt-sm"):
            run_btn = ui.button("Run Experiment", icon="play_arrow").tooltip(
                "Start the selected experiment configuration"
            )
            stop_btn = ui.button("Stop", icon="stop", color="negative").tooltip(
                "Request the running experiment to stop"
            )

            if experiment_svc.is_running:
                run_btn.set_visibility(False)
                stop_btn.set_visibility(True)
            else:
                stop_btn.set_visibility(False)

    # ── Progress bar (event-driven via WebObserver) ─────────────────
    ui.label("Progress").classes("text-h6 q-mt-md q-mb-sm")
    progress = ExperimentProgress()

    # Capture client context for background-thread safety
    client_ref = ui.context.client
    # The bar's value as drawn; the running step's last value, which a step's
    # start, progress and completion still record after the run's end event, so
    # that a failure label shows the bar where the step left it; the run's
    # first failing step and its last value, which a later failure does not
    # replace; whether the run's end event has arrived; whether the run's
    # status says "Stopped"; and the number of the run the bar shows, which
    # each run's starting status moves on.
    bar_state: dict[str, Any] = {
        "value": 0.0,
        "step_value": 0.0,
        "failed_step": None,
        "failed_value": 0.0,
        "ended": False,
        "stopped": False,
        "run": 0,
    }
    # Held while the bar's state is read or changed: events reach the bar on
    # the event loop (a timer flush) and on the worker thread, and the run's
    # starting status on the worker thread.
    bar_lock = threading.Lock()
    # The bar's current subscription, and whether the tab's client is deleted
    progress_sub: dict[str, Any] = {"handle": None, "closed": False}

    def _show_progress(label: str, value: float):
        progress.update(label, value)
        bar_state["value"] = value

    def _follow_step(label: str, value: float):
        """Record the step's value, and show it unless the run has ended."""
        bar_state["step_value"] = value
        if not bar_state["ended"]:
            _show_progress(label, value)

    def _subscribe_progress(run: int):
        """Subscribe the bar for the run numbered ``run`` and drop the last run's.

        The new subscription comes first, so no event falls between the two;
        the last run's callback ignores what still reaches it.  That is a
        defensive guard: no interleaving that calls a dropped callback after
        the next run's reset has been shown.
        """
        last = progress_sub["handle"]
        progress_sub["handle"] = experiment_svc.web_observer.subscribe(
            lambda event: _on_progress_event(event, run),
            event_types={"step", "experiment"},
        )
        if last is not None:
            experiment_svc.web_observer.unsubscribe(last)

    def _reset_progress():
        with bar_lock:
            progress.reset()
            bar_state["value"] = 0.0
            bar_state["step_value"] = 0.0
            bar_state["failed_step"] = None
            bar_state["failed_value"] = 0.0
            bar_state["ended"] = False
            bar_state["stopped"] = False
            bar_state["run"] += 1
            if not progress_sub["closed"]:
                _subscribe_progress(bar_state["run"])

    def _drop_progress_subscription():
        """Unsubscribe the bar when the client is deleted, and subscribe it no more."""
        with bar_lock:
            progress_sub["closed"] = True
            experiment_svc.web_observer.unsubscribe(progress_sub["handle"])

    def _on_progress_event(event: BaseEvent, run: int):
        """Drive the progress bar from step events and the run's end event.

        A failing step shows "Failed: <step>" at the step's last value.  Within
        one run a later failure replaces neither the first failing step's name
        nor its value: the test executor reports a step's failure and then its
        wrapper's, and the label keeps naming the first.  The run's end event,
        ``experiment.completed`` or ``experiment.failed``, shows "Completed" at
        the end of the bar or "Failed" at its last value; when a step failed, it
        shows the first failing step's "Failed: <step>" at that step's value
        instead, wherever later steps moved the bar.  ``experiment.failed`` is
        critical, so it is delivered at once while step events wait in the
        observer's batch: once an end event has arrived the bar moves for no
        step progress, start or completion, so a later flush does not replace
        its label, but it still records the value each of them gives, and the
        run's first step failure, when it is flushed after the end event, names
        the step at that step's last value.  Once the run's status says
        "Stopped" (``on_status``), the bar shows "Stopped" at the end event,
        whichever of the two comes first, and no step failure relabels it.
        Every tab resets the bar, and ends that wait, on the run's starting
        status (``on_status``), which subscribes this handler anew with the new
        run's number; an event that reaches the handler with an earlier run's
        number is ignored, a defensive guard.

        Args:
            event: The step or experiment event.
            run: The number of the run the subscription was made for.
        """
        try:
            with client_ref, bar_lock:
                if run != bar_state["run"]:
                    # A dropped callback of an earlier run (a defensive guard)
                    return
                event_type = event.get_type()
                if event_type in ("experiment.completed", "experiment.failed"):
                    bar_state["ended"] = True
                    if bar_state["stopped"]:
                        progress.update("Stopped", bar_state["value"])
                    elif bar_state["failed_step"] is not None:
                        _show_progress(
                            f"Failed: {bar_state['failed_step']}",
                            bar_state["failed_value"],
                        )
                    elif event_type == "experiment.completed":
                        _show_progress("Completed", 1.0)
                    else:
                        progress.update("Failed", bar_state["value"])
                elif event_type == "step.execution_failed":
                    if bar_state["failed_step"] is None:
                        bar_state["failed_step"] = event.data.get("step_name", "Step")
                        bar_state["failed_value"] = bar_state["step_value"]
                    if not bar_state["stopped"]:
                        _show_progress(
                            f"Failed: {bar_state['failed_step']}",
                            bar_state["failed_value"],
                        )
                elif event_type == "step.progress":
                    _follow_step(
                        event.data.get(
                            "progress_message", event.data.get("step_name", "")
                        ),
                        event.data.get("progress_percentage", 0) / 100.0,
                    )
                elif event_type == "step.execution_started":
                    _follow_step(event.data.get("step_name", "Step"), 0.0)
                elif event_type == "step.execution_completed":
                    _follow_step(event.data.get("step_name", "Done"), 1.0)
        except RuntimeError:
            logger.debug("Client disconnected during UI update")

    _subscribe_progress(bar_state["run"])
    client_ref.on_delete(_drop_progress_subscription)

    # ── Log viewer section ────────────────────────────────────────────
    ui.label("Experiment Logs").classes("text-h6 q-mt-md q-mb-sm")
    log_viewer = LogViewer(max_lines=1000)

    # Replay historical logs
    for line in experiment_svc.log_lines:
        log_viewer.push(line)

    # Live streaming callbacks
    def on_log(line: str):
        """Push a single log line into the log viewer."""
        log_viewer.push(line)

    def on_status(s: str):
        """Update the status label text, and show a run when it starts.

        On the run's starting status every tab resets its bar, clears its
        log to the run's config path and shows Stop in place of Run, whether
        or not this tab clicked Run.  A "Stopped" status after the run's end
        event relabels the bar "Stopped" where it is, so the bar agrees with
        the status; before the end event it leaves the bar alone, and the end
        event, when it comes, shows "Stopped".  After a "Stopped" status no
        step failure relabels the bar, until the next run's starting status.
        """
        status_label.text = _status_text(s)
        # Both run on the worker thread; a RuntimeError from a gone client is
        # caught by ExperimentService._emit_status (logged at WARNING), unlike
        # the progress handler, which logs it at DEBUG.
        if s == RUN_START_STATUS:
            with client_ref:
                _reset_progress()
                log_viewer.clear()
                log_viewer.push(
                    f"Starting experiment with config: {experiment_svc.config_path}"
                )
                run_btn.set_visibility(False)
                stop_btn.set_visibility(True)
        elif s == "Stopped":
            with client_ref, bar_lock:
                bar_state["stopped"] = True
                if bar_state["ended"]:
                    progress.update("Stopped", bar_state["value"])

    experiment_svc.register_callbacks(on_log, on_status)

    # Unregister callbacks when the client is deleted: once the tab has left the
    # page and has not come back within NiceGUI's reconnect timeout
    client_ref.on_delete(lambda: experiment_svc.unregister_callbacks(on_log, on_status))

    # ── Live event viewer (event-driven via WebObserver) ─────────────
    ui.label("Live Events").classes("text-h6 q-mt-md q-mb-sm")

    live_events: list[dict[str, Any]] = []
    events_container = ui.column().classes("w-full")

    # Populate from history if experiment already ran
    for hist_event in experiment_svc.web_observer.event_history:
        d = hist_event.to_dict()
        d["event_type"] = d.pop("type", hist_event.get_type())
        live_events.append(d)

    if live_events:
        with events_container:
            event_viewer(live_events[-200:])

    def _on_live_event(event: BaseEvent):
        """Append an event to the live feed and re-render the viewer."""
        try:
            with client_ref:
                d = event.to_dict()
                d["event_type"] = d.pop("type", event.get_type())
                live_events.append(d)
                events_container.clear()
                with events_container:
                    event_viewer(live_events[-200:])
        except RuntimeError:
            logger.debug("Client disconnected during UI update")

    events_sub = experiment_svc.web_observer.subscribe(_on_live_event)
    client_ref.on_delete(lambda: experiment_svc.web_observer.unsubscribe(events_sub))

    # Poll for status sync (handles experiment finishing while page is open)
    def _sync_status():
        """Poll the experiment status and show Run or Stop from ``is_running``.

        Both buttons follow the service, so a tab that missed the run's
        starting status (its page was still being built when the service sent
        it) still shows Stop while the run lasts.
        """
        status_label.text = _status_text(experiment_svc.status)
        running = experiment_svc.is_running
        run_btn.set_visibility(not running)
        stop_btn.set_visibility(running)

    ui.timer(2.0, _sync_status)

    # Wire up buttons
    async def on_run():
        """Launch an experiment asynchronously and update the UI on completion.

        A click while a run is active (another tab's, or this tab's own run
        still starting after a double click) is not passed to the service,
        which runs one experiment at a time, whatever the config path field
        holds: a warning toast says a run is already running, the label and
        the log are left alone and Stop shows.  The label already follows
        the live run (``on_status`` and the 2 s poll).  A refused click does
        not change the label.  With no run active, an empty path gets a
        warning toast and nothing starts.

        Until the service accepts the run, this tab changes only its status
        label, to "Starting...": its log, bar and buttons change when the
        run's starting status reaches every tab (``on_status``).  Until the
        new run sends its starting status ("Loading config..."), the 2 s
        poll can show the status the service still holds: the previous
        run's last status, or "Idle", its first status, on the first run in
        the process.

        When ``run_experiment`` returns, the toast follows the status the run
        ended with, and the log line after the run names that status.
        "Completed" means every test passed and shows a success toast, and
        "Stopped" an info toast.  A run in which any test failed, though
        others passed, ends "Failed: <f> of <n> tests failed" and shows the
        error toast "Experiment failed: <f> of <n> tests failed"; a bare
        "Failed" shows "Experiment failed".  A critical error in a test can
        end the run early with "Error: <message>" instead.
        "Error: <message>" shows an error toast with the message, or
        "Experiment failed" alone when the message is empty or blank, and
        any other status an info toast naming it.  A toast helper that
        raises then (for a client deleted while the run lasted, say) is not
        reported as a failed run: the label is left alone and the helper's
        error leaves ``on_run``.

        A Stop clicked while the tests run lets the test or replay at work
        end as it would, and no further one starts; the run then ends
        "Stopped" with the info toast, whatever its tests gave, unless an
        error ends the run there (a critical failure of that test, or a low
        disk), which ends it "Error: <message>".  A Stop clicked while the
        reports are written comes too late: the run ends as its tests
        decided.

        The service ends a run whose work raises an ``Exception`` with
        "Error: <message>" instead of raising, so ``run_experiment`` raises
        an ``Exception`` only when another run is already active, when a
        step that prepares the run before its worker raises (turning event
        batching on, or a NiceGUI import that fails with an error other than
        ``ImportError``), when its worker thread fails to launch, when the
        work's error has a message that cannot be formatted, or when the
        cleanup after the run raises (turning event batching off, or the
        same NiceGUI import for saving the observer's state), whatever
        status the run ended with: then an error toast says the
        experiment failed and the label shows "Status: Error - <exception>"
        until the 2 s poll shows the service's status.  A worker that raises
        ``SystemExit`` or ``KeyboardInterrupt``, and a cancelled await
        (``CancelledError``), make ``run_experiment`` raise that exception,
        which leaves ``on_run`` with no toast and the label as it was.
        Whenever ``run_experiment`` was called, however it ended, the
        buttons then follow ``experiment_svc.is_running``.  A refused click
        shows Stop itself, and a click with an empty path returns before
        the call and leaves the buttons alone.
        """
        if experiment_svc.is_running:
            logger.info("Run click refused: an experiment is already running")
            notify_warning("An experiment is already running")
            run_btn.set_visibility(False)
            stop_btn.set_visibility(True)
            return
        path = config_input.value.strip()
        if not path:
            notify_warning("Please provide a config file path")
            return
        logger.info("User launched experiment with config: %s", path)
        status_label.text = "Status: Starting..."

        try:
            await experiment_svc.run_experiment(config_path=path)
        except Exception as e:
            logger.error("Experiment failed for config %s: %s", path, e)
            status_label.text = f"Status: Error - {e}"
            notify_error(f"Experiment failed: {e}")
        else:
            # The run stays active until run_experiment returns, so the status
            # read here is the one this run ended with.
            status = experiment_svc.status
            logger.info(
                "Experiment finished for config %s with status %s", path, status
            )
            if status == "Completed":
                notify_success("Experiment completed")
            elif status == "Stopped":
                notify_info("Experiment stopped")
            elif status == "Failed" or status.startswith("Failed: "):
                counts = status.removeprefix("Failed").removeprefix(": ")
                if counts:
                    notify_error(f"Experiment failed: {counts}")
                else:
                    notify_error("Experiment failed")
            elif status.startswith("Error: "):
                reason = status.removeprefix("Error: ")
                if reason.strip():
                    notify_error(f"Experiment failed: {reason}")
                else:
                    notify_error("Experiment failed")
            else:
                notify_info(f"Experiment finished: {status}")
        finally:
            running = experiment_svc.is_running
            run_btn.set_visibility(not running)
            stop_btn.set_visibility(running)

    def on_stop():
        """Request a stop; confirm it with a toast only while a run is active.

        While the tests run, the toast and the status label say that the run
        stops after this test; the label says so until the tests have ended.

        With no run active, ``stop()`` only sets the service's stop flag, which
        the next run clears when it starts, so nothing stops and no toast
        shows.
        """
        logger.info("User requested experiment stop")
        experiment_svc.stop()
        if experiment_svc.is_running:
            status = experiment_svc.status
            status_label.text = _status_text(status)
            if _stop_waits_for_test(status):
                notify_info("Stop requested: the run stops after this test")
            else:
                notify_info("Stop requested: the run stops at its next checkpoint")

    run_btn.on_click(on_run)
    stop_btn.on_click(on_stop)
