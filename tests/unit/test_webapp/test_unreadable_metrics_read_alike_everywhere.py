"""An unreadable value of a metrics.json reads alike in every place that shows it.

PANTHER's exporter writes finite, non-negative numbers in named sections. A
hand-made or older ``metrics.json`` may hold anything else there. The web app's
Metrics tab, ``panther metrics summary`` and ``list``, and the text and CSV
exports then show ``n/a`` for the figure or leave the part out, whatever stands
in its place, and everything they show of the sound figures stays.

Each test compares what all those places show for a sound file with what they
show for the same file with one value replaced.
"""

import importlib
import json
import logging
from contextlib import nullcontext
from inspect import cleandoc
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from nicegui import json as page_json

from panther.cli.commands.metrics import metrics
from panther.webapp.services.results import ResultsService

# The package re-exports the metrics_panel function under the module's name,
# so the module itself is fetched by its dotted path.
panel_module = importlib.import_module(
    "panther.webapp.components.display.metrics_panel"
)

# What stands in a figure's place. JSON as Python reads and writes it has NaN,
# Infinity and whole numbers that no float can hold.
UNREADABLE_FIGURES = [
    pytest.param(None, id="null"),
    pytest.param(True, id="true"),
    pytest.param(False, id="false"),
    pytest.param("broken", id="text"),
    pytest.param("5", id="number-as-text"),
    pytest.param([1], id="list"),
    pytest.param({"a": 1}, id="mapping"),
    pytest.param(-5.0, id="negative"),
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="infinite"),
    pytest.param(10**400, id="400-digits"),
]
NOT_FINITE = [
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="infinite"),
    pytest.param(10**400, id="400-digits"),
]
NO_MAPPINGS = [
    pytest.param(None, id="null"),
    pytest.param(False, id="false"),
    pytest.param("broken", id="text"),
    pytest.param([1], id="list"),
    pytest.param([], id="empty-list"),
    pytest.param(7, id="number"),
    pytest.param(float("inf"), id="infinite"),
]


def sound_metrics():
    """Return metrics as the exporter writes them, with two errors in the file.

    Returns:
        A new dict on each call, for a test to change.
    """
    return {
        "export_metadata": {"timestamp": "2025-01-01", "export_format": "json"},
        "summary": {
            "total_experiments": 3,
            "successful_experiments": 3,
            "failed_experiments": 0,
            "total_test_cases": 6,
            "error_count": 0,
            "total_execution_time": 42.5,
        },
        "timing_metrics": {
            "setup": 2.5,
            "slow": 25.0,
            "total_execution_time": 42.5,
            "test_case_a_duration": 41.0,
            "timing.test_case_total_a": 40.5,
        },
        "resource_metrics": {
            "cpu_usage": {"average": 40.0, "peak": 60.0},
            "memory_usage": {"average": 50.0, "peak": 70.0},
            "samples_count": 4,
        },
        "phase_metrics": {
            "test_execution": {
                "total_time": 30.0,
                "count": 2,
                "errors": 0,
                "success_rate": 1.0,
            },
            "config_loading": {
                "total_time": 1.0,
                "count": 1,
                "errors": 0,
                "success_rate": 1.0,
            },
        },
        "error_metrics": {
            "total_errors": 0,
            "error_categories": {"timeout": 2, "crash": 1},
            "error_timeline": [
                {"phase": "p", "error_type": "t", "error_message": "first"},
                {"phase": "p", "error_type": "t", "error_message": "second"},
            ],
        },
        "raw_metrics": {
            "counters": {"tests_total": 2},
            "gauges": {"load": 1.5},
            "histograms": {"latency": [1, 2, 3]},
            "resource_metrics": [
                {"name": "cpu_percent", "value": 35.0, "timestamp": 1000.0},
                {"name": "cpu_percent", "value": 36.0, "timestamp": 1010.0},
            ],
        },
    }


def replace(data, path, value):
    """Put ``value`` at a place of nested mappings and lists.

    Args:
        data: The outermost mapping, changed in place.
        path: The keys and indexes that lead to the place.
        value: What to put there.

    Returns:
        ``data``.
    """
    *holders, last = path
    holder = data
    for key in holders:
        holder = holder[key]
    holder[last] = value
    return data


