"""The webapp's results list shows only experiment folders.

The Results table and the dashboard's experiment count keep the folders of the
output directory that are named as the experiment manager names an
experiment's folder, ``YYYY-MM-DD_HH-MM-SS`` optionally followed by ``_`` and
the experiment's sanitised name: the rule the ``panther metrics`` commands
use. The experiment folders one level inside any other folder but a dot
folder, such as the runs of an ``ivy_iut_test`` output root ``ivy-iut-<id>/``,
are kept too, each as ``<folder>/<run>`` with its own date, and the detail
view opens them by that name. Every other entry is left out, such as
``metrics/``, the output root itself, a ``.bak`` copy, a name not shaped as the
experiment manager names folders (``2026-01-14_09-00-00_my-exp``), a dot
folder, a file or a link to nothing, even when its name passes the rule. The
rule checks the digits' shape only, so a folder named for a date that does
not exist is still listed. The runs of a folder whose name is not valid UTF-8
are left out, as the page could not show their names. An experiment folder
that cannot be entered is left out with a warning, and the folders after it
are still listed and counted.
"""

import errno
import importlib
import logging
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from panther.webapp.services.results import ResultsService

ROOT = "ivy-iut-3b9c0c29"
needs_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="a mode-000 folder stays readable to root, and needs POSIX modes",
)


@pytest.fixture
def lock_folder():
    """Make folders that refuse a read, and unlock them at teardown.

    Yields:
        A function that creates a folder if needed and sets its mode, 000 by
        default.
    """
    locked = []

    def lock(folder, mode=0):
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(mode)
        locked.append(folder)

    yield lock
    for folder in locked:
        folder.chmod(0o700)


@pytest.fixture
def service_log(caplog):
    """Capture the results service's own log records, whatever propagates."""
    service_logger = logging.getLogger(ResultsService.__module__)
    service_logger.addHandler(caplog.handler)
    yield caplog
    service_logger.removeHandler(caplog.handler)


@pytest.fixture(params=["as-this-python", "answers-false"])
def path_questions(request, monkeypatch):
    """Ask ``Path.exists`` and ``Path.is_dir`` in both ways Python versions do.

    For an entry of a folder that refuses the read, older versions raise and
    newer ones answer False. The first case is whatever this Python does.
    """
    if request.param == "answers-false":
        monkeypatch.setattr(Path, "exists", lambda self: os.path.exists(self))
        monkeypatch.setattr(Path, "is_dir", lambda self: os.path.isdir(self))


@pytest.fixture
def raising_is_dir(monkeypatch):
    """Make ``Path.is_dir`` raise where the read is refused, as older versions do."""
    monkeypatch.setattr(
        Path, "is_dir", lambda self: stat.S_ISDIR(os.stat(self).st_mode)
    )


def _warnings(caplog):
    """Return each warning's text once; a propagated record is captured twice."""
    records = {id(record): record for record in caplog.records}
    return [
        record.getMessage()
        for record in records.values()
        if record.levelno == logging.WARNING
    ]


def test_non_experiment_folders_are_not_listed(tmp_path, service_log):
    output_dir = tmp_path / "outputs"
    experiment = output_dir / "2026-01-15_10-00-00_exp"
    experiment.mkdir(parents=True)
    (experiment / "experiment.log").write_text("2026-01-15 10:00:00 INFO: Started\n")
    (output_dir / ROOT / "2026-09-10_14-07-03").mkdir(parents=True)
    (output_dir / "metrics").mkdir()
    (output_dir / "2026-01-15_10-00-00_exp.bak").mkdir()
    (output_dir / "2026-01-14_09-00-00_my-exp").mkdir()
    # A dot folder is not looked into.
    (output_dir / ".hidden" / "2026-01-11_08-00-00").mkdir(parents=True)
    (output_dir / "run-a5297e11.log").write_text("log")
    # A file whose name passes the rule is still not a folder.
    (output_dir / "2026-01-13_08-00-00").write_text("not a folder")
    # Nor is a link to nothing, which is neither a file nor a folder.
    os.symlink(output_dir / "missing", output_dir / "2026-01-12_08-00-00")

    service = ResultsService(str(output_dir))

    assert [e["name"] for e in service.list_experiments()] == [
        f"{ROOT}/2026-09-10_14-07-03",
        "2026-01-15_10-00-00_exp",
    ]
    assert service.count_experiments() == 2
    # None of the entries left out is worth a warning.
    assert _warnings(service_log) == []


