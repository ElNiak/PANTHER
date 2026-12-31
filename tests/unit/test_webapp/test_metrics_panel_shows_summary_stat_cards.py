"""The web UI's Metrics tab opens with the experiment's four summary cards.

``metrics_panel`` renders one stat card per ``MetricsDataLoader.get_stat_cards``
entry before the timing section, and the timing section no longer repeats the
execution time. The resource cards and the Total Errors card show a figure that
is no number as ``n/a`` beside a grey icon, and the charts leave it out and name
it below. An experiment without metrics gets a note naming both ways to collect
them. NiceGUI's ``ui`` and the ``stat_card``
component are stubbed, and the error boundary lets every exception through, so a
rendering error fails the test instead of becoming an error card.
"""

import importlib
from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest

# The package re-exports the metrics_panel function under the module's name,
# so the module itself is fetched by its dotted path.
panel_module = importlib.import_module(
    "panther.webapp.components.display.metrics_panel"
)

METRICS = {
    "summary": {
        "total_experiments": 4,
        "successful_experiments": 3,
        "failed_experiments": 1,
        "error_count": 2,
        "total_execution_time": 12.5,
    },
    "timing_metrics": {"test_case_quic_duration": 3.25},
    "phase_metrics": {},
    "resource_metrics": {},
    "error_metrics": {"total_errors": 2},
}

# Each resource section with its cards' label, average icon and usual colour.
RESOURCES = [
    ("cpu_usage", "CPU", "memory", "blue"),
    ("memory_usage", "Memory", "storage", "green"),
]


@pytest.fixture
def rendered_cards(monkeypatch):
    """Render the panel and collect each stat card's arguments.

    Args:
        monkeypatch: pytest's monkeypatch fixture.

    Returns:
        A function that renders the panel for the metrics it is given
        (``METRICS`` by default) and returns the cards as
        ``(title, value, kwargs)`` tuples, in render order.
    """
    cards = []
    monkeypatch.setattr(panel_module, "ui", MagicMock())
    monkeypatch.setattr(
        panel_module,
        "stat_card",
        lambda title, value, **kwargs: cards.append((title, value, kwargs)),
    )
    monkeypatch.setattr(panel_module, "error_boundary", lambda title: nullcontext())

    def render(metrics=METRICS):
        """Render the Metrics tab once and return the collected cards."""
        results_svc = MagicMock()
        results_svc.get_metrics_data.return_value = metrics
        panel_module.metrics_panel(results_svc, "outputs/exp")
        return cards

    return render


def cards_titled(cards, *titles):
    """Pick the cards with one of the given titles.

    Args:
        cards: The ``(title, value, kwargs)`` tuples of the rendered cards.
        *titles: The titles to keep.

    Returns:
        The matching cards, in render order.
    """
    return [card for card in cards if card[0] in titles]


def test_the_four_summary_cards_come_first(rendered_cards):
    cards = rendered_cards()

    assert cards[:4] == [
        ("Total Experiments", "4", {"color": "blue"}),
        ("Success Rate", "75.0%", {"color": "red"}),
        ("Total Execution Time", "12.50s", {"color": "purple"}),
        ("Error Count", "2", {"color": "red"}),
    ]
    assert cards[4][0] == "Timing Metrics"


def test_the_timing_section_drops_its_duplicate_execution_time(rendered_cards):
    titles = [title for title, _, _ in rendered_cards()]

    assert "Execution Time" not in titles
    assert titles.count("Total Execution Time") == 1
    assert "Timing Metrics" in titles


def test_every_card_value_is_a_string(rendered_cards):
    assert all(isinstance(value, str) for _, value, _ in rendered_cards())


@pytest.mark.parametrize(("section", "label", "icon", "color"), RESOURCES)
@pytest.mark.parametrize("peak", [None, True, -3.0])
def test_an_unreadable_peak_card_is_grey_beside_its_average(
    rendered_cards, section, label, icon, color, peak
):
    metrics = {"resource_metrics": {section: {"average": 50.0, "peak": peak}}}

    cards = rendered_cards(metrics)

    assert cards_titled(cards, f"Avg {label}", f"Peak {label}") == [
        (f"Avg {label}", "50.0%", {"icon": icon, "color": color}),
        (f"Peak {label}", "n/a", {"icon": "trending_up", "color": "grey"}),
    ]


@pytest.mark.parametrize(("section", "label", "icon", "color"), RESOURCES)
@pytest.mark.parametrize(
    ("usage", "shown_peak"),
    [
        ({"average": None, "peak": 60.0}, "60.0%"),
        # A missing peak is not unreadable: it reads as 0, as it always did.
        ({"average": None}, "0.0%"),
        # A true average read as 1.0%, a negative one as it stood.
        ({"average": True, "peak": 60.0}, "60.0%"),
        ({"average": -5.0, "peak": 60.0}, "60.0%"),
    ],
)
def test_an_unreadable_average_card_is_grey_beside_its_peak(
    rendered_cards, section, label, icon, color, usage, shown_peak
):
    cards = rendered_cards({"resource_metrics": {section: usage}})

    assert cards_titled(cards, f"Avg {label}", f"Peak {label}") == [
        (f"Avg {label}", "n/a", {"icon": icon, "color": "grey"}),
        (f"Peak {label}", shown_peak, {"icon": "trending_up", "color": color}),
    ]


