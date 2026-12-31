"""The event viewer and the experiments table show escaped, highlighted cells.

Both tables fill their ``*_html`` row keys with ``highlight_html`` and render
them through ``v-html``, so each key must hold the cell's text escaped, with
every match of the search wrapped in a highlight span and nothing else as
markup.  The event viewer is rendered with real NiceGUI elements in a bare
client; the Experiments page with NiceGUI's ``ui`` replaced by a mock, whose
table and search input are read and driven by hand.
"""

import html
import importlib
import re
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from nicegui import ui

from panther.webapp.infra.web_observer import WebObserver

HIGHLIGHT = '<span class="panther-highlight">{}</span>'
SPAN = re.compile(r'<span class="panther-highlight">|</span>')

EVENT = {
    "event_type": "log",
    "timestamp": "2000-01-02T03:04:05.678",
    "data": "<b>bold</b> & 'quoted' \"text\"",
    "_source": "srv<1>",
}


def _no_markup_but_highlights(cell: str) -> bool:
    """Return True when *cell* holds no markup besides highlight spans."""
    return not re.search(r"[<>\"']", SPAN.sub("", cell))


@pytest.fixture
def event_table(render_client):
    """Render the event viewer for one event; return its search input and table."""
    viewer = importlib.import_module("panther.webapp.components.display.event_viewer")
    with render_client("/highlight-html-callers") as client:
        viewer.event_viewer([dict(EVENT)])
        (search,) = [e for e in client.layout.descendants() if isinstance(e, ui.input)]
        (table,) = [e for e in client.layout.descendants() if isinstance(e, ui.table)]
        yield SimpleNamespace(search=search, table=table)


def test_the_event_viewer_escapes_every_cell_without_a_query(event_table):
    (row,) = event_table.table.rows

    assert row["details_html"] == html.escape(EVENT["data"])
    assert row["source_html"] == "srv&lt;1&gt;"
    assert row["event_type_html"] == "log"
    assert row["timestamp_html"] == "2000-01-02T03:04:05"


@pytest.mark.parametrize(
    "query, details",
    [
        (
            "<b>",
            HIGHLIGHT.format("&lt;b&gt;")
            + "bold&lt;/b&gt; &amp; &#x27;quoted&#x27; &quot;text&quot;",
        ),
        (
            "&",
            "&lt;b&gt;bold&lt;/b&gt; "
            + HIGHLIGHT.format("&amp;")
            + " &#x27;quoted&#x27; &quot;text&quot;",
        ),
        (
            "'QUOTED'",
            "&lt;b&gt;bold&lt;/b&gt; &amp; "
            + HIGHLIGHT.format("&#x27;quoted&#x27;")
            + " &quot;text&quot;",
        ),
        (
            "amp",
            None,
        ),
    ],
    ids=["tag", "ampersand", "quotes", "entity-name"],
)
def test_the_event_viewer_highlights_a_query_holding_markup(
    event_table, query, details
):
    """A query is matched against the raw text, and every cell stays escaped.

    ``amp`` is not in the event's text, only in the escaping of its ``&``, so
    it selects no row.
    """
    assert len(event_table.table.rows) == 1
    event_table.search.value = query

    if details is None:
        assert event_table.table.rows == []
        return
    (row,) = event_table.table.rows
    assert row["details_html"] == details
    assert all(
        _no_markup_but_highlights(row[key])
        for key in ("details_html", "source_html", "event_type_html", "timestamp_html")
    )


def test_the_event_viewer_highlights_a_match_in_the_source(event_table):
    event_table.search.value = "<1>"

    (row,) = event_table.table.rows
    assert row["source_html"] == "srv" + HIGHLIGHT.format("&lt;1&gt;")


CONFIGS = [
    {
        "name": "a<b>&c.yaml",
        "category": "x'y",
        "summary": {"test_count": 1},
        "modified": datetime(2000, 1, 2, 3, 4),
        "path": "experiment-config/x'y/a<b>&c.yaml",
    },
    {
        "name": "plain.yaml",
        "category": "",
        "summary": {"test_count": 2},
        "modified": datetime(2000, 1, 2, 3, 4),
        "path": "experiment-config/plain.yaml",
    },
]


@pytest.fixture
def config_table(monkeypatch):
    """Render the Experiments page over two configs; return its table and search.

    ``search`` types a query into the config search input as the browser
    does, through the input's ``update:model-value`` handler.
    """
    experiments = importlib.import_module("panther.webapp.pages.experiments")
    service = MagicMock()
    service.web_observer = WebObserver()
    service.is_running = False
    service.status = "Idle"
    service.config_path = None
    service.log_lines = []
    config_service = MagicMock()
    config_service.return_value.list_configs_recursive.return_value = CONFIGS
    page_ui = MagicMock()
    # The category filter shows every category, as when the page loads.
    page_ui.select.return_value.props.return_value.classes.return_value.value = "all"
    monkeypatch.setattr(experiments, "ui", page_ui)
    monkeypatch.setattr(experiments, "app", MagicMock())
    monkeypatch.setattr(experiments, "get_experiment_service", lambda: service)
    monkeypatch.setattr(experiments, "ConfigService", config_service)
    monkeypatch.setattr(experiments, "live_status", MagicMock())
    monkeypatch.setattr(experiments, "LogViewer", MagicMock())
    monkeypatch.setattr(experiments, "ExperimentProgress", MagicMock())

    experiments.content()

    (table_call,) = [c for c in page_ui.table.call_args_list if "row_key" in c.kwargs]
    table = page_ui.table.return_value.classes.return_value
    search_input = page_ui.input.return_value.props.return_value.classes.return_value
    (handler,) = [
        c.args[1]
        for c in search_input.on.call_args_list
        if c.args[0] == "update:model-value"
    ]

    def search(query):
        handler(SimpleNamespace(args=query))
        return table.rows

    return SimpleNamespace(rows=table_call.kwargs["rows"], search=search)


def test_the_experiments_table_escapes_every_cell_without_a_query(config_table):
    first, second = config_table.rows

    assert first["name_html"] == "a&lt;b&gt;&amp;c.yaml"
    assert first["category_html"] == "x&#x27;y"
    assert (second["name_html"], second["category_html"]) == ("plain.yaml", "root")


@pytest.mark.parametrize(
    "query, name_html, category_html",
    [
        ("<b>", "a" + HIGHLIGHT.format("&lt;b&gt;") + "&amp;c.yaml", "x&#x27;y"),
        ("&C", "a&lt;b&gt;" + HIGHLIGHT.format("&amp;c") + ".yaml", "x&#x27;y"),
        ("x'y", "a&lt;b&gt;&amp;c.yaml", HIGHLIGHT.format("x&#x27;y")),
    ],
    ids=["tag", "ampersand", "quote"],
)
def test_the_experiments_table_highlights_a_query_holding_markup(
    config_table, query, name_html, category_html
):
    (row,) = config_table.search(query)

    assert (row["name_html"], row["category_html"]) == (name_html, category_html)
    assert _no_markup_but_highlights(row["name_html"])
    assert _no_markup_but_highlights(row["category_html"])


def test_the_experiments_table_does_not_match_an_entity_name(config_table):
    """``amp`` is only in the escaping of ``&``: it selects no config."""
    assert [row["name"] for row in config_table.search("&")] == ["a<b>&c.yaml"]
    assert config_table.search("amp") == []
