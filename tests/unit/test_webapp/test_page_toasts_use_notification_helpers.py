"""The Config Builder's and Experiments page's toasts come from the notify helpers.

Each helper shows its toast in the top-right corner with its colour.  The pages
are rendered with NiceGUI's ``ui`` replaced by one mock, shared with the
helpers' module, so every toast a user would see is a ``notify`` call on it.
The one toast left on ``ui.notify`` is the success toast after a topology
click, which stays at the top because the page's own banner holds the top right.
"""

import ast
import asyncio
import importlib
import inspect
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from panther.webapp.infra.web_observer import WebObserver

CONFIG_PATH = "experiment-config/base/loaded.yaml"
CONFIG_BUILDER = "panther.webapp.pages.config_builder"
EXPERIMENTS = "panther.webapp.pages.experiments"
# The form widgets the Config Builder imports when it renders, by defining
# module: each package re-exports a function named like its module, so a
# dotted patch target would resolve to the function.
FORM_PARTS = (
    ("panther.webapp.components.forms.config_form_panel", "config_form_panel"),
    ("panther.webapp.components.forms.test_list_editor", "TestListEditor"),
    ("panther.webapp.components.status.error_boundary", "error_boundary"),
)


class _CodeMirror:
    """Stand-in for ``ui.codemirror``: keeps the editor's text."""

    def __init__(self, value="", **_kwargs):
        self.value = value

    def classes(self, *_args):
        return self

    def style(self, *_args):
        return self

    def on_value_change(self, _callback):
        return self


def _on_click(page_ui, label):
    """Return the click handler of the button labelled *label*."""
    for button in page_ui.button.call_args_list:
        if button.args and button.args[0] == label:
            return button.kwargs["on_click"]
    raise AssertionError(f"no {label!r} button")


# The fixtures import the pages and their helpers when they run, not at file
# top, so they patch the modules now in sys.modules even after a test that
# reloads panther.


@pytest.fixture
def toasts(monkeypatch):
    """One ``ui`` mock for the pages and the notification helpers."""
    page_ui = MagicMock()
    notifications = importlib.import_module(
        "panther.webapp.components.status.notifications"
    )
    monkeypatch.setattr(notifications, "ui", page_ui)
    return page_ui


@pytest.fixture
def builder(monkeypatch, toasts, connect_browser):
    """Patch the Config Builder's collaborators; return it, its ui and services."""
    page = importlib.import_module(CONFIG_BUILDER)
    editor_module = importlib.import_module(
        "panther.webapp.components.forms.yaml_editor"
    )
    editor_ui = MagicMock()
    editor_ui.codemirror = _CodeMirror
    storage = {}
    service = MagicMock()
    service.list_configs.return_value = []
    service.get_default_yaml.return_value = "tests: []\n"

    # The page of the address that a click opens; its browser connects at once.
    client = toasts.context.client
    client.request.query_params = {"source": "topology"}
    client.on_connect = lambda handler: connect_browser(client, handler)
    monkeypatch.setattr(page, "ui", toasts)
    monkeypatch.setattr(page, "ConfigService", lambda: service)
    monkeypatch.setattr(editor_module, "ui", editor_ui)
    monkeypatch.setattr(
        "nicegui.app", SimpleNamespace(storage=SimpleNamespace(tab=storage))
    )
    for module, name in FORM_PARTS:
        monkeypatch.setattr(importlib.import_module(module), name, MagicMock())
    return SimpleNamespace(page=page, ui=toasts, service=service, storage=storage)


@pytest.fixture
def experiments_page(monkeypatch, toasts):
    """Render the Experiments page; return its ui, service and button handlers."""
    experiments = importlib.import_module(EXPERIMENTS)
    service = MagicMock()
    service.web_observer = WebObserver()
    service.is_running = False
    service.status = "Idle"
    service.config_path = ""
    service.log_lines = []
    service.run_experiment = AsyncMock()
    config_service = MagicMock()
    config_service.return_value.list_configs_recursive.return_value = []

    monkeypatch.setattr(experiments, "ui", toasts)
    monkeypatch.setattr(experiments, "app", MagicMock())
    monkeypatch.setattr(experiments, "get_experiment_service", lambda: service)
    monkeypatch.setattr(experiments, "ConfigService", config_service)
    monkeypatch.setattr(experiments, "live_status", MagicMock())
    monkeypatch.setattr(experiments, "LogViewer", MagicMock())
    monkeypatch.setattr(experiments, "ExperimentProgress", MagicMock())

    experiments.content()
    # The Run and Stop buttons share the mock's return value: on_click order.
    clicks = toasts.button.return_value.tooltip.return_value.on_click.call_args_list
    handlers = {c.args[0].__name__: c.args[0] for c in clicks}
    path_input = toasts.input.return_value.classes.return_value
    return SimpleNamespace(
        ui=toasts, service=service, handlers=handlers, path_input=path_input
    )