def test_experiment_folders_are_listed_newest_first(tmp_path):
    (tmp_path / "2026-01-16_09-00-00").mkdir()
    (tmp_path / "2026-01-15_10-00-00_exp").mkdir()

    experiments = ResultsService(str(tmp_path)).list_experiments()

    assert [(e["name"], e["date"]) for e in experiments] == [
        ("2026-01-16_09-00-00", "2026-01-16"),
        ("2026-01-15_10-00-00_exp", "2026-01-15"),
    ]


def test_a_folder_named_for_a_date_that_does_not_exist_is_listed(tmp_path):
    """The rule checks the name's shape, not that its date exists."""
    (tmp_path / "2026-13-45_99-99-99").mkdir()

    experiments = ResultsService(str(tmp_path)).list_experiments()

    assert [(e["name"], e["date"]) for e in experiments] == [
        ("2026-13-45_99-99-99", "2026-13-45")
    ]


def test_nested_runs_are_listed_by_their_own_date_and_open(tmp_path, service_log):
    root = tmp_path / ROOT
    (root / "2026-09-10_14-07-03").mkdir(parents=True)
    newest = root / "2026-09-11_08-00-00"
    (newest / "quic_test").mkdir(parents=True)
    (newest / "quic_test" / "test.log").write_text("x\n")
    (root / "notes").mkdir()
    # A file, a run two levels down or a link to nothing is not a run of the
    # output root, and none is worth a warning.
    (root / "2026-09-12_08-00-00").write_text("not a folder")
    (root / "notes" / "2026-09-13_08-00-00").mkdir()
    os.symlink(root / "missing", root / "2026-09-14_08-00-00")
    (tmp_path / "2026-09-10_20-00-00_exp").mkdir()
    # Any other folder is looked into, not only an ivy_iut_test output root.
    (tmp_path / "campaign" / "2026-09-09_08-00-00").mkdir(parents=True)
    service = ResultsService(str(tmp_path))

    rows = service.list_experiments()

    assert [(e["name"], e["date"], e["test_count"]) for e in rows] == [
        (f"{ROOT}/2026-09-11_08-00-00", "2026-09-11", 1),
        ("2026-09-10_20-00-00_exp", "2026-09-10", 0),
        (f"{ROOT}/2026-09-10_14-07-03", "2026-09-10", 0),
        ("campaign/2026-09-09_08-00-00", "2026-09-09", 0),
    ]
    assert rows[0]["path"] == str(newest)
    assert _warnings(service_log) == []
    detail = service.get_experiment_detail(rows[0]["name"])
    assert (detail["name"], detail["date"], detail["path"]) == (
        f"{ROOT}/2026-09-11_08-00-00",
        "2026-09-11",
        str(newest),
    )


def test_a_link_to_a_folder_is_followed_at_both_levels(tmp_path):
    """A run reached under two names is listed under each, in a fixed order."""
    root = tmp_path / ROOT
    (root / "2026-09-10_14-07-03").mkdir(parents=True)
    os.symlink(root / "2026-09-10_14-07-03", root / "2026-09-11_08-00-00")
    # Equal run names are ordered by the full name: "-" sorts before "/", so
    # the link comes second although its own name sorts after the folder's.
    link = f"{ROOT}-link"
    os.symlink(root, tmp_path / link)

    experiments = ResultsService(str(tmp_path)).list_experiments()

    assert [e["name"] for e in experiments] == [
        f"{ROOT}/2026-09-11_08-00-00",
        f"{link}/2026-09-11_08-00-00",
        f"{ROOT}/2026-09-10_14-07-03",
        f"{link}/2026-09-10_14-07-03",
    ]


