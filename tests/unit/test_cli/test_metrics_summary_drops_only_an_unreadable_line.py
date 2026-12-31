"""``panther metrics summary`` says which figures of a metrics.json it cannot read.

PANTHER's exporter writes numbers, but a hand-made or older ``metrics.json`` may
hold null, a boolean, a string or a negative number for a count, a time, an
average or a peak. The summary, and the text export that prints the same
figures, leave out the line of an unreadable average or peak only, and show any
other unreadable figure as ``n/a``, in a block that is there for that figure
alone if need be. A missing key keeps the reading it had.
"""

import json

import pytest
from click.testing import CliRunner

from panther.cli.commands.metrics import metrics

RESOURCES = [("cpu_usage", "CPU"), ("memory_usage", "Memory")]


def write_metrics(experiment_dir, data):
    """Write ``data`` as the experiment folder's ``metrics/metrics.json``.

    Args:
        experiment_dir: The experiment folder.
        data: The metrics to write.
    """
    (experiment_dir / "metrics").mkdir()
    (experiment_dir / "metrics" / "metrics.json").write_text(json.dumps(data))


def summary_blocks(experiment_dir, data):
    """Run ``panther metrics summary`` on ``data`` and split what it prints.

    Args:
        experiment_dir: The folder to use as the experiment's.
        data: The metrics to summarise.

    Returns:
        The lines under each heading, stripped, keyed by the heading's text.
    """
    write_metrics(experiment_dir, data)
    result = CliRunner().invoke(
        metrics, ["summary", "--experiment-dir", str(experiment_dir)], obj={}
    )
    assert result.exit_code == 0, result.output

    blocks = {}
    heading = None
    for line in result.output.splitlines():
        text = line.strip()
        if not text:
            heading = None
        elif heading is not None:
            blocks[heading].append(text)
        elif text.endswith(":"):
            heading = text
            blocks[heading] = []
    return blocks


@pytest.mark.parametrize(("section", "label"), RESOURCES)
def test_a_valid_peak_is_shown_without_its_unreadable_average(tmp_path, section, label):
    data = {
        "resource_metrics": {
            section: {"average": None, "peak": 60.0},
            "samples_count": 4,
        }
    }

    blocks = summary_blocks(tmp_path, data)

    assert blocks["Resources:"] == [f"Peak {label}: 60.0%", "Samples: 4"]


@pytest.mark.parametrize(("section", "label"), RESOURCES)
def test_a_valid_average_is_shown_without_its_unreadable_peak(tmp_path, section, label):
    data = {
        "resource_metrics": {
            section: {"average": 50.0, "peak": True},
            "samples_count": 4,
        }
    }

    blocks = summary_blocks(tmp_path, data)

    assert blocks["Resources:"] == [f"Avg {label}: 50.0%", "Samples: 4"]


def test_an_unreadable_timing_value_makes_the_timing_total_unavailable(tmp_path):
    data = {"timing_metrics": {"setup": 2.5, "teardown": None}}

    blocks = summary_blocks(tmp_path, data)

    assert blocks["Timing:"] == ["Metric count: 2", "Total: n/a"]


def test_an_unreadable_error_total_still_shows_the_errors_block(tmp_path):
    data = {
        "error_metrics": {
            "total_errors": "3",
            "error_categories": {"timeout": 2, "crash": None},
        }
    }

    blocks = summary_blocks(tmp_path, data)

    assert blocks["Errors:"] == ["Total: n/a", "timeout: 2", "crash: n/a"]


@pytest.mark.parametrize("errors", [{"total_errors": 0}, {}], ids=["zero", "none"])
def test_an_unreadable_category_count_opens_the_errors_block(tmp_path, errors):
    # No line of the summary told that a count was unreadable.
    data = {"error_metrics": {**errors, "error_categories": {"timeout": None}}}

    blocks = summary_blocks(tmp_path, data)

    assert blocks["Errors:"] == ["Total: 0", "timeout: n/a"]


