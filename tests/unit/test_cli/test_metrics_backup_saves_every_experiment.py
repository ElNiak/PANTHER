"""``panther metrics backup`` saves every experiment, and the help says who reads what.

``backup`` writes one JSON file with a part for each experiment, named after its
folder, or for the one that ``--experiment-dir`` names. An experiment whose
metrics cannot be read is named and ends the command with status 1, so that a
``clear`` chained after it does not run. The file takes its name only when it is
whole. ``list``, ``show``, ``export``, ``summary`` and ``quick`` read one
experiment, and their help says which.
"""

import importlib
import json
import os
import re
from datetime import datetime
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

OLDER = "2025-01-15_10-00-00_same"
NEWER = "2025-01-16_10-00-00_same"
READ_ONE = ["list", "show", "export", "summary", "quick"]

needs_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="a mode-000 folder stays readable to root, and needs POSIX modes",
)


@pytest.fixture
def module():
    """Return the module of the commands, which its package hides by a command."""
    return importlib.import_module("panther.cli.commands.metrics")


@pytest.fixture
def run(monkeypatch, module):
    """Run ``panther metrics`` with its warnings in the click result's output.

    Args:
        monkeypatch: pytest's monkeypatch fixture.
        module: The module of the commands.

    Returns:
        A function taking the command line after ``panther metrics`` and
        returning the click result.
    """
    monkeypatch.setattr(module, "warning_message", click.echo)

    def run_command(*args):
        return CliRunner().invoke(module.metrics, [str(arg) for arg in args], obj={})

    return run_command


@pytest.fixture
def root(tmp_path):
    """Return an output folder with two experiments of one experiment name.

    The older one's folder was modified last.
    """
    output_dir = tmp_path / "outputs"
    for name, modified in ((OLDER, 2000), (NEWER, 1000)):
        write_metrics(output_dir / name, json.dumps(metrics_of(name)))
        os.utime(output_dir / name, (modified, modified))
    return output_dir


def metrics_of(name):
    """Return metrics that tell which experiment they are of."""
    return {"timing_metrics": {f"time_of_{name}": 1.5}, "note": "a\nb \u00e9"}


def write_metrics(folder, text):
    """Write ``text`` as a folder's ``metrics/metrics.json`` and return the file."""
    (folder / "metrics").mkdir(parents=True)
    metrics_file = folder / "metrics" / "metrics.json"
    metrics_file.write_text(text)
    return metrics_file


def names_in(folder):
    """Return the names of what a folder holds, hidden files included."""
    return sorted(path.name for path in folder.iterdir())


def test_a_backup_holds_every_experiment_under_its_folders_name(tmp_path, root, run):
    copy = tmp_path / "copy.json"

    result = run("backup", "--output", copy, "--output-dir", root)

    assert result.exit_code == 0, result.output
    assert json.loads(copy.read_text()) == {
        "experiments": {NEWER: metrics_of(NEWER), OLDER: metrics_of(OLDER)},
        "not_saved": {},
    }
    assert names_in(tmp_path) == ["copy.json", "outputs"]


def test_a_backup_says_what_it_saved(tmp_path, root, run):
    copy = tmp_path / "copy.json"

    lines = run("backup", "--output", copy, "--output-dir", root).output.splitlines()

    created = lines.index(f"  Backup created: {copy}")
    assert [line.strip() for line in lines[created + 1 : created + 4]] == [
        "It holds the metrics of 2 experiment(s):",
        NEWER,
        OLDER,
    ]


def test_nothing_is_lost_by_a_backup_and_a_clear(tmp_path, root, run):
    copy = tmp_path / "copy.json"

    assert run("backup", "--output", copy, "--output-dir", root).exit_code == 0
    assert run("clear", "--force", "--output-dir", root).exit_code == 0

    assert not list(root.glob("*/metrics"))
    assert set(json.loads(copy.read_text())["experiments"]) == {OLDER, NEWER}


