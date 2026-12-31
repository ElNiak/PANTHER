"""``panther metrics`` says that a file or folder it cannot read is unreadable.

A ``metrics/metrics.json`` that is there and cannot be read is named with the
reason, and brings no advice to run with ``--enable-metrics``: that experiment
collected metrics. Such a file in a folder not named by start time is named as
unreadable too, not as one to read with ``--experiment-dir``. ``panther metrics
quick`` says once why it has nothing to show, and an output folder that cannot
be searched is named, with exit status 1. An experiment's unreadable file gives
exit status 0 when it is not JSON, holds no JSON object or may not be opened, and
1 otherwise; a skipped folder's gives 0. ``backup`` gives 1 for each of them,
because what it could not read is not saved.
"""

import importlib
import json
import os
import sys

import click
import pytest
from click.testing import CliRunner

EXPERIMENT = "2025-01-15_10-00-00_exp"
FLAG_HINT = "Run experiments with --enable-metrics to collect data."
GOOD = json.dumps({"summary": {"total_experiments": 1}})

# The content of each unreadable file, a part of the reason, the exit status
NOT_JSON = pytest.param(b'{"summary": {', "line 1 column 14", 0, id="cut-short")
EMPTY = pytest.param(b"", "line 1 column 1", 0, id="empty")
NO_OBJECT = pytest.param(b"[1, 2]", "not a JSON object", 0, id="no-object")
NOT_UTF_8 = pytest.param(GOOD.encode("utf-16"), "'utf-8' codec", 1, id="not-utf-8")
TOO_DEEP = pytest.param(b"[" * 200_000, "recursion", 1, id="nested-too-deep")
TOO_LONG_A_NUMBER = pytest.param(
    b'{"summary": {"error_count": ' + b"9" * 5000 + b"}}",
    "integer string conversion",
    1,
    id="number-too-long",
    marks=pytest.mark.skipif(
        not hasattr(sys, "set_int_max_str_digits"),
        reason="this Python reads a number of any length",
    ),
)
UNREADABLE_FILES = [
    NOT_JSON,
    EMPTY,
    NO_OBJECT,
    NOT_UTF_8,
    TOO_DEEP,
    TOO_LONG_A_NUMBER,
]

needs_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="a mode-000 file stays readable to root, and needs POSIX modes",
)


@pytest.fixture
def run_metrics(monkeypatch):
    """Run ``panther metrics`` with its warnings in the click result's output.

    A warning goes through a logger, whose console handler may still write to
    the stream of an earlier test, so it is echoed here.

    Args:
        monkeypatch: pytest's monkeypatch fixture.

    Returns:
        A function taking the command line after ``panther metrics`` and
        returning the click result.
    """
    module = importlib.import_module("panther.cli.commands.metrics")
    monkeypatch.setattr(module, "warning_message", click.echo)

    def run(*args):
        return CliRunner().invoke(module.metrics, [str(arg) for arg in args], obj={})

    return run


@pytest.fixture
def set_mode():
    """Change the mode of files and folders, and give it back at teardown.

    Yields:
        A function that sets a path's mode.
    """
    changed = []

    def change(path, mode):
        changed.append((path, path.stat().st_mode))
        path.chmod(mode)

    yield change
    for path, mode in reversed(changed):
        path.chmod(mode)


def write_metrics(folder, content):
    """Write ``content`` as a folder's ``metrics/metrics.json``.

    Args:
        folder: The folder, created if missing.
        content: The file's bytes.

    Returns:
        The file's path.
    """
    (folder / "metrics").mkdir(parents=True)
    metrics_file = folder / "metrics" / "metrics.json"
    metrics_file.write_bytes(content)
    return metrics_file


@pytest.mark.parametrize("named", [False, True], ids=["found", "named"])
@pytest.mark.parametrize(("content", "reason", "status"), UNREADABLE_FILES)
def test_an_unreadable_file_is_named_with_the_reason_and_no_advice(
    tmp_path, run_metrics, content, reason, status, named
):
    metrics_file = write_metrics(tmp_path / EXPERIMENT, content)
    where = (
        ("--experiment-dir", tmp_path / EXPERIMENT)
        if named
        else ("--output-dir", tmp_path)
    )

    result = run_metrics("summary", *where)

    assert result.exit_code == status
    assert f"{metrics_file} could not be read: " in result.output
    assert reason in result.output
    assert "--enable-metrics" not in result.output
    assert "No metrics data found" not in result.output


def test_an_unreadable_file_is_named_without_its_control_characters(
    tmp_path, run_metrics
):
    output_dir = tmp_path / "red\x1b[31mroot"
    write_metrics(output_dir / EXPERIMENT, GOOD.encode("utf-16"))

    result = run_metrics("summary", "--output-dir", output_dir)

    assert result.exit_code == 1
    assert (
        f"Error: '{tmp_path}/red\\x1b[31mroot/{EXPERIMENT}/metrics/metrics.json' "
        "could not be read: "
    ) in result.output


