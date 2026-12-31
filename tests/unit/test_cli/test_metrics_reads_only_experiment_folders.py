"""``panther metrics`` reads and clears only experiment folders.

Without ``--experiment-dir``, every ``panther metrics`` subcommand looks only at
the folders the experiment manager names by their start time,
``YYYY-MM-DD_HH-MM-SS[_name]``. Another folder in the output directory that
holds a ``metrics/metrics.json`` (``ivy-iut-x`` here) is neither read nor
cleared, even when it is the newest. When no experiment folder holds metrics but
such a folder does, the advice names it and ``--experiment-dir``, beside the
``--enable-metrics`` lines; a name with a non-printable character is written
in bash's ``$'...'`` form. The line ends with the path, without a full stop that
would be pasted with it. A folder that cannot be opened is named as such and
does not stop the advice, and an ``--output-dir`` that is a file is refused.
``panther metrics clear`` names the same folders when it finds nothing to clear.
The advice is printed with ``click.echo``, so it reaches ``CliRunner``'s output.
"""

import json
import os
import shlex

import pytest
from click.testing import CliRunner

from panther.cli.commands.metrics import metrics


def make_output_root(root):
    """Lay out an older experiment folder and a newer stray folder with metrics.

    Args:
        root: The output directory to fill.

    Returns:
        The ``(experiment, stray)`` folder paths.
    """
    experiment = root / "2025-01-15_10-00-00_exp"
    stray = root / "ivy-iut-x"
    for directory, total in ((experiment, 1), (stray, 99)):
        (directory / "metrics").mkdir(parents=True)
        (directory / "metrics" / "metrics.json").write_text(
            json.dumps({"summary": {"total_experiments": total}})
        )
    os.utime(experiment, (1000, 1000))
    os.utime(stray, (2000, 2000))
    return experiment, stray


def make_stray_with_metrics(root, name="ivy-iut-x"):
    """Make a folder not named by start time that holds a ``metrics.json``.

    Args:
        root: The output directory to fill.
        name: The folder's name.

    Returns:
        The stray folder's path.
    """
    stray = root / name
    (stray / "metrics").mkdir(parents=True)
    (stray / "metrics" / "metrics.json").write_text(
        json.dumps({"summary": {"total_experiments": 99}})
    )
    return stray


def skipped_folder_advice(folder, verb="read"):
    """Return the advice line that names a skipped folder holding metrics.

    Args:
        folder: The skipped folder.
        verb: What the command does with a folder's metrics.

    Returns:
        The line ``panther metrics`` prints for it.
    """
    return (
        f"{folder.name} is not named by start time, so its metrics were skipped; "
        f"{verb} them with --experiment-dir {shlex.quote(str(folder))}"
    )


needs_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="a mode-000 folder stays readable to root, and needs POSIX modes",
)


@pytest.fixture
def lock_folder():
    """Make folders with mode 000, and give them back their mode at teardown.

    Yields:
        A function that creates a folder if needed, sets its mode to 000 and
        returns it.
    """
    locked = []

    def lock(folder):
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0)
        locked.append(folder)
        return folder

    yield lock
    for folder in locked:
        folder.chmod(0o700)


def run_summary(*args):
    """Run ``panther metrics summary`` with the given options.

    Args:
        *args: The command-line options after ``summary``.

    Returns:
        The click result.
    """
    return CliRunner().invoke(metrics, ["summary", *args], obj={})


def run_clear(*args):
    """Run ``panther metrics clear --force`` with the given options.

    Args:
        *args: The command-line options after ``clear --force``.

    Returns:
        The click result.
    """
    return CliRunner().invoke(metrics, ["clear", "--force", *args], obj={})


def test_summary_reads_the_experiment_folder_not_a_newer_stray(tmp_path):
    make_output_root(tmp_path)

    result = CliRunner().invoke(
        metrics, ["summary", "--output-dir", str(tmp_path)], obj={}
    )

    assert result.exit_code == 0
    assert "Experiment: 2025-01-15_10-00-00_exp" in result.output
    assert "ivy-iut-x" not in result.output


def test_clear_leaves_a_stray_folders_metrics_in_place(tmp_path):
    experiment, stray = make_output_root(tmp_path)

    result = run_clear("--output-dir", str(tmp_path))

    assert result.exit_code == 0
    assert not (experiment / "metrics").exists()
    assert (stray / "metrics" / "metrics.json").exists()
    assert "ivy-iut-x" not in result.output