def chart_lines(options):
    """Describe the points of a chart, each with its name and colour.

    Args:
        options: The options the panel gives the chart.

    Returns:
        One line per point.
    """
    axis = [*options.get("yAxis", {}).get("data", ())]
    axis += options.get("xAxis", {}).get("data", ())
    lines = []
    for series in options["series"]:
        for index, point in enumerate(series["data"]):
            shown = point if isinstance(point, dict) else {"value": point}
            name = shown.get("name") or axis[index]
            color = shown.get("itemStyle", {}).get("color", "")
            line = f"{series.get('name', '')} {name}: {shown['value']} {color}"
            lines.append(line.strip())
    return lines


def make_reader(folder, monkeypatch):
    """Show metrics in the Metrics tab, in two commands and in two exports.

    Args:
        folder: Where to write each metrics.json, in an experiment's folder.
        monkeypatch: What puts the stand-ins for NiceGUI into the panel.

    Returns:
        A function that takes the metrics and returns every line shown, each
        after the name of its place.
    """
    monkeypatch.setattr(panel_module, "error_boundary", lambda title: nullcontext())
    numbers = iter(range(100))

    def show(data):
        experiment = folder / f"exp{next(numbers)}"
        (experiment / "metrics").mkdir(parents=True)
        (experiment / "metrics" / "metrics.json").write_text(json.dumps(data))
        return [*in_the_tab(experiment), *in_the_terminal(experiment)]

    def in_the_tab(experiment):
        lines = []

        def table(*, rows, **_):
            # The page's own encoder refuses what a browser cannot be sent.
            for row in page_json.loads(page_json.dumps(rows)):
                lines.append(f"table: {' '.join(str(v) for v in row.values())}")
            return MagicMock()

        def chart(options):
            sent = page_json.loads(page_json.dumps(options))
            lines.extend(f"chart: {line}" for line in chart_lines(sent))
            return MagicMock()

        def label(text):
            lines.append(f"label: {text}")
            return MagicMock()

        def card(title, value, color, **_):
            lines.append(f"card: {title}: {value} {color}")

        ui = SimpleNamespace(**{n: MagicMock() for n in ("row", "card", "icon")})
        ui.table, ui.echart, ui.label = table, chart, label
        monkeypatch.setattr(panel_module, "ui", ui)
        monkeypatch.setattr(panel_module, "stat_card", card)
        service = ResultsService(str(folder))
        panel_module.metrics_panel(service, str(experiment))
        return lines

    def in_the_terminal(experiment):
        lines = []
        for place, *command in (
            ("summary", "summary"),
            ("list", "list"),
            ("txt", "export", "--format", "txt"),
            ("csv", "export", "--format", "csv"),
        ):
            exported = experiment / f"export.{place}"
            if command[0] == "export":
                command += ["--output", str(exported)]
            result = CliRunner().invoke(
                metrics, [*command, "--experiment-dir", str(experiment)], obj={}
            )
            assert result.exit_code == 0, result.output
            text = exported.read_text() if exported.exists() else result.output
            lines += [f"{place}: {line.strip()}" for line in text.splitlines()]
        return [line.replace(experiment.name, "exp") for line in lines]

    return show


@pytest.fixture
def read_everywhere(tmp_path, monkeypatch):
    """Return ``make_reader``'s function for one test.

    Args:
        tmp_path: pytest's temporary folder.
        monkeypatch: pytest's monkeypatch fixture.

    Returns:
        The function that takes the metrics and returns the lines shown.
    """
    return make_reader(tmp_path, monkeypatch)


@pytest.fixture(scope="module")
def sound(tmp_path_factory):
    """Return the lines shown for the sound file, read once for all tests.

    Args:
        tmp_path_factory: pytest's tmp_path_factory fixture.

    Returns:
        The lines, not to be changed.
    """
    with pytest.MonkeyPatch.context() as monkeypatch:
        folder = tmp_path_factory.mktemp("sound")
        return tuple(make_reader(folder, monkeypatch)(sound_metrics()))


