"""An experiment's window shows its list status, and shows an odd value as text.

A click on a row of the Results list opens the experiment's window, with the
row's own status as a badge beside the title. Its Events tab shows the text of a
plain-text line of ``experiment_events.log``. A value of an event or of a test
that is not of the type PANTHER writes, such as a null event type, a numeric
timestamp or an error message that is an object, is shown as text or left out,
and the events and tests beside it are still shown.

The page, the event viewer and the test panel are rendered with real NiceGUI
elements in a bare client, over result folders written for each test.
"""

import importlib
import json
import re
from types import SimpleNamespace

import pytest

RUN = "2026-01-15_10-00-00_run"
TEST = "quic_handshake"
SOUND = {
    "event_type": "test.started",
    "timestamp": "2026-01-15T10:00:00",
    "data": {"test_name": "handshake"},
}


def _shown(client, kind):
    """Return the rendered elements of one NiceGUI class, in page order."""
    return [e for e in client.layout.descendants() if isinstance(e, kind)]


def _labels(client):
    from nicegui import ui

    return [label.text for label in _shown(client, ui.label)]


def _event_tables(client):
    """Return the event tables, told from the others by their column."""
    from nicegui import ui

    return [
        table
        for table in _shown(client, ui.table)
        if any(column["name"] == "event_type" for column in table.columns)
    ]


def _click(table, row):
    """Click a row of a table, as the browser reports it."""
    (on_row_click,) = [
        listener.handler
        for listener in table._event_listeners.values()
        if listener.type == "rowClick"
    ]
    on_row_click(SimpleNamespace(args=[{}, row, 0]))


@pytest.fixture
def run(tmp_path):
    """Create an experiment folder with one test folder."""
    folder = tmp_path / RUN
    (folder / TEST).mkdir(parents=True)
    (folder / TEST / "test.log").write_text("")
    return folder


@pytest.fixture
def results_page(run, monkeypatch):
    """Return the Results page, set to read the experiment's output directory."""
    # Imported here, not at file top, so the page is the module now in
    # sys.modules even after a test that reloads panther.
    page = importlib.import_module("panther.webapp.pages.results")
    storage = SimpleNamespace(general={"output_dir": str(run.parent)})
    monkeypatch.setattr(page, "app", SimpleNamespace(storage=storage))
    return page


def _open_window(client, page):
    """Render the page and click its one experiment; return that row."""
    from nicegui import ui

    page.content()
    (table,) = _shown(client, ui.table)
    (row,) = table.rows
    _click(table, row)
    return row


@pytest.mark.parametrize(
    "status, color",
    [
        ("completed", "green"),
        ("failed", "red"),
        ("interrupted", "orange"),
        ("timeout", "deep-orange"),
        ("unknown", "grey"),
        ("FAILED", "red"),
        ("In_Progress", "amber"),
        ("stopped", "orange"),
        ("no such status", "grey"),
    ],
)
def test_the_window_shows_the_list_status_beside_its_title(
    run, results_page, render_client, status, color
):
    from nicegui import ui

    (run / "experiment_summary.json").write_text(json.dumps({"status": status}))

    with render_client("/results-window-status") as client:
        row = _open_window(client, results_page)

        assert (row["status"], row["status_color"]) == (status, color)
        (title,) = [
            label
            for label in _shown(client, ui.label)
            if label.text == f"Experiment: {RUN}"
        ]
        (badge,) = [
            e for e in title.parent_slot.parent.descendants() if isinstance(e, ui.badge)
        ]
        assert (badge.text, badge.background_color) == (status.capitalize(), color)


def test_the_list_paints_a_status_with_the_colour_of_its_row(
    run, results_page, render_client
):
    """The badge is drawn in the browser, so only its template is checked."""
    from nicegui import ui

    with render_client("/results-list-status-colour") as client:
        results_page.content()
        (table,) = _shown(client, ui.table)
        template = table.slots["body-cell-status"].template

    assert re.findall(r':color="([^"]*)"', template) == ["props.row.status_color"]


def test_the_window_shows_the_status_the_open_list_shows(
    run, results_page, render_client
):
    """A folder that changed after the list was drawn does not split the two."""
    from nicegui import ui

    with render_client("/results-window-later-file") as client:
        results_page.content()
        (table,) = _shown(client, ui.table)
        (row,) = table.rows
        assert row["status"] == "unknown"
        (run / "FAILED").touch()

        _click(table, row)

        assert "Unknown" in [badge.text for badge in _shown(client, ui.badge)]
        assert "Failed" not in [badge.text for badge in _shown(client, ui.badge)]