# Guard: the cards of two numbers keep the text and the colours they had.
@pytest.mark.parametrize(("section", "label", "icon", "color"), RESOURCES)
@pytest.mark.parametrize(
    ("usage", "shown_peak", "peak_is_high"),
    [
        ({"average": 50.0, "peak": 85.0}, "85.0%", True),
        ({"average": 50.0, "peak": 80.0}, "80.0%", False),
        ({"average": 50.0}, "0.0%", False),
    ],
)
def test_a_readable_peak_is_orange_only_when_high(
    rendered_cards, section, label, icon, color, usage, shown_peak, peak_is_high
):
    cards = rendered_cards({"resource_metrics": {section: usage}})

    peak_color = "orange" if peak_is_high else color
    assert cards_titled(cards, f"Avg {label}", f"Peak {label}") == [
        (f"Avg {label}", "50.0%", {"icon": icon, "color": color}),
        (f"Peak {label}", shown_peak, {"icon": "trending_up", "color": peak_color}),
    ]


@pytest.mark.parametrize(("section", "label", "icon", "color"), RESOURCES)
def test_a_high_average_keeps_its_usual_colour(
    rendered_cards, section, label, icon, color
):
    # Guard: only a peak above 80% turns orange.
    usage = {"average": 85.0, "peak": 90.0}
    cards = rendered_cards({"resource_metrics": {section: usage}})

    assert cards_titled(cards, f"Avg {label}") == [
        (f"Avg {label}", "85.0%", {"icon": icon, "color": color})
    ]


@pytest.mark.parametrize(("section", "label", "icon", "color"), RESOURCES)
def test_a_missing_average_skips_both_cards(
    rendered_cards, section, label, icon, color
):
    # Guard: a missing average is not unreadable, and always skipped the pair.
    cards = rendered_cards({"resource_metrics": {section: {"peak": 60.0}}})

    assert cards_titled(cards, f"Avg {label}", f"Peak {label}") == []


@pytest.mark.parametrize("total_errors", ["3", None, True, -1])
def test_an_unreadable_error_total_card_is_grey(rendered_cards, total_errors):
    cards = rendered_cards({"error_metrics": {"total_errors": total_errors}})

    assert cards_titled(cards, "Total Errors") == [
        ("Total Errors", "n/a", {"icon": "bug_report", "color": "grey"})
    ]


# Guard: without an error total the card always read 0, and a number was shown.
@pytest.mark.parametrize(
    ("error_metrics", "value", "color"),
    [
        ({}, "0", "green"),
        # A section that is no mapping has no figure to read.
        ("not a mapping", "n/a", "grey"),
        (None, "n/a", "grey"),
        ([], "n/a", "grey"),
        ({"total_errors": 0}, "0", "green"),
        ({"total_errors": 2}, "2", "red"),
    ],
)
def test_the_error_total_card_is_green_only_without_errors(
    rendered_cards, error_metrics, value, color
):
    cards = rendered_cards({"error_metrics": error_metrics})

    assert cards_titled(cards, "Total Errors") == [
        ("Total Errors", value, {"icon": "bug_report", "color": color})
    ]


def test_an_unreadable_error_count_leaves_the_performance_unknown(rendered_cards):
    cards = rendered_cards({"summary": {"error_count": None}})

    assert cards_titled(cards, "Performance", "Error Count") == [
        ("Error Count", "n/a", {"color": "grey"}),
        ("Performance", "Unknown", {"icon": "help", "color": "grey"}),
    ]


@pytest.fixture
def drawn(monkeypatch):
    """Render the panel and collect its labels, its tables and its charts.

    Args:
        monkeypatch: pytest's monkeypatch fixture.

    Returns:
        A function that renders the panel for the metrics it is given and
        returns ``(labels, tables, charts)``: the texts, the rows of each table
        and the first series' data of each chart, in render order.
    """
    ui = MagicMock()
    monkeypatch.setattr(panel_module, "ui", ui)
    monkeypatch.setattr(panel_module, "stat_card", MagicMock())
    monkeypatch.setattr(panel_module, "error_boundary", lambda title: nullcontext())

    def render(metrics):
        results_svc = MagicMock()
        results_svc.get_metrics_data.return_value = metrics
        panel_module.metrics_panel(results_svc, "outputs/exp")
        labels = [call.args[0] for call in ui.label.call_args_list]
        tables = [call.kwargs["rows"] for call in ui.table.call_args_list]
        charts = [call.args[0]["series"] for call in ui.echart.call_args_list]
        return labels, tables, [series[0]["data"] for series in charts]

    return render