@pytest.mark.parametrize("as_dot", [False, True], ids=["path", "dot"])
def test_experiment_dir_saves_that_one_only(tmp_path, root, run, monkeypatch, as_dot):
    copy = tmp_path / "copy.json"
    monkeypatch.chdir(root / OLDER)
    folder = "." if as_dot else root / OLDER

    result = run("backup", "--output", copy, "--experiment-dir", folder)

    assert result.exit_code == 0, result.output
    assert json.loads(copy.read_text())["experiments"] == {OLDER: metrics_of(OLDER)}
    assert OLDER in result.output
    assert NEWER not in result.output


def test_a_named_folders_odd_name_leaves_the_file_readable(tmp_path, run):
    name = 'a "quoted"\nname'
    write_metrics(tmp_path / name, json.dumps(metrics_of("odd")))
    copy = tmp_path / "copy.json"

    result = run("backup", "--output", copy, "--experiment-dir", tmp_path / name)

    assert result.exit_code == 0, result.output
    assert json.loads(copy.read_text())["experiments"] == {name: metrics_of("odd")}


def test_backups_without_a_name_are_named_by_their_time(
    tmp_path, root, run, module, monkeypatch
):
    times = [datetime(2025, 3, 1, 10, 0, 0), datetime(2025, 3, 1, 10, 0, 1)]

    class Clock:
        """A clock that gives the two times, one after the other."""

        @staticmethod
        def now():
            return times.pop(0)

    monkeypatch.setattr(module, "datetime", Clock)
    here = tmp_path / "here"
    here.mkdir()
    monkeypatch.chdir(here)

    for _ in range(2):
        assert run("backup", "--output-dir", root).exit_code == 0

    assert names_in(here) == [
        "metrics_backup_20250301_100000.json",
        "metrics_backup_20250301_100001.json",
    ]


def test_a_backup_is_written_beside_its_place_in_a_new_folder(
    tmp_path, root, run, module, monkeypatch
):
    moves = []
    replace = os.replace

    def note(source, target):
        moves.append((Path(source).parent, Path(target)))
        replace(source, target)

    monkeypatch.setattr(module.os, "replace", note)
    copy = tmp_path.resolve() / "new" / "folder" / "copy.json"

    result = run("backup", "--output", copy, "--output-dir", root)

    assert result.exit_code == 0, result.output
    assert moves == [(copy.parent, copy)]
    assert names_in(copy.parent) == ["copy.json"]


@pytest.mark.parametrize("fmt", ["json", "csv", "txt"])
@pytest.mark.parametrize("named", [None, OLDER], ids=["found", "named"])
def test_an_export_names_the_experiment_it_saved(tmp_path, root, run, fmt, named):
    copy = tmp_path / "copy"
    where = ("--experiment-dir", root / named) if named else ("--output-dir", root)

    result = run("export", "--format", fmt, "--output", copy, *where)

    assert result.exit_code == 0, result.output
    assert f"Metrics of {named or NEWER} exported to: {copy}" in result.output
    if fmt == "json":
        assert json.loads(copy.read_text()) == metrics_of(named or NEWER)


@pytest.mark.parametrize(
    "content",
    ['{"summary": {', "[1, 2]", "[" * 200_000],
    ids=["cut-short", "no-object", "nested-too-deep"],
)
def test_an_experiment_that_cannot_be_read_is_named(tmp_path, root, run, content):
    bad = "2025-01-17_10-00-00_bad"
    metrics_file = write_metrics(root / bad, content)
    copy = tmp_path / "copy.json"

    result = run("backup", "--output", copy, "--output-dir", root)

    assert result.exit_code == 1
    assert f"{metrics_file} could not be read: " in result.output
    assert f"Incomplete backup created: {copy}" in result.output.splitlines()
    assert "Backup created" not in result.output
    assert "it leaves out 1 experiment(s), named above" in result.output
    saved = json.loads(copy.read_text())
    assert set(saved["experiments"]) == {OLDER, NEWER}
    assert list(saved["not_saved"]) == [bad]


def test_metrics_too_deep_to_write_cost_only_their_experiment(
    tmp_path, root, run, module, monkeypatch
):
    real_dumps = json.dumps

    def dumps(data, **options):
        if f"time_of_{NEWER}" in str(data):
            raise RecursionError("maximum recursion depth exceeded")
        return real_dumps(data, **options)

    monkeypatch.setattr(module.json, "dumps", dumps)
    copy = tmp_path / "copy.json"

    result = run("backup", "--output", copy, "--output-dir", root)

    assert result.exit_code == 1
    assert set(json.loads(copy.read_text())["experiments"]) == {OLDER}