def test_clear_names_a_skipped_folder_when_it_finds_nothing_to_clear(tmp_path):
    stray = make_stray_with_metrics(tmp_path)

    result = run_clear("--output-dir", str(tmp_path))

    assert result.exit_code == 0
    lines = [line.strip() for line in result.output.splitlines()]
    assert skipped_folder_advice(stray, verb="clear") in lines
    assert "read them" not in result.output
    assert "--enable-metrics" not in result.output
    assert (stray / "metrics" / "metrics.json").exists()


def test_clear_quotes_the_path_of_a_skipped_folder(tmp_path):
    spaced = make_stray_with_metrics(tmp_path, "a copy of exp")

    result = run_clear("--output-dir", str(tmp_path))

    assert result.exit_code == 0
    assert result.output.splitlines()[-1].endswith(
        f"clear them with --experiment-dir '{spaced}'"
    )


def test_clear_offers_to_clear_a_skipped_folder_whose_file_is_not_json(tmp_path):
    # Clearing removes the folder's metrics/ without reading the file.
    stray = make_stray_with_metrics(tmp_path)
    (stray / "metrics" / "metrics.json").write_text("{")

    result = run_clear("--output-dir", str(tmp_path))

    assert result.exit_code == 0
    assert skipped_folder_advice(stray, verb="clear") in result.output


def test_clear_with_an_experiment_dir_names_no_skipped_folder(tmp_path):
    # Guard: the folder to clear was named, so the output folder is not read.
    make_stray_with_metrics(tmp_path)
    experiment = tmp_path / "2025-01-16_10-00-00_nometrics"
    experiment.mkdir()

    result = run_clear(
        "--output-dir", str(tmp_path), "--experiment-dir", str(experiment)
    )

    assert result.exit_code == 0
    assert "ivy-iut-x" not in result.output
    assert "not named by start time" not in result.output


def test_advice_names_a_skipped_folder_beside_an_experiment_without_metrics(
    tmp_path,
):
    stray = make_stray_with_metrics(tmp_path)
    (tmp_path / "2025-01-16_10-00-00_nometrics").mkdir()

    result = run_summary("--output-dir", str(tmp_path))

    assert result.exit_code == 0
    lines = [line.strip() for line in result.output.splitlines()]
    expected = [
        "Latest experiment 2025-01-16_10-00-00_nometrics has no "
        "metrics/metrics.json (it ran without metrics, its cleanup has not "
        "exported them, or they were removed).",
        "Run experiments with --enable-metrics to collect data.",
        skipped_folder_advice(stray),
    ]
    # Each line once, and the advice after the lines that were there before it.
    positions = [lines.index(line) for line in expected]
    assert [lines.count(line) for line in expected] == [1, 1, 1]
    assert positions == sorted(positions)


def test_advice_names_a_skipped_folder_when_no_experiment_exists(tmp_path):
    stray = make_stray_with_metrics(tmp_path)

    result = run_summary("--output-dir", str(tmp_path))

    assert result.exit_code == 0
    assert "Latest experiment" not in result.output
    assert "Run experiments with --enable-metrics to collect data." in result.output
    assert skipped_folder_advice(stray) in result.output


def test_advice_names_each_skipped_folder_by_name_with_a_quoted_path(tmp_path):
    # The earlier name is the older folder: the lines follow the names, not
    # the newest first.
    spaced = make_stray_with_metrics(tmp_path, "a copy of exp")
    plain = make_stray_with_metrics(tmp_path, "ivy-iut-x")
    os.utime(spaced, (1000, 1000))
    os.utime(plain, (2000, 2000))

    result = run_summary("--output-dir", str(tmp_path))

    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert lines[-2].endswith(f"read them with --experiment-dir '{spaced}'")
    assert [line.strip() for line in lines if "not named by start time" in line] == [
        skipped_folder_advice(spaced),
        skipped_folder_advice(plain),
    ]