@needs_permissions
@pytest.mark.parametrize("mode", [0o000, 0o400], ids=["no-access", "list-only"])
def test_an_output_root_that_cannot_be_read_costs_only_its_own_runs(
    tmp_path, lock_folder, service_log, mode
):
    """One warning names the folder, however many runs it holds."""
    (tmp_path / "ivy-iut-locked" / "2026-09-11_08-00-00").mkdir(parents=True)
    (tmp_path / "ivy-iut-locked" / "2026-09-12_08-00-00").mkdir()
    lock_folder(tmp_path / "ivy-iut-locked", mode)
    (tmp_path / ROOT / "2026-09-10_14-07-03").mkdir(parents=True)
    (tmp_path / "2026-01-15_10-00-00_exp").mkdir()

    experiments = ResultsService(str(tmp_path)).list_experiments()

    assert [e["name"] for e in experiments] == [
        f"{ROOT}/2026-09-10_14-07-03",
        "2026-01-15_10-00-00_exp",
    ]
    (warning,) = _warnings(service_log)
    assert str(tmp_path / "ivy-iut-locked") in warning


@needs_permissions
@pytest.mark.parametrize("mode", [0o000, 0o400], ids=["no-access", "list-only"])
def test_a_nested_run_that_cannot_be_read_costs_only_its_own_row(
    tmp_path, lock_folder, service_log, monkeypatch, mode
):
    # In a folder that refuses the read, older Python versions raise from these
    # two and newer ones answer False; the run is left out without their help.
    monkeypatch.setattr(Path, "exists", lambda self: os.path.exists(self))
    monkeypatch.setattr(Path, "is_dir", lambda self: os.path.isdir(self))
    root = tmp_path / ROOT
    lock_folder(root / "2026-09-11_08-00-00", mode)
    (root / "2026-09-10_14-07-03").mkdir()
    (root / "2026-09-12_08-00-00").mkdir()
    (tmp_path / "2026-01-15_10-00-00_exp").mkdir()

    experiments = ResultsService(str(tmp_path)).list_experiments()

    assert [e["name"] for e in experiments] == [
        f"{ROOT}/2026-09-12_08-00-00",
        f"{ROOT}/2026-09-10_14-07-03",
        "2026-01-15_10-00-00_exp",
    ]
    (warning,) = _warnings(service_log)
    assert str(root / "2026-09-11_08-00-00") in warning


@needs_permissions
def test_a_nested_run_that_cannot_be_listed_has_a_top_level_runs_row(
    tmp_path, lock_folder
):
    """Such a run can be entered, so its status is read, but not its tests."""
    runs = [
        tmp_path / ROOT / "2026-09-11_08-00-00",
        tmp_path / "2026-01-15_10-00-00_exp",
    ]
    for run in runs:
        (run / "quic_test").mkdir(parents=True)
        (run / "quic_test" / "test.log").write_text("x\n")
        (run / "FAILED").write_text("")
        lock_folder(run, 0o300)

    experiments = ResultsService(str(tmp_path)).list_experiments()

    assert [(e["name"], e["test_count"], e["status"]) for e in experiments] == [
        (f"{ROOT}/2026-09-11_08-00-00", 0, "failed"),
        ("2026-01-15_10-00-00_exp", 0, "failed"),
    ]