def test_the_cards_and_the_filter_follow_a_status_worked_out_from_the_logs(
    run, results_page, render_client
):
    from nicegui import ui

    (run / "EXPERIMENT_REPORT.md").write_text("# report\n")
    (run / TEST / "test.log").write_text("10:00:00 - ERROR - it broke\n")

    with render_client("/results-worked-out-status") as client:
        results_page.content()
        (table,) = _shown(client, ui.table)
        labels = _labels(client)
        assert labels[labels.index("Completed") + 1] == "0"
        assert labels[labels.index("Failed") + 1] == "1"

        (status_filter,) = _shown(client, ui.select)
        status_filter.value = "completed"
        assert table.rows == []
        status_filter.value = "failed"
        assert [row["name"] for row in table.rows] == [RUN]


def test_the_events_tab_shows_the_text_of_a_plain_line(
    run, results_page, render_client
):
    (run / "experiment_events.log").write_text(
        f"10:00:00 - INFO - a <plain> line\n[1]\n{json.dumps(SOUND)}\n"
    )

    with render_client("/results-plain-lines") as client:
        _open_window(client, results_page)

        (table,) = _event_tables(client)
        assert [(r["event_type"], r["details"]) for r in table.rows] == [
            ("log", "10:00:00 - INFO - a <plain> line"),
            ("log", "[1]"),
            ("test.started", "Test started: handshake"),
        ]
        assert table.rows[0]["details_html"] == (
            "10:00:00 - INFO - a &lt;plain&gt; line"
        )
        # The timeline shows it too, in its own label.
        assert "10:00:00 - INFO - a <plain> line" in _labels(client)


def test_a_log_event_that_names_something_keeps_its_summary(render_client):
    viewer = importlib.import_module("panther.webapp.components.display.event_viewer")
    event = {"event_type": "log", "data": {"message": "text", "name": "server"}}

    with render_client("/results-named-log-event") as client:
        viewer.event_viewer([event])

        (table,) = _event_tables(client)
        assert [row["details"] for row in table.rows] == ["log: server"]


@pytest.fixture
def show_events(render_client):
    """Return a function that renders events and gives the client."""
    viewer = importlib.import_module("panther.webapp.components.display.event_viewer")
    with render_client("/results-odd-events") as client:

        def show(events):
            viewer.event_viewer(events)
            return client

        yield show


def test_events_of_odd_types_and_times_are_shown_beside_the_others(show_events):
    from nicegui import ui

    odd = [
        {"event_type": None, "timestamp": None},
        {"event_type": ["a"], "timestamp": 5},
        {"event_type": {"b": 1}, "timestamp": ["x"]},
        {"event_type": 7, "timestamp": 1768471200.25},
        {},
    ]
    client = show_events([*odd, SOUND])

    (table,) = _event_tables(client)
    assert [(r["event_type"], r["timestamp"]) for r in table.rows] == [
        ("unknown", ""),
        ("['a']", "5"),
        ("{'b': 1}", "['x']"),
        ("7", "1768471200.25"),
        ("unknown", ""),
        ("test.started", "2026-01-15T10:00:00"),
    ]
    # The timeline names each event's type and time in labels of its own.
    labels = _labels(client)
    for text in ("['a']", "5", "{'b': 1}", "['x']", "7", "test.started"):
        assert text in labels
    (type_filter,) = _shown(client, ui.select)
    type_filter.value = "['a']"
    assert [r["event_type"] for r in table.rows] == ["['a']"]
    type_filter.value = "unknown"
    assert [r["event_type"] for r in table.rows] == ["unknown", "unknown"]


@pytest.mark.parametrize(
    "event_type, data",
    [
        ("command.executed", {"command": None}),
        ("metrics.collected", {"metrics": 5}),
        ("experiment.completed", {"summary": "all done"}),
        ("step.execution_completed", {"duration": "long"}),
        ("step.execution_completed", {"duration": 10**400}),
    ],
    ids=["null", "number", "text", "text-duration", "too-large"],
)
def test_an_event_that_cannot_be_summarised_shows_its_data(
    show_events, event_type, data
):
    client = show_events([{"event_type": event_type, "data": data}, SOUND])

    (table,) = _event_tables(client)
    assert [row["details"] for row in table.rows] == [
        str(data)[:100],
        "Test started: handshake",
    ]