@needs_permissions
def test_a_file_the_user_may_not_open_is_named_with_the_reason(
    tmp_path, run_metrics, set_mode
):
    metrics_file = write_metrics(tmp_path / EXPERIMENT, GOOD.encode())
    set_mode(metrics_file, 0)

    result = run_metrics("summary", "--output-dir", tmp_path)

    assert result.exit_code == 0
    assert result.output.splitlines() == [
        f"{metrics_file} could not be read: Permission denied"
    ]


@pytest.mark.parametrize(("content", "reason", "status"), UNREADABLE_FILES)
def test_a_skipped_folders_unreadable_file_is_not_offered_for_reading(
    tmp_path, run_metrics, content, reason, status
):
    write_metrics(tmp_path / "ivy-iut-x", content)
    readable = tmp_path / "other-copy"
    write_metrics(readable, GOOD.encode())

    result = run_metrics("summary", "--output-dir", tmp_path)

    # The folder is only skipped, so every reason leaves the exit status 0.
    assert result.exit_code == 0
    unreadable_line, readable_line = result.output.splitlines()[-2:]
    assert unreadable_line.strip().startswith(
        "ivy-iut-x is not named by start time, so its metrics were skipped; its "
        "metrics/metrics.json could not be read: "
    )
    assert reason in unreadable_line
    assert "--experiment-dir" not in unreadable_line
    assert unreadable_line.endswith(".")
    assert readable_line.endswith(f"read them with --experiment-dir {readable}")


@pytest.mark.parametrize("content", ["[1, 2]", "null", "5", '"text"'])
@pytest.mark.parametrize(
    "command",
    [
        ("list",),
        ("show",),
        ("summary",),
        ("quick",),
        ("export", "--format", "json"),
        ("export", "--format", "csv"),
        ("export", "--format", "txt"),
        ("backup",),
    ],
    ids=" ".join,
)
def test_every_command_refuses_a_file_that_holds_no_object(
    tmp_path, run_metrics, command, content
):
    metrics_file = write_metrics(tmp_path / EXPERIMENT, content.encode())
    written = tmp_path / "written"
    if command[0] in ("export", "backup"):
        command = (*command, "--output", written)

    result = run_metrics(*command, "--output-dir", tmp_path)

    assert result.exit_code == (1 if command[0] == "backup" else 0)
    assert (
        f"{metrics_file} could not be read: its top level is not a JSON object"
        in result.output
    )
    assert not written.exists()


def test_quick_gives_the_advice_once(tmp_path, run_metrics):
    write_metrics(tmp_path / "ivy-iut-x", GOOD.encode())

    result = run_metrics("quick", "--output-dir", tmp_path)

    assert result.exit_code == 0
    assert result.output == run_metrics("summary", "--output-dir", tmp_path).output
    assert result.output.count(FLAG_HINT) == 1
    assert result.output.count("ivy-iut-x is not named by start time") == 1


def test_quick_names_an_unreadable_file_once(tmp_path, run_metrics):
    write_metrics(tmp_path / EXPERIMENT, b'{"summary": {')

    result = run_metrics("quick", "--output-dir", tmp_path)

    assert result.exit_code == 0
    assert result.output.count("could not be read") == 1


def test_quick_shows_what_list_and_summary_show(tmp_path, run_metrics):
    # Guard: with metrics to show, the overview is the two commands' output.
    data = {"timing_metrics": {"setup": 2.5}, "summary": {"total_experiments": 1}}
    write_metrics(tmp_path / EXPERIMENT, json.dumps(data).encode())

    result = run_metrics("quick", "--output-dir", tmp_path)

    listed = run_metrics("list", "--output-dir", tmp_path).output
    summed_up = run_metrics("summary", "--output-dir", tmp_path).output
    assert "setup" in listed
    assert "Total experiments: 1" in summed_up
    assert result.output == f"{listed}\n{summed_up}"


@needs_permissions
@pytest.mark.parametrize(
    "command", [("summary",), ("quick",), ("clear", "--force")], ids=lambda c: c[0]
)
def test_an_output_folder_that_cannot_be_searched_is_named(
    tmp_path, run_metrics, set_mode, command
):
    # Its owner may list it but not enter it: click lets it through, and
    # refuses by itself one that may not be listed.
    output_dir = tmp_path / "outputs"
    write_metrics(output_dir / EXPERIMENT, GOOD.encode())
    set_mode(output_dir, 0o400)

    result = run_metrics(*command, "--output-dir", output_dir)

    assert result.exit_code == 1
    assert (
        f"Error: Output folder {output_dir} could not be searched for metrics: "
        in result.output
    )
    assert "Permission denied" in result.output


@needs_permissions
def test_a_named_experiment_is_read_beside_an_output_folder_that_cannot_be_searched(
    tmp_path, run_metrics, set_mode
):
    # Guard: --experiment-dir never looks into the output folder.
    output_dir = tmp_path / "outputs"
    write_metrics(output_dir / EXPERIMENT, GOOD.encode())
    set_mode(output_dir, 0o400)
    elsewhere = tmp_path / "elsewhere"
    write_metrics(elsewhere, GOOD.encode())

    result = run_metrics(
        "summary", "--output-dir", output_dir, "--experiment-dir", elsewhere
    )

    assert result.exit_code == 0
    assert "Total experiments: 1" in result.output