def test_metrics_removed_meanwhile_are_named(tmp_path, root, run, module, monkeypatch):
    find = module.MetricsDataLoader.find_experiments_with_metrics

    def find_then_remove(loader):
        found = find(loader)
        (root / OLDER / "metrics" / "metrics.json").unlink()
        return found

    monkeypatch.setattr(
        module.MetricsDataLoader, "find_experiments_with_metrics", find_then_remove
    )
    copy = tmp_path / "copy.json"

    result = run("backup", "--output", copy, "--output-dir", root)

    assert result.exit_code == 1
    assert "metrics.json could not be read: it is no longer there" in result.output
    assert set(json.loads(copy.read_text())["experiments"]) == {NEWER}


@needs_permissions
@pytest.mark.parametrize("others", [True, False], ids=["with-others", "alone"])
def test_an_experiment_folder_that_cannot_be_opened_is_named(
    tmp_path, root, run, others
):
    closed = root / "2025-01-17_10-00-00_closed"
    closed.mkdir()
    if not others:
        for name in (OLDER, NEWER):
            (root / name / "metrics" / "metrics.json").unlink()
    copy = tmp_path / "copy.json"
    closed.chmod(0)
    try:
        result = run("backup", "--output", copy, "--output-dir", root)
    finally:
        closed.chmod(0o700)

    assert result.exit_code == 1
    assert f"{closed.name} could not be opened" in result.output
    assert copy.exists() is others
    if others:
        assert list(json.loads(copy.read_text())["not_saved"]) == [closed.name]


@needs_permissions
def test_a_closed_folder_that_is_no_experiment_does_not_count(tmp_path, root, run):
    closed = root / "closed"
    closed.mkdir()
    copy = tmp_path / "copy.json"
    closed.chmod(0)
    try:
        result = run("backup", "--output", copy, "--output-dir", root)
    finally:
        closed.chmod(0o700)

    assert result.exit_code == 0, result.output
    assert "closed could not be opened" in result.output
    assert json.loads(copy.read_text())["not_saved"] == {}


def test_a_folder_not_named_by_start_time_is_named_and_no_failure(tmp_path, root, run):
    write_metrics(root / "renamed", json.dumps(metrics_of("renamed")))
    copy = tmp_path / "copy.json"

    result = run("backup", "--output", copy, "--output-dir", root)

    assert result.exit_code == 0, result.output
    assert f"read them with --experiment-dir {root / 'renamed'}" in result.output
    assert set(json.loads(copy.read_text())["experiments"]) == {OLDER, NEWER}


@pytest.mark.parametrize("earlier", [None, "earlier"], ids=["no-file", "earlier-file"])
@pytest.mark.parametrize("named", [False, True], ids=["found", "named"])
def test_no_metrics_make_no_backup(tmp_path, run, earlier, named):
    experiment = tmp_path / "outputs" / OLDER
    experiment.mkdir(parents=True)
    copy = tmp_path / "copy.json"
    if earlier:
        copy.write_text(earlier)
    where = (
        ("--experiment-dir", experiment)
        if named
        else ("--output-dir", tmp_path / "outputs")
    )

    result = run("backup", "--output", copy, *where)

    assert result.exit_code == 0
    assert "No backup created - no metrics data available" in result.output
    assert "Run experiments with --enable-metrics" in result.output
    assert "Backup created" not in result.output
    assert (copy.read_text() if copy.exists() else None) == earlier


def test_a_complete_backup_replaces_an_earlier_file_and_keeps_its_mode(
    tmp_path, root, run
):
    target = tmp_path / "target.json"
    target.write_text("earlier")
    target.chmod(0o600)
    link = tmp_path / "link.json"
    link.symlink_to(target)

    result = run("backup", "--output", link, "--output-dir", root)

    assert result.exit_code == 0, result.output
    assert link.is_symlink()
    assert set(json.loads(target.read_text())["experiments"]) == {OLDER, NEWER}
    assert target.stat().st_mode & 0o777 == 0o600
    assert names_in(tmp_path) == ["link.json", "outputs", "target.json"]