def _load(builder, path):
    builder.page.content()
    _on_click(builder.ui, "Load Config File")()
    builder.ui.input.return_value.classes.return_value.value = path
    _on_click(builder.ui, "Load")()


# -- Config Builder ---------------------------------------------------------------


def test_a_loaded_config_shows_a_success_toast_top_right(builder):
    """Load Config File's success toast is green, top right."""
    builder.service.load_config.return_value = {"tests": []}
    _load(builder, CONFIG_PATH)
    builder.ui.notify.assert_called_once_with(
        f"Loaded: {CONFIG_PATH}", type="positive", position="top-right"
    )


def test_load_without_a_path_shows_a_warning_toast_top_right(builder):
    """Load Config File with no path warns, top right."""
    _load(builder, "")
    builder.ui.notify.assert_called_once_with(
        "No file path specified", type="warning", position="top-right"
    )


def test_a_missing_config_file_shows_an_error_toast_top_right(builder):
    """Load Config File on a missing file shows a red toast, top right."""
    builder.service.load_config.side_effect = FileNotFoundError(CONFIG_PATH)
    _load(builder, CONFIG_PATH)
    builder.ui.notify.assert_called_once_with(
        f"File not found: {CONFIG_PATH}", type="negative", position="top-right"
    )


def test_validation_errors_and_warnings_keep_their_colours(builder):
    """Validate shows each field error red and each field warning amber."""
    builder.service.validate_config_detailed.return_value = [
        SimpleNamespace(path="tests", message="needs a tester", severity="error"),
        SimpleNamespace(path="tests.0", message="no target", severity="warning"),
    ]
    builder.page.content()
    _on_click(builder.ui, "Validate")()
    assert builder.ui.notify.call_args_list == [
        call("tests: needs a tester", type="negative", position="top-right"),
        call("tests.0: no target", type="warning", position="top-right"),
    ]


@pytest.mark.parametrize(
    ("count", "left_out"),
    [(10, []), (13, ["Not shown: 3 of 13 findings"])],
)
def test_validate_shows_ten_findings_and_says_how_many_it_left_out(
    builder, count, left_out
):
    """Past ten findings, one amber toast says how many are not shown."""
    builder.service.validate_config_detailed.return_value = [
        SimpleNamespace(path=f"p{number}", message="m", severity="error")
        for number in range(count)
    ]
    builder.page.content()
    _on_click(builder.ui, "Validate")()
    assert builder.ui.notify.call_args_list == [
        call(f"p{number}: m", type="negative", position="top-right")
        for number in range(10)
    ] + [call(text, type="warning", position="top-right") for text in left_out]


def test_a_topology_click_keeps_its_success_toast_at_the_top(builder):
    """The success toast after a topology click stays at the top."""
    builder.service.load_config.return_value = {"tests": [{"name": "t"}]}
    builder.storage["topology_nav"] = {
        "timestamp": time.time(),
        "source": "topology",
        "config_path": CONFIG_PATH,
        "test_index": "0",
        "service_id": "server",
        "service_name": "server",
    }
    builder.page.content()
    [deferred] = [
        c.args[1] for c in builder.ui.timer.call_args_list if c.kwargs.get("once")
    ]
    deferred()
    builder.ui.notify.assert_called_once_with(
        "Loaded config from topology: server (server) → Test #1",
        type="positive",
        position="top",
    )


def test_a_topology_click_on_a_missing_file_shows_an_error_toast_top_right(builder):
    """The topology load's error toasts come from notify_error."""
    builder.service.load_config.side_effect = FileNotFoundError(CONFIG_PATH)
    builder.storage["topology_nav"] = {
        "timestamp": time.time(),
        "source": "topology",
        "config_path": CONFIG_PATH,
    }
    builder.page.content()
    [deferred] = [
        c.args[1] for c in builder.ui.timer.call_args_list if c.kwargs.get("once")
    ]
    deferred()
    builder.ui.notify.assert_called_once_with(
        f"Config file not found: {CONFIG_PATH}",
        type="negative",
        position="top-right",
    )