def test_readable_categories_without_an_error_give_no_errors_block(tmp_path):
    # Guard: with a total of 0 and nothing unreadable there was never a block.
    data = {"error_metrics": {"total_errors": 0, "error_categories": {"timeout": 2}}}

    assert "Errors:" not in summary_blocks(tmp_path, data)


@pytest.mark.parametrize(
    ("samples", "shown"), [(12, "12"), (0, "0"), ("4", "n/a"), (None, "n/a")]
)
@pytest.mark.parametrize("usage", [{}, {"cpu_usage": {"average": None, "peak": None}}])
def test_a_sample_count_opens_the_resources_block(tmp_path, usage, samples, shown):
    data = {"resource_metrics": {**usage, "samples_count": samples}}

    blocks = summary_blocks(tmp_path, data)

    assert blocks["Resources:"] == [f"Samples: {shown}"]


def test_unreadable_counts_and_times_stand_beside_both_resources(tmp_path):
    data = {
        "summary": {"total_experiments": 2, "total_execution_time": "42.5"},
        "resource_metrics": {
            "cpu_usage": {"average": 40.0, "peak": 60.0},
            "memory_usage": {"average": 50.0, "peak": 70.0},
            "samples_count": True,
        },
    }
    data["summary"]["failed_experiments"] = None

    blocks = summary_blocks(tmp_path, data)

    assert blocks["Overview:"] == [
        "Total experiments: 2",
        "Successful: 0",
        "Failed: n/a",
        "Test cases: 0",
        "Total execution time: n/a",
        "Error count: 0",
    ]
    assert blocks["Resources:"] == [
        "Avg CPU: 40.0%",
        "Peak CPU: 60.0%",
        "Avg Memory: 50.0%",
        "Peak Memory: 70.0%",
        "Samples: n/a",
    ]


@pytest.mark.parametrize("resources", [{}, {"resource_metrics": {}}])
def test_missing_figures_give_no_resources_and_no_errors_block(tmp_path, resources):
    # Guard: with no average, no peak and no error there was never such a block,
    # although the sample count and the error total are read as 0. A run without
    # resource monitoring writes the empty section.
    data = {"summary": {"total_experiments": 1}, **resources}
    blocks = summary_blocks(tmp_path, data)

    assert blocks["Overview:"][0] == "Total experiments: 1"
    assert "Resources:" not in blocks
    assert "Errors:" not in blocks


def test_a_missing_peak_reads_as_zero_beside_its_average(tmp_path):
    # Guard: a missing key is not unreadable, and reads as it always did.
    data = {"resource_metrics": {"cpu_usage": {"average": 50.0}}}

    blocks = summary_blocks(tmp_path, data)

    assert blocks["Resources:"] == ["Avg CPU: 50.0%", "Peak CPU: 0.0%", "Samples: 0"]


def test_the_text_export_reads_unreadable_figures_as_the_summary_does(tmp_path):
    data = {
        "timing_metrics": {"setup": True},
        "resource_metrics": {
            "cpu_usage": {"average": -5.0, "peak": 60.0},
            "memory_usage": {"average": 50.0, "peak": None},
            "samples_count": "4",
        },
        "error_metrics": {"total_errors": None},
    }
    write_metrics(tmp_path, data)
    exported = tmp_path / "export.txt"

    result = CliRunner().invoke(
        metrics,
        [
            "export",
            "--format",
            "txt",
            "--output",
            str(exported),
            "--experiment-dir",
            str(tmp_path),
        ],
        obj={},
    )

    assert result.exit_code == 0, result.output
    assert exported.read_text(encoding="utf-8").splitlines()[4:] == [
        "timing_metric_count: 1",
        "total_timing: n/a",
        "peak_cpu: 60.0%",
        "avg_memory: 50.0%",
        "resource_samples: n/a",
        "total_errors: n/a",
    ]