@needs_permissions
@pytest.mark.parametrize("mode", [0o000, 0o400], ids=["no-access", "list-only"])
def test_a_run_that_cannot_be_read_costs_only_its_own_row(
    tmp_path, lock_folder, service_log, path_questions, mode
):
    """The folders after it, nested runs included, are listed and counted."""
    (tmp_path / "2026-09-12_08-00-00_newer").mkdir()
    lock_folder(tmp_path / "2026-09-11_08-00-00_locked", mode)
    (tmp_path / "2026-09-10_14-07-03_older").mkdir()
    # Folders are visited in reverse name order, so this one comes last although
    # its run is the newest.
    (tmp_path / "2025-campaign" / "2026-09-13_08-00-00").mkdir(parents=True)
    service = ResultsService(str(tmp_path))

    assert [e["name"] for e in service.list_experiments()] == [
        "2025-campaign/2026-09-13_08-00-00",
        "2026-09-12_08-00-00_newer",
        "2026-09-10_14-07-03_older",
    ]
    # Read before the count, which scans, and warns, again.
    (warning,) = _warnings(service_log)
    assert str(tmp_path / "2026-09-11_08-00-00_locked") in warning
    assert os.strerror(errno.EACCES) in warning
    assert not any(record.exc_info for record in service_log.records)
    assert service.count_experiments() == 3


@needs_permissions
def test_a_run_that_links_into_a_locked_folder_costs_only_its_own_row(
    tmp_path, lock_folder, service_log, path_questions
):
    output_dir = tmp_path / "outputs"
    (output_dir / "2026-09-10_14-07-03").mkdir(parents=True)
    (tmp_path / "locked" / "run").mkdir(parents=True)
    os.symlink(tmp_path / "locked" / "run", output_dir / "2026-09-11_08-00-00")
    lock_folder(tmp_path / "locked")

    experiments = ResultsService(str(output_dir)).list_experiments()

    assert [e["name"] for e in experiments] == ["2026-09-10_14-07-03"]
    (warning,) = _warnings(service_log)
    assert str(output_dir / "2026-09-11_08-00-00") in warning


def test_a_run_that_links_to_itself_costs_only_its_own_row(tmp_path, service_log):
    """The refusal need not be about permissions."""
    (tmp_path / "2026-09-12_08-00-00").mkdir()
    os.symlink("2026-09-11_08-00-00", tmp_path / "2026-09-11_08-00-00")
    (tmp_path / "2026-09-10_14-07-03").mkdir()

    experiments = ResultsService(str(tmp_path)).list_experiments()

    assert [e["name"] for e in experiments] == [
        "2026-09-12_08-00-00",
        "2026-09-10_14-07-03",
    ]
    (warning,) = _warnings(service_log)
    assert str(tmp_path / "2026-09-11_08-00-00") in warning


def test_a_file_or_a_link_to_nothing_does_not_end_the_scan(tmp_path, service_log):
    """Both have a run's name and are visited before the run; neither warns."""
    (tmp_path / "2026-09-12_08-00-00").write_text("not a folder")
    os.symlink(tmp_path / "missing", tmp_path / "2026-09-11_08-00-00")
    (tmp_path / "2026-09-10_14-07-03").mkdir()

    experiments = ResultsService(str(tmp_path)).list_experiments()

    assert [e["name"] for e in experiments] == ["2026-09-10_14-07-03"]
    assert _warnings(service_log) == []


@needs_permissions
@pytest.mark.parametrize(
    ("link", "warned"), [("campaign", True), (".hidden", False)], ids=["other", "dot"]
)
def test_another_link_into_a_locked_folder_does_not_end_the_scan(
    tmp_path, lock_folder, service_log, raising_is_dir, link, warned
):
    """A dot folder is not looked into, so it gives no warning either."""
    output_dir = tmp_path / "outputs"
    # Visited after "campaign", but before ".hidden".
    (output_dir / "2026-09-10_14-07-03").mkdir(parents=True)
    # Visited after both.
    (output_dir / "-campaign" / "2026-09-11_08-00-00").mkdir(parents=True)
    (tmp_path / "locked" / "folder").mkdir(parents=True)
    os.symlink(tmp_path / "locked" / "folder", output_dir / link)
    lock_folder(tmp_path / "locked")

    experiments = ResultsService(str(output_dir)).list_experiments()

    assert [e["name"] for e in experiments] == [
        "-campaign/2026-09-11_08-00-00",
        "2026-09-10_14-07-03",
    ]
    warnings = _warnings(service_log)
    assert len(warnings) == (1 if warned else 0)
    assert all(str(output_dir / link) in warning for warning in warnings)


