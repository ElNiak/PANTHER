"""``panther metrics`` names the latest experiment when no experiment has metrics.

When the output root holds experiment directories but none of them has a
``metrics/metrics.json``, the command names the one that started last and says
that the file is missing, because the run had no metrics, its cleanup has
not exported them or they were removed. Experiment directories are the ones
named by their start time, ``YYYY-MM-DD_HH-MM-SS[_name]``. An output root with
no experiment directory at all keeps the generic hint. Each hint to run with
``--enable-metrics`` is followed by one naming the config's top-level metrics
section, also when ``--experiment-dir`` names a folder without metrics. The
named line is printed with ``click.echo``, so it reaches ``CliRunner``'s output
in every test of a process.
"""

import os

from click.testing import CliRunner

from panther.cli.commands.metrics import metrics

# The hint to run with --enable-metrics
FLAG_HINT = "Run experiments with --enable-metrics to collect data."

# The line printed after each hint to run with --enable-metrics
METRICS_SECTION_HINT = (
    "A config that sets metrics: {enabled: true} at its top level collects "
    "metrics too, into the experiment folder's metrics/."
)

# What the command says of the latest experiment, after its name
NO_METRICS_FILE = (
    "has no metrics/metrics.json (it ran without metrics, its cleanup has not "
    "exported them, or they were removed)."
)


def assert_the_section_hint_follows_each_flag_hint(output):
    """Assert the output holds the flag hint, each time followed by the section hint.

    The section hint appears nowhere else, so none is printed before the line
    it adds to.

    Args:
        output: The command's output.
    """
    lines = output.splitlines()
    flags = [index for index, line in enumerate(lines) if FLAG_HINT in line]
    sections = [
        index for index, line in enumerate(lines) if METRICS_SECTION_HINT in line
    ]
    assert flags, output
    assert sections == [index + 1 for index in flags], output


def run_list(output_root):
    """Run ``panther metrics list`` on an output root.

    Args:
        output_root: The root output directory passed as ``--output-dir``.

    Returns:
        The click result.
    """
    return CliRunner().invoke(
        metrics, ["list", "--output-dir", str(output_root)], obj={}
    )


def test_names_the_newest_experiment_when_none_has_metrics(tmp_path):
    # The choice is by the start time in the name, not by modification time.
    newest = tmp_path / "2025-01-16_10-00-00_experiment_a"
    older = tmp_path / "2025-01-15_10-00-00_experiment_b"
    for directory in (newest, older):
        directory.mkdir()
        (directory / "experiment_config.yaml").write_text("experiment: probe\n")
    os.utime(newest, (1000, 1000))
    os.utime(older, (2000, 2000))

    result = run_list(tmp_path)

    assert result.exit_code == 0
    assert (
        f"Latest experiment 2025-01-16_10-00-00_experiment_a {NO_METRICS_FILE}"
        in result.output
    )
    assert "experiment_b" not in result.output
    assert_the_section_hint_follows_each_flag_hint(result.output)


def test_a_run_that_has_not_exported_is_not_said_to_lack_the_flag(tmp_path):
    # Cleanup makes metrics/ and then writes the file: a run stopped in between
    # leaves the folder only. One stopped earlier, or still running, has neither.
    (tmp_path / "2025-01-15_10-00-00_experiment_a" / "metrics").mkdir(parents=True)

    result = run_list(tmp_path)

    assert result.exit_code == 0
    assert NO_METRICS_FILE in result.output
    assert "ran without --enable-metrics" not in result.output


def test_a_folder_not_named_by_timestamp_is_not_named(tmp_path):
    experiment = tmp_path / "2025-01-15_10-00-00_experiment_a"
    stray = tmp_path / "ivy-iut-x"
    for directory in (experiment, stray):
        directory.mkdir()
    os.utime(experiment, (1000, 1000))
    os.utime(stray, (2000, 2000))

    result = run_list(tmp_path)

    assert result.exit_code == 0
    assert (
        f"Latest experiment 2025-01-15_10-00-00_experiment_a {NO_METRICS_FILE}"
        in result.output
    )
    assert "ivy-iut-x" not in result.output
    assert_the_section_hint_follows_each_flag_hint(result.output)


def test_utility_directories_are_not_named(tmp_path):
    (tmp_path / "metrics").mkdir()
    (tmp_path / "__pycache__").mkdir()

    result = run_list(tmp_path)

    assert result.exit_code == 0
    assert "Latest experiment" not in result.output
    assert_the_section_hint_follows_each_flag_hint(result.output)


def test_an_empty_output_root_keeps_the_generic_hint(tmp_path):
    result = run_list(tmp_path)

    assert result.exit_code == 0
    assert "Latest experiment" not in result.output
    assert_the_section_hint_follows_each_flag_hint(result.output)


def test_an_experiment_folder_without_metrics_names_both_ways_to_collect(tmp_path):
    experiment = tmp_path / "2025-01-15_10-00-00_experiment_a"
    experiment.mkdir()

    result = CliRunner().invoke(
        metrics, ["show", "--experiment-dir", str(experiment)], obj={}
    )

    assert result.exit_code == 0
    assert_the_section_hint_follows_each_flag_hint(result.output)