def test_an_incomplete_backup_does_not_replace_an_earlier_file(tmp_path, root, run):
    (root / OLDER / "metrics" / "metrics.json").write_text("{")
    copy = tmp_path / "copy.json"
    copy.write_text("earlier")

    result = run("backup", "--output", copy, "--output-dir", root)

    assert result.exit_code == 1
    assert "No backup created: it would leave out 1 experiment(s)" in result.output
    assert f"{copy} is already there" in result.output
    assert copy.read_text() == "earlier"
    assert names_in(tmp_path) == ["copy.json", "outputs"]


@pytest.mark.parametrize("error", [OSError(28, "No space left"), KeyboardInterrupt()])
def test_a_backup_that_stops_leaves_no_part_of_a_file(
    tmp_path, root, run, module, monkeypatch, error
):
    read = module.MetricsDataLoader.read_metrics_file

    def stop_at_the_second(folder):
        if folder.name == OLDER:
            monkeypatch.setattr(module.json, "dumps", raise_error)
        return read(folder)

    def raise_error(*_args, **_options):
        raise error

    if isinstance(error, OSError):
        monkeypatch.setattr(module.os, "replace", raise_error)
    else:
        monkeypatch.setattr(
            module.MetricsDataLoader,
            "read_metrics_file",
            staticmethod(stop_at_the_second),
        )
    copy = tmp_path / "copy.json"
    copy.write_text("earlier")

    result = run("backup", "--output", copy, "--output-dir", root)

    assert result.exit_code == (1 if isinstance(error, OSError) else 130)
    assert "Backup created" not in result.output
    assert copy.read_text() == "earlier"
    assert names_in(tmp_path) == ["copy.json", "outputs"]


def test_a_folder_is_no_place_for_a_backup(tmp_path, root, run):
    place = tmp_path / "place"
    place.mkdir()

    result = run("backup", "--output", place, "--output-dir", root)

    assert result.exit_code == 1
    assert f"{place} is there and is not a file" in result.output
    assert names_in(tmp_path) == ["outputs", "place"]


@pytest.mark.parametrize("name", ["metrics.json", "backup.json", "sub/backup.json"])
@pytest.mark.parametrize("by_link", [False, True], ids=["path", "link"])
@pytest.mark.parametrize("named", [False, True], ids=["found", "named"])
def test_an_experiments_metrics_folder_is_no_place_for_a_backup(
    tmp_path, root, run, name, by_link, named
):
    # An experiment that --experiment-dir names may be outside the output folder
    experiment = tmp_path / "elsewhere" if named else root / OLDER
    if named:
        write_metrics(experiment, json.dumps(metrics_of("elsewhere")))
    before = (experiment / "metrics" / "metrics.json").read_text()
    place = experiment / "metrics"
    if by_link:
        (tmp_path / "link").symlink_to(place)
        place = tmp_path / "link"
    where = ("--experiment-dir", experiment) if named else ()

    result = run("backup", "--output", place / name, "--output-dir", root, *where)

    assert result.exit_code == 1
    assert "is inside an experiment's metrics folder, which" in result.output
    assert "Backup created" not in result.output
    assert names_in(experiment / "metrics") == ["metrics.json"]
    assert (experiment / "metrics" / "metrics.json").read_text() == before


def test_another_experiments_metrics_folder_is_no_place_either(tmp_path, root, run):
    # clear deletes that folder, although this backup is of one experiment only.
    linked = root / "2025-01-17_10-00-00_linked"
    write_metrics(tmp_path / "target", json.dumps(metrics_of("linked")))
    linked.symlink_to(tmp_path / "target")
    where = ("--experiment-dir", root / OLDER, "--output-dir", root)

    result = run("backup", "--output", linked / "metrics" / "b.json", *where)

    assert result.exit_code == 1
    assert names_in(tmp_path / "target" / "metrics") == ["metrics.json"]