# For each place of the file, the lines that go (-) and that come (+) in all the
# places together when it holds something unreadable.
FIGURES = [
    pytest.param(path, changes, id=".".join(str(key) for key in path))
    for path, changes in (
        (
            ("summary", "total_experiments"),
            """
            - card: Total Experiments: 3 blue
            - summary: Total experiments: 3
            - txt: total_experiments: 3
            + card: Total Experiments: n/a grey
            + summary: Total experiments: n/a
            + txt: total_experiments: n/a
            """,
        ),
        (
            ("summary", "successful_experiments"),
            """
            - card: Success Rate: 100.0% green
            - card: Performance: Excellent green
            - summary: Successful: 3
            - txt: successful_experiments: 3
            + card: Success Rate: n/a grey
            + card: Performance: Unknown grey
            + summary: Successful: n/a
            + txt: successful_experiments: n/a
            """,
        ),
        (
            ("summary", "failed_experiments"),
            """
            - card: Success Rate: 100.0% green
            - card: Performance: Excellent green
            - summary: Failed: 0
            - txt: failed_experiments: 0
            + card: Success Rate: n/a grey
            + card: Performance: Unknown grey
            + summary: Failed: n/a
            + txt: failed_experiments: n/a
            """,
        ),
        (
            ("summary", "total_test_cases"),
            """
            - summary: Test cases: 6
            - txt: total_test_cases: 6
            + summary: Test cases: n/a
            + txt: total_test_cases: n/a
            """,
        ),
        (
            ("summary", "error_count"),
            """
            - card: Error Count: 0 green
            - card: Performance: Excellent green
            - summary: Error count: 0
            - txt: error_count: 0
            + card: Error Count: n/a grey
            + card: Performance: Unknown grey
            + summary: Error count: n/a
            + txt: error_count: n/a
            """,
        ),
        (
            ("summary", "total_execution_time"),
            """
            - card: Total Execution Time: 42.50s purple
            - summary: Total execution time: 42.50s
            - txt: total_execution_time: 42.50s
            + card: Total Execution Time: n/a purple
            + summary: Total execution time: n/a
            + txt: total_execution_time: n/a
            """,
        ),
        (
            ("timing_metrics", "slow"),
            """
            - table: slow 25.0
            - label: Bottlenecks
            - table: slow 25.0 25.0
            - summary: Total: 27.50s
            - txt: total_timing: 27.50s
            - csv: slow,25.0,timing
            + table: slow n/a
            + summary: Total: n/a
            + txt: total_timing: n/a
            + csv: slow,n/a,timing
            """,
        ),
        # The time of the whole run and of a whole test are not added up.
        (
            ("timing_metrics", "total_execution_time"),
            """
            - table: total_execution_time 42.5
            - csv: total_execution_time,42.5,timing
            + table: total_execution_time n/a
            + csv: total_execution_time,n/a,timing
            """,
        ),
        (
            ("timing_metrics", "test_case_a_duration"),
            """
            - table: test_case_a_duration 41.0
            - csv: test_case_a_duration,41.0,timing
            + table: test_case_a_duration n/a
            + csv: test_case_a_duration,n/a,timing
            """,
        ),
        (
            ("timing_metrics", "timing.test_case_total_a"),
            """
            - table: timing.test_case_total_a 40.5
            - csv: timing.test_case_total_a,40.5,timing
            + table: timing.test_case_total_a n/a
            + csv: timing.test_case_total_a,n/a,timing
            """,
        ),
        (
            ("resource_metrics", "cpu_usage", "average"),
            """
            - card: Avg CPU: 40.0% blue
            - card: Performance: Excellent green
            - summary: Avg CPU: 40.0%
            - txt: avg_cpu: 40.0%
            - csv: cpu_usage.average,40.0,resource
            + card: Avg CPU: n/a grey
            + card: Performance: Unknown grey
            + csv: cpu_usage.average,n/a,resource
            """,
        ),
        (
            ("resource_metrics", "memory_usage", "peak"),
            """
            - card: Peak Memory: 70.0% green
            - card: Performance: Excellent green
            - summary: Peak Memory: 70.0%
            - txt: peak_memory: 70.0%
            - csv: memory_usage.peak,70.0,resource
            + card: Peak Memory: n/a grey
            + card: Performance: Unknown grey
            + csv: memory_usage.peak,n/a,resource
            """,
        ),
        (
            ("phase_metrics", "test_execution", "total_time"),
            """
            - chart: test_execution: 30.0 #4caf50
            - csv: test_execution.total_time,30.0,phase
            + label: test_execution: n/a
            + csv: test_execution.total_time,n/a,phase
            """,
        ),
        (
            ("phase_metrics", "test_execution", "count"),
            """
            - list: test_execution (2 samples)
            - csv: test_execution.count,2,phase
            + list: test_execution (n/a samples)
            + csv: test_execution.count,n/a,phase
            """,
        ),
        (
            ("phase_metrics", "test_execution", "errors"),
            """
            - csv: test_execution.errors,0,phase
            + csv: test_execution.errors,n/a,phase
            """,
        ),
        (
            ("error_metrics", "total_errors"),
            """
            - card: Performance: Excellent green
            - card: Total Errors: 0 green
            - list: Found 12 metric(s) across 6 category(ies)
            - txt: total_errors: 0
            - csv: total_errors,0,error
            + card: Performance: Unknown grey
            + card: Total Errors: n/a grey
            + summary: Errors:
            + summary: Total: n/a
            + summary: timeout: 2
            + summary: crash: 1
            + list: Error Metrics:
            + list: errors (n/a samples)
            + list: Found 13 metric(s) across 7 category(ies)
            + txt: total_errors: n/a
            + csv: total_errors,n/a,error
            """,
        ),
        (
            ("error_metrics", "error_categories", "timeout"),
            """
            - chart: timeout: 2.0
            - txt: error_categories: {'timeout': 2, 'crash': 1}
            + label: timeout: n/a
            + summary: Errors:
            + summary: Total: 0
            + summary: timeout: n/a
            + summary: crash: 1
            + txt: error_categories: {'timeout': 'n/a', 'crash': 1}
            """,
        ),
        (
            ("raw_metrics", "resource_metrics", 0, "value"),
            """
            - chart: CPU % 1000: 35.0
            + chart: CPU % 1000: None
            + label: CPU % at 1 of 2 times: n/a
            """,
        ),
    )
]
SECTIONS = [
    pytest.param(path, changes, id=".".join(str(key) for key in path))
    for path, changes in (
        (
            ("export_metadata",),
            """
            - summary: Export Info:
            - summary: Exported at: 2025-01-01
            - txt: export_timestamp: 2025-01-01
            - txt: export_format: json
            """,
        ),
        (
            ("summary",),
            """
            - card: Total Experiments: 3 blue
            - card: Success Rate: 100.0% green
            - card: Total Execution Time: 42.50s purple
            - card: Error Count: 0 green
            - card: Performance: Excellent green
            - summary: Total experiments: 3
            - summary: Successful: 3
            - summary: Failed: 0
            - summary: Test cases: 6
            - summary: Total execution time: 42.50s
            - summary: Error count: 0
            - txt: total_experiments: 3
            - txt: successful_experiments: 3
            - txt: failed_experiments: 0
            - txt: total_test_cases: 6
            - txt: error_count: 0
            - txt: total_execution_time: 42.50s
            + card: Total Experiments: n/a grey
            + card: Success Rate: n/a grey
            + card: Total Execution Time: n/a purple
            + card: Error Count: n/a grey
            + card: Performance: Unknown grey
            + summary: Total experiments: n/a
            + summary: Successful: n/a
            + summary: Failed: n/a
            + summary: Test cases: n/a
            + summary: Total execution time: n/a
            + summary: Error count: n/a
            + txt: total_experiments: n/a
            + txt: successful_experiments: n/a
            + txt: failed_experiments: n/a
            + txt: total_test_cases: n/a
            + txt: error_count: n/a
            + txt: total_execution_time: n/a
            """,
        ),
        (
            ("timing_metrics",),
            """
            - card: Timing Metrics: 5 blue
            - label: Operation Timings
            - table: total_execution_time 42.5
            - table: test_case_a_duration 41.0
            - table: timing.test_case_total_a 40.5
            - table: slow 25.0
            - table: setup 2.5
            - label: Bottlenecks
            - table: slow 25.0 25.0
            - summary: Timing:
            - summary: Metric count: 2
            - summary: Total: 27.50s
            - list: Timing Metrics:
            - list: setup (1 samples)
            - list: slow (1 samples)
            - list: total_execution_time (1 samples)
            - list: test_case_a_duration (1 samples)
            - list: timing.test_case_total_a (1 samples)
            - list: Found 12 metric(s) across 6 category(ies)
            - txt: timing_metric_count: 2
            - txt: total_timing: 27.50s
            - csv: setup,2.5,timing
            - csv: slow,25.0,timing
            - csv: total_execution_time,42.5,timing
            - csv: test_case_a_duration,41.0,timing
            - csv: timing.test_case_total_a,40.5,timing
            + card: Timing Metrics: 0 blue
            + list: Found 7 metric(s) across 5 category(ies)
            """,
        ),
        (
            ("phase_metrics",),
            """
            - label: Phase Durations
            - chart: test_execution: 30.0 #4caf50
            - chart: config_loading: 1.0 #4caf50
            - list: Phase Metrics:
            - list: test_execution (2 samples)
            - list: config_loading (1 samples)
            - list: Found 12 metric(s) across 6 category(ies)
            - csv: test_execution.total_time,30.0,phase
            - csv: test_execution.count,2,phase
            - csv: test_execution.errors,0,phase
            - csv: test_execution.success_rate,1.0,phase
            - csv: config_loading.total_time,1.0,phase
            - csv: config_loading.count,1,phase
            - csv: config_loading.errors,0,phase
            - csv: config_loading.success_rate,1.0,phase
            + list: Found 10 metric(s) across 5 category(ies)
            """,
        ),
        (
            ("error_metrics",),
            """
            - card: Performance: Excellent green
            - card: Total Errors: 0 green
            - label: Error Distribution
            - chart: timeout: 2.0
            - chart: crash: 1.0
            - label: Error Timeline
            - table: p  t first
            - table: p  t second
            - list: Found 12 metric(s) across 6 category(ies)
            - txt: total_errors: 0
            - txt: error_categories: {'timeout': 2, 'crash': 1}
            - csv: total_errors,0,error
            + card: Performance: Unknown grey
            + card: Total Errors: n/a grey
            + summary: Errors:
            + summary: Total: n/a
            + list: Error Metrics:
            + list: errors (n/a samples)
            + list: Found 13 metric(s) across 7 category(ies)
            + txt: total_errors: n/a
            """,
        ),
        (
            ("error_metrics", "error_categories"),
            """
            - label: Error Distribution
            - chart: timeout: 2.0
            - chart: crash: 1.0
            - txt: error_categories: {'timeout': 2, 'crash': 1}
            """,
        ),
        (
            ("error_metrics", "error_timeline", 0),
            """
            - table: p  t first
            """,
        ),
        (
            ("raw_metrics", "counters"),
            """
            - list: Counters Metrics:
            - list: tests_total (1 samples)
            - list: Found 12 metric(s) across 6 category(ies)
            - csv: tests_total,2,counters
            + list: Found 11 metric(s) across 5 category(ies)
            """,
        ),
        (
            ("raw_metrics", "gauges"),
            """
            - list: Gauges Metrics:
            - list: load (1 samples)
            - list: Found 12 metric(s) across 6 category(ies)
            - csv: load,1.5,gauges
            + list: Found 11 metric(s) across 5 category(ies)
            """,
        ),
        (
            ("raw_metrics", "histograms"),
            """
            - list: Histograms Metrics:
            - list: latency (3 samples)
            - list: Found 12 metric(s) across 6 category(ies)
            - csv: latency,3,histograms
            + list: Found 11 metric(s) across 5 category(ies)
            """,
        ),
    )
]