def test_advice_quotes_a_path_holding_a_single_quote(tmp_path):
    make_stray_with_metrics(tmp_path, "it's")

    result = run_summary("--output-dir", str(tmp_path))

    assert result.exit_code == 0
    assert result.output.splitlines()[-1].strip() == (
        "it's is not named by start time, so its metrics were skipped; read "
        f"them with --experiment-dir '{tmp_path}/it'\"'\"'s'"
    )


@pytest.mark.parametrize(
    ("run", "verb"),
    [(run_summary, "read"), (run_clear, "clear")],
    ids=["summary", "clear"],
)
@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("\x1b[31mred\x1b[0m", r"$'\x1b[31mred\x1b[0m'"),
        ("new\nline", r"$'new\x0aline'"),
        ("tab\there's", r"$'tab\x09here\'s'"),
        # A zero-width space is written as its UTF-8 bytes.
        ("zero​width", r"$'zero\xe2\x80\x8bwidth'"),
    ],
    ids=["ansi-escape", "newline", "tab-and-single-quote", "zero-width-space"],
)
def test_advice_writes_a_name_with_a_control_character_in_dollar_quotes(
    tmp_path, name, shown, run, verb
):
    make_stray_with_metrics(tmp_path, name)

    result = run("--output-dir", str(tmp_path))

    assert result.exit_code == 0
    assert result.output.splitlines()[-1].strip() == (
        f"{shown} is not named by start time, so its metrics were skipped; "
        f"{verb} them with --experiment-dir $'{tmp_path}/{shown[2:]}"
    )


@needs_permissions
def test_a_folder_that_cannot_be_opened_is_named_and_the_advice_goes_on(
    tmp_path, lock_folder
):
    stray = make_stray_with_metrics(tmp_path)
    lock_folder(tmp_path / "locked")

    result = run_summary("--output-dir", str(tmp_path))

    assert result.exit_code == 0
    lines = [line.strip() for line in result.output.splitlines()]
    assert lines[-2:] == [
        skipped_folder_advice(stray),
        "locked could not be opened, so it was not searched for metrics.",
    ]


@needs_permissions
def test_clear_names_a_folder_that_cannot_be_opened(tmp_path, lock_folder):
    stray = make_stray_with_metrics(tmp_path)
    lock_folder(tmp_path / "2025-01-16_10-00-00_exp")

    result = run_clear("--output-dir", str(tmp_path))

    assert result.exit_code == 0
    lines = [line.strip() for line in result.output.splitlines()]
    assert lines[-2:] == [
        skipped_folder_advice(stray, verb="clear"),
        "2025-01-16_10-00-00_exp could not be opened, so it was not searched "
        "for metrics.",
    ]


@needs_permissions
def test_a_latest_experiment_that_cannot_be_opened_is_not_called_one_without_metrics(
    tmp_path, lock_folder
):
    lock_folder(tmp_path / "2025-01-16_10-00-00_exp")

    result = run_summary("--output-dir", str(tmp_path))

    assert result.exit_code == 0
    assert "Latest experiment" not in result.output
    assert result.output.splitlines()[-1].strip() == (
        "2025-01-16_10-00-00_exp could not be opened, so it was not searched for "
        "metrics."
    )


@needs_permissions
def test_an_experiment_with_metrics_is_read_beside_one_that_cannot_be_opened(
    tmp_path, lock_folder
):
    experiment, _ = make_output_root(tmp_path)
    lock_folder(tmp_path / "2025-01-16_10-00-00_exp")

    result = run_summary("--output-dir", str(tmp_path))

    assert result.exit_code == 0
    assert f"Experiment: {experiment.name}" in result.output


def test_an_output_dir_that_is_a_file_is_refused(tmp_path):
    output_file = tmp_path / "outputs"
    output_file.write_text("not a folder\n")

    result = run_summary("--output-dir", str(output_file))

    assert result.exit_code == 2
    assert f"Directory '{output_file}' is a file." in result.output


def test_an_explicit_experiment_dir_names_no_skipped_folder(tmp_path):
    make_stray_with_metrics(tmp_path)
    experiment = tmp_path / "2025-01-16_10-00-00_nometrics"
    experiment.mkdir()

    result = run_summary(
        "--output-dir", str(tmp_path), "--experiment-dir", str(experiment)
    )

    assert result.exit_code == 0
    assert "Run experiments with --enable-metrics to collect data." in result.output
    assert "ivy-iut-x" not in result.output
    assert "not named by start time" not in result.output