def test_a_renamed_folders_metrics_folder_is_a_place_for_a_backup(root, run):
    # clear does not delete the metrics of a folder not named by a start time.
    write_metrics(root / "renamed", json.dumps(metrics_of("renamed")))
    copy = root / "renamed" / "metrics" / "backup.json"

    assert run("backup", "--output", copy, "--output-dir", root).exit_code == 0
    assert run("clear", "--force", "--output-dir", root).exit_code == 0

    assert set(json.loads(copy.read_text())["experiments"]) == {OLDER, NEWER}


def test_an_experiments_own_folder_is_a_place_for_a_backup(root, run):
    # Guard: clear deletes only the metrics folder in it.
    copy = root / OLDER / "metrics.json"

    assert run("backup", "--output", copy, "--output-dir", root).exit_code == 0
    assert run("clear", "--force", "--output-dir", root).exit_code == 0

    assert set(json.loads(copy.read_text())["experiments"]) == {OLDER, NEWER}


@needs_permissions
@pytest.mark.parametrize("mode", [0o500, 0o600], ids=["no-write", "no-search"])
@pytest.mark.parametrize("earlier", [False, True], ids=["new-file", "earlier-file"])
def test_a_folder_that_may_not_be_written_to_is_named(
    tmp_path, root, run, earlier, mode
):
    folder = tmp_path / "closed"
    folder.mkdir()
    copy = folder / "copy.json"
    if earlier:
        copy.write_text("earlier")
    folder.chmod(mode)
    try:
        result = run("backup", "--output", copy, "--output-dir", root)
    finally:
        folder.chmod(0o700)

    assert result.exit_code == 1
    assert f"The folder {folder} may not be written to" in result.output
    assert names_in(folder) == (["copy.json"] if earlier else [])


@needs_permissions
def test_a_write_protected_file_is_not_replaced(tmp_path, root, run):
    copy = tmp_path / "copy.json"
    copy.write_text("earlier")
    copy.chmod(0o400)

    result = run("backup", "--output", copy, "--output-dir", root)

    assert result.exit_code == 1
    assert f"{copy} may not be written to" in result.output
    assert copy.read_text() == "earlier"


def test_one_experiment_is_let_go_before_the_next_is_read(
    tmp_path, root, run, module, monkeypatch
):
    class Tracked(dict):
        """Metrics that count how many of them are alive."""

        alive = 0
        most = 0

        def __init__(self, data):
            super().__init__(data)
            Tracked.alive += 1
            Tracked.most = max(Tracked.most, Tracked.alive)

        def __del__(self):
            Tracked.alive -= 1

    for day in range(1, 6):
        write_metrics(root / f"2025-02-0{day}_10-00-00", "{}")
    read = module.MetricsDataLoader.read_metrics_file

    def read_tracked(folder):
        data, error = read(folder)
        return Tracked(data), error

    monkeypatch.setattr(
        module.MetricsDataLoader, "read_metrics_file", staticmethod(read_tracked)
    )

    result = run("backup", "--output", tmp_path / "copy.json", "--output-dir", root)

    assert result.exit_code == 0, result.output
    assert Tracked.most == 1


def help_of(run, *command):
    """Return a command's help as one line, without the option table's breaks."""
    return re.sub(r"\s+", " ", run(*command, "--help").output)


@pytest.mark.parametrize("command", READ_ONE)
def test_the_help_says_which_experiment_a_command_reads(run, command):
    text = help_of(run, command)

    assert "Reads one experiment" in text
    assert "the one that started last, by the start time in its folder's name" in text
    assert (
        "(default: the experiment that started last among those with metrics)" in text
    )


@pytest.mark.parametrize(
    ("command", "does"),
    [
        ("backup", "Saves the metrics/metrics.json of every experiment"),
        ("clear", "Deletes the metrics folder, CSV tables included, of every"),
    ],
)
def test_the_help_says_that_a_command_takes_every_experiment(run, command, does):
    text = help_of(run, command)

    assert does in text
    assert "(default: every experiment with metrics)" in text


def test_the_groups_help_tells_the_two_kinds_apart(run):
    text = help_of(run)

    assert "list, show, export, summary and quick read one experiment" in text
    assert "backup saves the metrics of every experiment" in text
    assert "clear deletes those of every experiment" in text