@pytest.mark.parametrize(
    ("rate", "color"),
    [
        # Compared as it stood, a text or null stopped the whole section, and
        # true drew a green bar.
        (None, "#9e9e9e"),
        ("1.0", "#9e9e9e"),
        (True, "#9e9e9e"),
        (float("nan"), "#9e9e9e"),
        (float("inf"), "#9e9e9e"),
        # Guards: a number keeps its colour, a negative one of an older file too.
        (0.8, "#4caf50"),
        (0.5, "#ff9800"),
        (0, "#f44336"),
        (-2.0, "#f44336"),
    ],
)
def test_a_phases_bar_is_grey_without_a_readable_success_rate(drawn, rate, color):
    phase = {"total_time": 3.0, "count": 1, "success_rate": rate}

    _, _, charts = drawn({"phase_metrics": {"test_execution": phase}})

    assert charts == [[{"value": 3.0, "itemStyle": {"color": color}}]]


def test_a_phase_without_a_success_rate_or_a_time_is_drawn_as_before(drawn):
    # Guard: a missing rate reads as 1.0, and a phase without a time has no bar.
    labels, _, charts = drawn(
        {"phase_metrics": {"a": {"total_time": 3.0}, "b": {"count": 1}, "c": {}}}
    )

    assert charts == [[{"value": 3.0, "itemStyle": {"color": "#4caf50"}}]]
    assert [label for label in labels if "n/a" in label] == []


def test_the_operation_table_shows_the_unreadable_timings_last(drawn):
    timing = {"bad": None, "fast": 1.0, "worse": True, "slow": 9.0}

    _, [rows], _ = drawn({"timing_metrics": timing})

    assert [(row["operation"], row["duration"]) for row in rows] == [
        ("slow", 9.0),
        ("fast", 1.0),
        ("bad", "n/a"),
        ("worse", "n/a"),
    ]


def test_a_chart_with_nothing_readable_leaves_only_the_names(drawn):
    labels, _, charts = drawn(
        {
            "phase_metrics": {"setup": {"total_time": None}, "run": {"total_time": []}},
            "error_metrics": {"error_categories": {"timeout": "2", "crash": -1}},
        }
    )

    assert charts == []
    assert labels[labels.index("Phase Durations") + 1 :][:2] == [
        "setup: n/a",
        "run: n/a",
    ]
    assert labels[labels.index("Error Distribution") + 1 :][:2] == [
        "timeout: n/a",
        "crash: n/a",
    ]


def test_the_resource_chart_says_at_how_many_times_it_has_no_value(drawn):
    samples = [
        {"name": name, "value": value, "timestamp": second}
        for second, name, value in (
            (1, "cpu_percent", 10.0),
            (2, "cpu_percent", None),
            (2, "memory_percent", "50"),
            (3, "cpu_percent", True),
            (3, "memory_percent", 51.0),
            # Two samples in one second make one point, by the readable one.
            (4, "cpu_percent", 12.0),
            (4.2, "cpu_percent", "x"),
        )
    ]

    labels, _, charts = drawn(
        {
            "resource_metrics": {"samples_count": 3},
            "raw_metrics": {"resource_metrics": samples},
        }
    )

    assert charts == [[10.0, None, None, 12.0]]
    assert [label for label in labels if "n/a" in label] == [
        "CPU % at 2 of 4 times: n/a",
        "Memory % at 1 of 4 times: n/a",
    ]


@pytest.mark.parametrize("timeline", [None, "first", 7, {}, [], ["first", None]])
def test_the_error_timeline_shows_only_mappings(drawn, timeline):
    labels, tables, _ = drawn({"error_metrics": {"error_timeline": timeline}})

    assert "Error Timeline" not in labels
    assert tables == []


def test_an_unreadable_file_is_named_instead_of_the_advice(monkeypatch):
    ui = MagicMock()
    monkeypatch.setattr(panel_module, "ui", ui)
    results_svc = MagicMock()
    results_svc.get_metrics_data.return_value = None
    results_svc.get_metrics_error.return_value = "metrics.json could not be read: why"

    panel_module.metrics_panel(results_svc, "outputs/exp")

    results_svc.get_metrics_error.assert_called_once_with("outputs/exp")
    assert [call.args for call in ui.label.call_args_list] == [
        ("No metrics data available",),
        ("metrics.json could not be read: why",),
    ]


def test_an_experiment_without_metrics_names_both_ways_to_collect(monkeypatch):
    ui = MagicMock()
    monkeypatch.setattr(panel_module, "ui", ui)
    results_svc = MagicMock()
    results_svc.get_metrics_data.return_value = None
    results_svc.get_metrics_error.return_value = None

    panel_module.metrics_panel(results_svc, "outputs/exp")

    assert [call.args for call in ui.label.call_args_list] == [
        ("No metrics data available",),
        (
            "Run the experiment with --enable-metrics, or with "
            "metrics: {enabled: true} at the top level of its config, to "
            "collect performance data in the experiment folder's metrics/.",
        ),
    ]