# -- Experiments page -------------------------------------------------------------


def test_stop_confirms_the_request_with_an_info_toast(experiments_page):
    """Stop during a run asks the service to stop and says when the run stops."""
    experiments_page.service.is_running = True
    experiments_page.handlers["on_stop"]()
    experiments_page.service.stop.assert_called_once_with()
    experiments_page.ui.notify.assert_called_once_with(
        "Stop requested: the run stops at its next checkpoint",
        type="info",
        position="top-right",
    )


def test_stop_with_no_run_active_shows_no_toast(experiments_page):
    """Stop with no run active still passes the request on but shows no toast."""
    experiments_page.service.is_running = False
    experiments_page.handlers["on_stop"]()
    experiments_page.service.stop.assert_called_once_with()
    experiments_page.ui.notify.assert_not_called()


def test_run_without_a_path_shows_a_warning_toast_top_right(experiments_page):
    """Run with an empty path warns, top right, and starts nothing."""
    experiments_page.path_input.value = "  "
    asyncio.run(experiments_page.handlers["on_run"]())
    experiments_page.service.run_experiment.assert_not_called()
    experiments_page.ui.notify.assert_called_once_with(
        "Please provide a config file path", type="warning", position="top-right"
    )


def test_a_finished_run_shows_a_success_toast_top_right(experiments_page):
    """A run that returns completed shows a green toast, top right."""

    async def completed_run(config_path):
        experiments_page.service.status = "Completed"

    experiments_page.service.run_experiment.side_effect = completed_run
    experiments_page.path_input.value = CONFIG_PATH
    asyncio.run(experiments_page.handlers["on_run"]())
    experiments_page.ui.notify.assert_called_once_with(
        "Experiment completed", type="positive", position="top-right"
    )


def test_a_run_that_raises_shows_an_error_toast_top_right(experiments_page):
    """A run that raises shows a red toast, top right."""
    experiments_page.path_input.value = CONFIG_PATH
    experiments_page.service.run_experiment.side_effect = RuntimeError("busy")
    asyncio.run(experiments_page.handlers["on_run"]())
    experiments_page.ui.notify.assert_called_once_with(
        "Experiment failed: busy", type="negative", position="top-right"
    )


def test_a_run_that_raises_names_its_error_on_the_label_and_logs_no_finish(
    experiments_page, monkeypatch
):
    """The label names the error; the log has the failure and no finished line."""
    experiments = importlib.import_module(EXPERIMENTS)
    page_logger = logging.Logger("experiments page", logging.DEBUG)
    records = []
    handler = logging.Handler(logging.DEBUG)
    handler.emit = records.append
    page_logger.addHandler(handler)
    monkeypatch.setattr(experiments, "logger", page_logger)
    experiments_page.path_input.value = CONFIG_PATH
    experiments_page.service.run_experiment.side_effect = Exception("boom")

    asyncio.run(experiments_page.handlers["on_run"]())

    status_label = experiments_page.ui.label.return_value.classes.return_value
    assert status_label.text == "Status: Error - boom"
    assert [(r.levelno, r.getMessage()) for r in records] == [
        (logging.INFO, f"User launched experiment with config: {CONFIG_PATH}"),
        (logging.ERROR, f"Experiment failed for config {CONFIG_PATH}: boom"),
    ]


# -- Every toast site -------------------------------------------------------------


def _ui_notify_calls(module):
    """Return the innermost function around each ``ui.notify`` call in *module*."""
    found = []

    def visit(node, owner):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Call) and ast.unparse(child.func) == "ui.notify":
                found.append(owner)
            visit(child, owner)

    visit(ast.parse(inspect.getsource(module)), "<module>")
    return found


def test_only_the_topology_success_toast_stays_on_ui_notify():
    """Both pages show every other toast through a notification helper."""
    experiments = importlib.import_module(EXPERIMENTS)
    config_builder = importlib.import_module(CONFIG_BUILDER)
    assert _ui_notify_calls(experiments) == []
    assert _ui_notify_calls(config_builder) == ["_auto_navigate_from_topology"]