@needs_permissions
@pytest.mark.parametrize("file_name", ["FAILED", "experiment_summary.json"])
def test_a_status_file_that_links_into_a_locked_folder_keeps_the_other_rows(
    tmp_path, lock_folder, file_name
):
    """That run is listed too: such a link counts as no file."""
    output_dir = tmp_path / "outputs"
    linked = output_dir / "2026-09-11_08-00-00"
    linked.mkdir(parents=True)
    (output_dir / "2026-09-10_14-07-03").mkdir()
    (output_dir / "2026-09-12_08-00-00").mkdir()
    (tmp_path / "locked").mkdir()
    (tmp_path / "locked" / file_name).write_text("{}")
    os.symlink(tmp_path / "locked" / file_name, linked / file_name)
    lock_folder(tmp_path / "locked")

    experiments = ResultsService(str(output_dir)).list_experiments()

    assert [(e["name"], e["status"]) for e in experiments] == [
        ("2026-09-12_08-00-00", "unknown"),
        (linked.name, "unknown"),
        ("2026-09-10_14-07-03", "unknown"),
    ]


@needs_permissions
@pytest.mark.parametrize("mode", [0o300, 0o400], ids=["enter-only", "list-only"])
def test_an_output_directory_that_cannot_be_read_gives_one_warning(
    tmp_path, lock_folder, service_log, path_questions, mode
):
    """One warning names the directory, however many runs it holds."""
    output_dir = tmp_path / "outputs"
    (output_dir / "2026-09-10_14-07-03").mkdir(parents=True)
    (output_dir / "2026-09-11_08-00-00").mkdir()
    lock_folder(output_dir, mode)

    assert ResultsService(str(output_dir)).list_experiments() == []
    (warning,) = _warnings(service_log)
    assert warning.startswith("Error scanning output directory")
    assert str(output_dir) in warning


class _Latin1NamedPath(type(Path())):
    """A path whose folder ``latin1`` reads as a Latin-1 name.

    Linux allows such a name and Python reads it with a lone surrogate; other
    file systems refuse to create it, so the name is replaced only where it is
    read as text, not where the system is asked for the folder.
    """

    def __str__(self):
        return super().__str__().replace("latin1", "caf\udce9")

    def __fspath__(self):
        return super().__str__()

    @property
    def name(self):
        return super().name.replace("latin1", "caf\udce9")


@pytest.fixture
def latin1_listing(monkeypatch):
    """Make every listed folder named ``latin1`` read as a Latin-1 name."""
    iterdir = Path.iterdir
    monkeypatch.setattr(
        Path, "iterdir", lambda self: map(_Latin1NamedPath, iterdir(self))
    )


def test_a_folder_whose_name_is_not_utf8_is_left_out(
    tmp_path, latin1_listing, service_log
):
    """The page could not send a row that holds such a name to the browser."""
    (tmp_path / "latin1" / "2026-09-11_08-00-00").mkdir(parents=True)
    (tmp_path / ROOT / "2026-09-10_14-07-03").mkdir(parents=True)
    (tmp_path / "2026-01-15_10-00-00_exp").mkdir()

    experiments = ResultsService(str(tmp_path)).list_experiments()

    for row in experiments:
        assert (row["name"] + row["path"]).encode("utf-8")
    assert [e["name"] for e in experiments] == [
        f"{ROOT}/2026-09-10_14-07-03",
        "2026-01-15_10-00-00_exp",
    ]
    (warning,) = _warnings(service_log)
    assert "caf\\udce9" in warning
    # The warning itself can be written to a UTF-8 log.
    assert warning.encode("utf-8")