def changed_lines(before, after):
    """Return what differs between two lists of lines.

    Args:
        before: The lines shown for the sound file.
        after: The lines shown for the changed one.

    Returns:
        The lines that went, each after ``-``, then those that came, after ``+``.
    """
    gone = [f"- {line}" for line in before if line not in after]
    return gone + [f"+ {line}" for line in after if line not in before]


@pytest.mark.parametrize("value", UNREADABLE_FIGURES)
@pytest.mark.parametrize(("path", "changes"), FIGURES)
def test_an_unreadable_figure_changes_only_its_own_lines(
    read_everywhere, sound, path, changes, value
):
    changed = read_everywhere(replace(sound_metrics(), path, value))

    assert changed_lines(sound, changed) == cleandoc(changes).splitlines()


@pytest.mark.parametrize("value", NO_MAPPINGS)
@pytest.mark.parametrize(("path", "changes"), SECTIONS)
def test_a_part_that_is_no_mapping_changes_only_its_own_lines(
    read_everywhere, sound, path, changes, value
):
    changed = read_everywhere(replace(sound_metrics(), path, value))

    assert changed_lines(sound, changed) == cleandoc(changes).splitlines()


# A mapping there has rows of its own in the CSV export, as it always had.
@pytest.mark.parametrize(
    "value", [kind for kind in UNREADABLE_FIGURES if kind.id != "mapping"]
)
def test_an_unreadable_sample_count_keeps_the_resources_in_the_list(
    read_everywhere, sound, value
):
    path = ("resource_metrics", "samples_count")
    changed = read_everywhere(replace(sound_metrics(), path, value))

    assert changed_lines(sound, changed) == [
        "- summary: Samples: 4",
        "- list: cpu_usage (4 samples)",
        "- list: memory_usage (4 samples)",
        "- txt: resource_samples: 4",
        "+ summary: Samples: n/a",
        "+ list: cpu_usage (n/a samples)",
        "+ list: memory_usage (n/a samples)",
        "+ txt: resource_samples: n/a",
    ]


