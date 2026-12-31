"""``panther metrics`` reads the experiment that started last.

Its commands that read one experiment choose it by themselves when no
``--experiment-dir`` is given. The start time at the front of the folder's name
decides, so a later change to an older experiment's folder, such as clearing its
metrics, does not make that one the latest.
"""

import json
import os

import pytest
from click.testing import CliRunner

from panther.cli.commands.metrics import metrics

OLDER = "2025-01-15_10-00-00_older"
NEWER = "2025-01-16_10-00-00_newer"


def write_experiment(root, name, modified):
    """Write an experiment whose one timing is named after it.

    Args:
        root: The output directory.
        name: The experiment folder's name.
        modified: The folder's modification time, in seconds.

    Returns:
        The experiment's folder.
    """
    folder = root / name
    (folder / "metrics").mkdir(parents=True)
    data = {"timing_metrics": {f"time_of_{name}": 1.0}, "summary": {"error_count": 0}}
    (folder / "metrics" / "metrics.json").write_text(json.dumps(data))
    os.utime(folder, (modified, modified))
    return folder


def run(*args):
    """Run ``panther metrics`` with these arguments.

    Args:
        args: The command and its options.

    Returns:
        What the command printed, after a check that it ended well.
    """
    result = CliRunner().invoke(metrics, [str(arg) for arg in args], obj={})
    assert result.exit_code == 0, result.output
    return result.output


@pytest.mark.parametrize("command", ["list", "show", "summary", "quick"])
def test_a_command_reads_the_one_started_last(tmp_path, command):
    write_experiment(tmp_path, OLDER, modified=2000)
    write_experiment(tmp_path, NEWER, modified=1000)

    output = run(command, "--output-dir", tmp_path)

    assert NEWER in output
    assert OLDER not in output


def test_an_export_is_of_the_one_started_last(tmp_path):
    write_experiment(tmp_path / "outputs", OLDER, modified=2000)
    write_experiment(tmp_path / "outputs", NEWER, modified=1000)
    copy = tmp_path / "copy.json"

    run("export", "--output", copy, "--output-dir", tmp_path / "outputs")

    assert list(json.loads(copy.read_text())["timing_metrics"]) == [f"time_of_{NEWER}"]


def test_clearing_an_older_experiment_does_not_make_it_the_latest(tmp_path):
    older = write_experiment(tmp_path, OLDER, modified=1000)
    newer = write_experiment(tmp_path, NEWER, modified=2000)
    (newer / "metrics" / "metrics.json").unlink()

    run("clear", "--force", "--experiment-dir", older)

    assert older.stat().st_mtime > newer.stat().st_mtime
    assert f"Latest experiment {NEWER} has no" in run("list", "--output-dir", tmp_path)


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="a mode-000 folder stays readable to root, and needs POSIX modes",
)
def test_no_other_is_named_when_the_one_started_last_cannot_be_opened(tmp_path):
    for name, modified in ((OLDER, 2000), (NEWER, 1000)):
        (tmp_path / name).mkdir()
        os.utime(tmp_path / name, (modified, modified))
    (tmp_path / NEWER).chmod(0)
    try:
        output = run("list", "--output-dir", tmp_path)
    finally:
        (tmp_path / NEWER).chmod(0o700)

    assert "Latest experiment" not in output
    assert f"{NEWER} could not be opened" in output


def test_clear_names_the_experiments_started_last_first(tmp_path):
    older = write_experiment(tmp_path, OLDER, modified=2000)
    newer = write_experiment(tmp_path, NEWER, modified=1000)

    lines = run("clear", "--force", "--output-dir", tmp_path).splitlines()

    named = [line.strip() for line in lines if line.endswith("metrics")]
    assert named == [str(newer / "metrics"), str(older / "metrics")]
