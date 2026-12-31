"""The results chart numbers a test without a name from 1, by its position.

The Summary tab of an experiment's detail view draws a bar per test result,
named by the result's ``name``.  A result without one is labelled by its
position, ``Test 1`` for the first, as the Config Builder numbers its test
panels.  The page is rendered with NiceGUI's ``ui`` replaced by one mock and
a stand-in results service; the detail view opens through a row click.
"""

import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock, create_autospec

import pytest
from nicegui import ui

EXPERIMENT = {
    "date": "run-date",
    "name": "quic-run",
    "path": "outputs/quic-run",
    "status": "completed",
    "test_count": 3,
}
RESULTS = [
    {"status": "passed", "duration": 1.0},
    {"name": "named pair", "status": "failed", "duration": 2.0},
    {"status": "passed", "duration": 3.0},
]


class _Results:
    """Stand-in for ``ResultsService``: one experiment and its three results."""

    def __init__(self, _output_dir):
        pass

    def list_experiments(self):
        return [dict(EXPERIMENT)]

    def get_experiment_detail(self, name):
        return {"name": name, "status": "completed"}

    def get_aggregate_stats(self, _path):
        return {}

    def get_test_results(self, _path):
        return [dict(result) for result in RESULTS]

    def get_service_health(self, _path):
        return []

    def list_tests(self, _path):
        return []

    def read_log_lines(self, _path, tail=None):
        return []

    def get_experiment_events(self, _path):
        return []

    def unread_paths(self, _path=None):
        return []


@pytest.fixture
def results_page(monkeypatch):
    """Patch the results page's collaborators and return it with its ``ui``."""
    # Imported here, not at file top, so the page is the module now in
    # sys.modules even after a test that reloads panther.
    page = importlib.import_module("panther.webapp.pages.results")
    page_ui = MagicMock()
    monkeypatch.setattr(page, "ui", page_ui)
    monkeypatch.setattr(
        page, "app", SimpleNamespace(storage=SimpleNamespace(general={}))
    )
    monkeypatch.setattr(page, "ResultsService", _Results)
    monkeypatch.setattr(page, "stat_card", MagicMock())
    monkeypatch.setattr(page, "metrics_panel", MagicMock())
    # The page's status_badge is the real one.  The NiceGUI badge it makes can
    # raise outside a page, depending on the tests that ran before this one.
    monkeypatch.setattr(ui, "badge", create_autospec(ui.badge))
    return SimpleNamespace(page=page, ui=page_ui)


def test_unnamed_results_are_numbered_from_one_in_the_chart(results_page):
    """The chart's bars read Test 1, the named test, then Test 3."""
    results_page.page.content()
    table = results_page.ui.table.return_value.classes.return_value
    [(event, on_row_click)] = [c.args for c in table.on.call_args_list]
    assert event == "rowClick"

    row = {"name": EXPERIMENT["name"], "path": EXPERIMENT["path"]}
    on_row_click(SimpleNamespace(args=[{}, row]))

    [chart] = results_page.ui.echart.call_args_list
    assert chart.args[0]["xAxis"]["data"] == ["Test 1", "named pair", "Test 3"]