@pytest.mark.parametrize("value", UNREADABLE_FIGURES)
def test_an_unreadable_counter_has_a_csv_row_that_reads_as_no_number(
    read_everywhere, value
):
    path = ("raw_metrics", "counters", "tests_total")
    lines = read_everywhere(replace(sound_metrics(), path, value))

    assert "csv: tests_total,n/a,counters" in lines


# A gauge may be negative, and a histogram holds a list: only a number that is
# not finite is unreadable there. The files of older versions hold negative
# success rates, and the lowest reading is no count, time, average or peak.
@pytest.mark.parametrize("value", NOT_FINITE)
@pytest.mark.parametrize(
    ("path", "row"),
    [
        (("raw_metrics", "gauges", "load"), "load,n/a,gauges"),
        (("raw_metrics", "histograms", "latency"), "latency,n/a,histograms"),
        (
            ("phase_metrics", "test_execution", "success_rate"),
            "test_execution.success_rate,n/a,phase",
        ),
        (("resource_metrics", "cpu_usage", "min"), "cpu_usage.min,n/a,resource"),
    ],
    ids=["gauge", "histogram", "success-rate", "minimum"],
)
def test_any_other_number_that_is_not_finite_has_a_csv_row_without_it(
    read_everywhere, path, row, value
):
    assert f"csv: {row}" in read_everywhere(replace(sound_metrics(), path, value))