def test_a_folder_of_such_a_name_without_a_run_gives_no_warning(
    tmp_path, latin1_listing, service_log
):
    (tmp_path / "latin1").mkdir()
    (tmp_path / "latin1" / "notes.txt").write_text("no run here\n")

    assert ResultsService(str(tmp_path)).list_experiments() == []
    assert _warnings(service_log) == []


@needs_permissions
def test_a_folder_of_such_a_name_that_cannot_be_read_is_named_safely(
    tmp_path, latin1_listing, lock_folder, service_log
):
    lock_folder(tmp_path / "latin1")

    assert ResultsService(str(tmp_path)).list_experiments() == []
    (warning,) = _warnings(service_log)
    assert "caf\\udce9" in warning
    assert warning.encode("utf-8")


@needs_permissions
def test_a_link_of_such_a_name_into_a_locked_folder_is_named_safely(
    tmp_path, latin1_listing, raising_is_dir, lock_folder, service_log
):
    output_dir = tmp_path / "outputs"
    output_dir.mkdir()
    (tmp_path / "locked" / "folder").mkdir(parents=True)
    os.symlink(tmp_path / "locked" / "folder", output_dir / "latin1")
    lock_folder(tmp_path / "locked")

    assert ResultsService(str(output_dir)).list_experiments() == []
    (warning,) = _warnings(service_log)
    assert "caf\\udce9" in warning
    assert warning.encode("utf-8")


def test_the_page_shows_a_nested_run_and_its_row_opens_the_detail(
    tmp_path, monkeypatch, render_client
):
    """The row's name holds a ``/``; a click on it opens that run's detail."""
    name = f"{ROOT}/2026-09-10_14-07-03"
    run = tmp_path / name
    (run / "quic_test").mkdir(parents=True)
    (run / "quic_test" / "test.log").write_text("x\n")
    (run / "EXPERIMENT_REPORT.md").write_text("The nested run's report\n")
    (tmp_path / "2026-01-15_10-00-00_exp").mkdir()
    # NiceGUI is the optional "web" extra, which the tests above do not need.
    from nicegui import ui

    # Imported here, not at file top, so the page is the module now in
    # sys.modules even after a test that reloads panther.
    page = importlib.import_module("panther.webapp.pages.results")
    storage = SimpleNamespace(general={"output_dir": str(tmp_path)})
    monkeypatch.setattr(page, "app", SimpleNamespace(storage=storage))

    with render_client("/results-list-nested-run") as client:
        page.content()
        (table,) = _shown(client, ui.table)
        assert [(r["name"], r["date"]) for r in table.rows] == [
            (name, "2026-09-10"),
            ("2026-01-15_10-00-00_exp", "2026-01-15"),
        ]
        (dialog,) = _shown(client, ui.dialog)
        assert not dialog.value

        (on_row_click,) = [
            listener.handler
            for listener in table._event_listeners.values()
            if listener.type == "rowClick"
        ]
        on_row_click(SimpleNamespace(args=[{}, table.rows[0], 0]))

        assert dialog.value
        labels = [label.text for label in _shown(client, ui.label)]
        assert f"Experiment: {name}" in labels
        assert "No details available" not in labels
        assert [text for text in labels if text.endswith(": Error")] == []
        assert [m.content for m in _shown(client, ui.markdown)] == [
            "The nested run's report\n"
        ]
        assert [r["name"] for t in _shown(client, ui.table)[1:] for r in t.rows] == [
            "quic_test"
        ]


def _shown(client, kind):
    """Return the rendered elements of one NiceGUI class, in page order."""
    return [e for e in client.layout.descendants() if isinstance(e, kind)]