def test_an_event_whose_summary_raises_a_key_error_shows_its_data(
    show_events, monkeypatch
):
    """Python 3.12 and newer raise it for a long command that is an object."""
    viewer = importlib.import_module("panther.webapp.components.display.event_viewer")
    summarize = viewer.EventSummarizer.summarize_event

    def refuse_a_command(event_type, data):
        if event_type == "command.executed":
            raise KeyError(slice(None, 47, None))
        return summarize(event_type, data)

    monkeypatch.setattr(
        viewer.EventSummarizer, "summarize_event", staticmethod(refuse_a_command)
    )
    data = {"command": {str(n): n for n in range(60)}}

    client = show_events([{"event_type": "command.executed", "data": data}, SOUND])

    (table,) = _event_tables(client)
    assert [row["details"] for row in table.rows] == [
        str(data)[:100],
        "Test started: handshake",
    ]


def test_a_value_nested_too_deeply_to_show_hides_no_other_event(show_events):
    deep = []
    for _ in range(100_000):
        deep = [deep]
    try:
        str(deep)
    except RecursionError:
        pass
    else:
        pytest.skip("this Python shows a value at any depth")
    events = [
        {"event_type": deep, "timestamp": deep, "data": deep},
        {"event_type": "test.started", "data": {"test_name": deep}},
        SOUND,
    ]

    client = show_events(events)

    note = "(nested too deeply to show)"
    (table,) = _event_tables(client)
    assert [(r["event_type"], r["details"]) for r in table.rows] == [
        (note, note),
        ("test.started", note),
        ("test.started", "Test started: handshake"),
    ]


def test_every_shown_cell_can_be_sent_to_the_browser(show_events):
    """JSON can spell half of a character pair, which no UTF-8 text can hold."""
    half = "a\ud800b"
    events = [
        {"event_type": half, "timestamp": half, "data": half, "_source": half},
        {"event_type": "log", "data": {"message": half}},
        {"event_type": "test.started", "data": {"test_name": half}},
        {"event_type": "x", "data": [half], "_source": 10**30},
    ]
    client = show_events(events)
    from nicegui import json as browser_json

    (table,) = _event_tables(client)
    assert [row["details"] for row in table.rows] == [
        "a?b",
        "a?b",
        "Test started: a?b",
        "['a\\ud800b']",
    ]
    assert browser_json.dumps(table.rows)
    for text in _labels(client):
        assert text.encode("utf-8")


def _record_tests(run, results):
    summary = {"status": "completed", "tests": {"results": results}}
    (run / "experiment_summary.json").write_text(json.dumps(summary))


def _open_tests(client, page):
    """Open the experiment's window and return its table of tests."""
    from nicegui import ui

    _open_window(client, page)
    (table,) = [
        t
        for t in _shown(client, ui.table)
        if any(column["name"] == "services" for column in t.columns)
    ]
    return table


def test_a_test_with_odd_fields_is_listed_and_opens(run, results_page, render_client):
    odd = {
        "name": TEST,
        "status": ["x"],
        "duration": "long",
        "error_message": {"code": 5},
    }
    _record_tests(run, [odd, {"name": "other", "status": "passed", "duration": 2.5}])

    with render_client("/results-odd-test") as client:
        table = _open_tests(client, results_page)
        assert [(r["name"], r["status"], r["duration"]) for r in table.rows] == [
            (TEST, "unknown", "-"),
            ("other", "passed", "2.5"),
        ]

        _click(table, table.rows[0])

        labels = _labels(client)
        assert labels.count(TEST) == 1
        assert "{'code': 5}" in labels
        assert "No service logs found." in labels
        assert [text for text in labels if text.endswith(": Error")] == []


def test_a_test_whose_name_leaves_the_folder_opens_nothing(
    run, results_page, render_client
):
    (run.parent / "outside" / "analysis").mkdir(parents=True)
    (run.parent / "outside" / "analysis" / "secret.json").write_text("{}")
    _record_tests(run, [{"name": "../outside"}, {"name": TEST}])

    with render_client("/results-outside-name") as client:
        table = _open_tests(client, results_page)
        assert [(r["name"], r["has_analysis"]) for r in table.rows] == [
            ("../outside", "-"),
            (TEST, "-"),
        ]

        _click(table, table.rows[0])

        assert "No details available for this test." in _labels(client)