def test_other_csv_values_stay_as_the_file_holds_them(read_everywhere):
    # Guard: they are no counts, times, averages or peaks.
    data = sound_metrics()
    data["raw_metrics"]["gauges"] = {"offset": -2.5, "mode": "fast", "on": True}
    data["phase_metrics"]["test_execution"]["success_rate"] = -2.0
    data["resource_metrics"]["cpu_usage"]["min"] = -1.0

    rows = [line for line in read_everywhere(data) if line.startswith("csv: ")]

    assert "csv: offset,-2.5,gauges" in rows
    assert "csv: mode,fast,gauges" in rows
    assert "csv: on,True,gauges" in rows
    assert "csv: test_execution.success_rate,-2.0,phase" in rows
    assert "csv: cpu_usage.min,-1.0,resource" in rows


@pytest.mark.parametrize("value", [10**30, 2**64], ids=["31-digits", "2-to-the-64"])
def test_the_tab_shows_a_whole_number_the_page_cannot_be_sent(read_everywhere, value):
    data = replace(sound_metrics(), ("timing_metrics", "slow"), value)
    data["phase_metrics"]["test_execution"]["total_time"] = value
    data["error_metrics"]["error_categories"]["timeout"] = value
    data["raw_metrics"]["resource_metrics"][0]["value"] = value

    lines = read_everywhere(data)

    # The operation table, and the bottlenecks' with an average and a total
    assert f"table: slow {float(value)}" in lines
    assert f"table: slow {float(value)} {float(value)}" in lines
    assert f"chart: test_execution: {float(value)} #4caf50" in lines
    assert f"chart: timeout: {float(value)}" in lines
    assert f"chart: CPU % 1000: {float(value)}" in lines


def test_a_name_keeps_its_signs_beside_an_unreadable_figure(read_everywhere):
    name = 'a,"b" | *c* <b>'
    data = {
        "timing_metrics": {name: None},
        "phase_metrics": {name: {"total_time": None, "count": None}},
        "error_metrics": {"error_categories": {name: None}},
    }

    lines = read_everywhere(data)

    assert f"table: {name} n/a" in lines
    # Under the phase chart, and under the error chart
    assert lines.count(f"label: {name}: n/a") == 2
    assert f"summary: {name}: n/a" in lines
    assert f"list: {name} (n/a samples)" in lines
    assert 'csv: "a,""b"" | *c* <b>",n/a,timing' in lines


def show_values(tmp_path, data, *args):
    """Run ``panther metrics show`` on ``data``.

    Args:
        tmp_path: The folder to use as the experiment's.
        data: The metrics to show.
        *args: More arguments for the command.

    Returns:
        The lines printed, stripped, without the empty ones.
    """
    (tmp_path / "metrics").mkdir()
    (tmp_path / "metrics" / "metrics.json").write_text(json.dumps(data))
    result = CliRunner().invoke(
        metrics, ["show", *args, "--experiment-dir", str(tmp_path)], obj={}
    )
    assert result.exit_code == 0, result.output
    return [line.strip() for line in result.output.splitlines() if line.strip()]


@pytest.mark.parametrize("value", UNREADABLE_FIGURES)
def test_show_prints_the_value_the_file_holds(tmp_path, value):
    data = replace(sound_metrics(), ("error_metrics", "total_errors"), value)
    replace(data, ("phase_metrics", "test_execution", "count"), value)

    lines = show_values(tmp_path, data)

    assert "n/a" not in " ".join(lines)
    assert "errors:" in lines
    assert "test_execution:" in lines
    assert lines[-1] == "Metrics data displayed"


@pytest.mark.parametrize("value", NO_MAPPINGS)
@pytest.mark.parametrize(
    ("path", "gone"),
    [
        (("timing_metrics",), "slow:"),
        (("phase_metrics",), "test_execution:"),
        (("raw_metrics", "counters"), "tests_total:"),
        (("error_metrics",), "errors:"),
    ],
    ids=["timing", "phase", "counters", "error"],
)
def test_show_leaves_out_a_section_that_is_no_mapping(tmp_path, path, gone, value):
    data = replace(sound_metrics(), ("error_metrics", "total_errors"), 1)

    lines = show_values(tmp_path, replace(data, path, value))

    assert gone not in lines
    assert "cpu_usage:" in lines


@pytest.mark.parametrize("value", NO_MAPPINGS)
def test_show_leaves_out_an_entry_that_is_no_mapping(tmp_path, value):
    data = sound_metrics()
    data["error_metrics"] = {"total_errors": 1, "error_categories": value}
    data["raw_metrics"]["errors"] = [
        value,
        {"metadata": value},
        {"metadata": {"error_message": "refused"}},
    ]

    assert show_values(tmp_path, data, "--metric", "errors")[1:-1] == [
        "errors:",
        "error_summary: [error]",
        "total_errors: 1",
        "error: unknown  [error]",
        "error: refused  [error]",
    ]


@pytest.mark.parametrize("value", NO_MAPPINGS)
def test_show_leaves_out_a_sample_that_is_no_mapping(tmp_path, value):
    data = replace(sound_metrics(), ("raw_metrics", "resource_metrics", 0), value)
    del data["raw_metrics"]["resource_metrics"][1]["timestamp"]

    lines = show_values(tmp_path, data, "--metric", "cpu_percent")

    assert lines[1:-1] == ["cpu_percent:", "36.0000  [resource]"]


@pytest.fixture
def logged(monkeypatch):
    """Collect every line that is logged at INFO or above, by any logger.

    Args:
        monkeypatch: pytest's monkeypatch fixture.

    Returns:
        The list of lines, which grows as they are logged.
    """
    lines = []

    def collect(logger, record):
        if record.levelno >= logging.INFO:
            lines.append(f"{record.levelname} {record.getMessage()}")

    monkeypatch.setattr(logging.Logger, "callHandlers", collect)
    return lines


def test_nothing_is_logged_for_an_unreadable_value(read_everywhere, logged):
    data = sound_metrics()
    for case in FIGURES:
        replace(data, case.values[0], None)
    replace(data, ("export_metadata",), None)
    replace(data, ("raw_metrics", "counters"), None)

    assert "card: Total Experiments: n/a grey" in read_everywhere(data)
    assert logged == []


def test_one_warning_is_logged_for_a_file_that_cannot_be_read(tmp_path, logged):
    # The control of the test above: the same capture sees the loader's warning.
    (tmp_path / "metrics").mkdir()
    metrics_file = tmp_path / "metrics" / "metrics.json"
    metrics_file.write_text("[]")

    assert ResultsService(str(tmp_path)).get_metrics_data(str(tmp_path)) is None

    assert logged == [
        f"WARNING Failed to load metrics from {metrics_file}: "
        "its top level is not a JSON object"
    ]
