"""On the Results pages one unreadable folder or odd file costs only itself.

A run's folder can hold a test folder that may not be entered, a link into such a
folder, a file another process removes, or a damaged file. Each is asked for on
its own: the run is listed, its window opens, its other tests, services and files
are shown, and a note names what could not be read. What is only missing is not
named. A damaged analysis file costs its own part of the summary, and counts at
the next look once it is repaired. What cannot be read changes no test's verdict.

For a path the system refuses to look at, ``Path.exists`` and its like raise in
some Python versions and answer False in others, so the tests of such paths run
with both.
"""

import importlib
import json
import logging
import os
import shutil
import stat
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from panther.core.reporting.status_collector import StatusCollector
from panther.webapp.services.results import ResultsService

SOUND = "2026-01-15_10-00-00_sound"
ODD = "2026-01-16_10-00-00_odd"
FIRST, LAST = "0_first", "9_last"
PASSED = "2026-01-15 10:00:00 - INFO - all tests passed\n"
HEALTH = [{"service_name": "server", "service_type": "iut", "status": "healthy"}]
NOTE = "Could not be read, or only in part: "

needs_permissions = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="this user enters a mode-000 folder",
)


@pytest.fixture
def lock():
    """Take a folder's permissions away, and give them back at teardown.

    Yields:
        A function that sets a folder's mode, 000 by default.
    """
    locked = []

    def set_mode(folder, mode=0):
        locked.append(folder)
        folder.chmod(mode)

    yield set_mode
    for folder in reversed(locked):
        if os.path.lexists(folder):
            folder.chmod(0o700)


@pytest.fixture(params=["raises", "answers-false"])
def path_questions(request, monkeypatch):
    """Ask ``Path``'s questions in both ways Python versions answer them.

    Returns:
        The way: "raises" or "answers-false".
    """

    def mode(path):
        try:
            return os.stat(path).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return 0

    answers = {
        "raises": {
            "exists": lambda self: bool(mode(self)),
            "is_dir": lambda self: stat.S_ISDIR(mode(self)),
            "is_file": lambda self: stat.S_ISREG(mode(self)),
        },
        "answers-false": {
            "exists": lambda self: os.path.exists(self),
            "is_dir": lambda self: os.path.isdir(self),
            "is_file": lambda self: os.path.isfile(self),
        },
    }
    for name, answer in answers[request.param].items():
        monkeypatch.setattr(Path, name, answer)
    return request.param


def _add_test(run, name, log=PASSED):
    """Create a test folder with a log, an event file and one service's log."""
    test = run / name
    phase = test / "logs" / "server" / "runtime"
    phase.mkdir(parents=True)
    (phase / "stdout.log").write_text("found\n")
    (test / "analysis").mkdir()
    (test / "events.jsonl").write_text('{"type": "test.started"}\n')
    (test / "test.log").write_text(log)
    return test


@pytest.fixture
def odd(tmp_path):
    """Create an odd run of two sound tests, beside a sound run.

    The odd run has a report and no summary, so its logs tell its status.
    """
    for name in [SOUND, ODD]:
        for test in [FIRST, LAST]:
            _add_test(tmp_path / "outputs" / name, test)
        (tmp_path / "outputs" / name / "EXPERIMENT_REPORT.md").write_text("# report\n")
    summary = {
        "status": "completed",
        "tests": {"results": [{"name": t, "status": "passed"} for t in [FIRST, LAST]]},
    }
    (tmp_path / "outputs" / SOUND / "experiment_summary.json").write_text(
        json.dumps(summary)
    )
    return tmp_path / "outputs" / ODD


def _statuses(run):
    """Return the list's statuses, as a new page load gives them."""
    rows = ResultsService(str(run.parent)).list_experiments()
    return {row["name"]: row["status"] for row in rows}


def _look(run):
    """Open a run's window; return its service, detail and tests."""
    service = ResultsService(str(run.parent))
    detail = service.get_experiment_detail(run.name)
    return service, detail, {t["name"]: t for t in service.list_tests(str(run))}


@pytest.fixture
def results_page(odd, monkeypatch):
    """Return the Results page, set to read the two runs."""
    # Imported here, not at file top, so the page is the module now in
    # sys.modules even after a test that reloads panther.
    page = importlib.import_module("panther.webapp.pages.results")
    storage = SimpleNamespace(general={"output_dir": str(odd.parent)})
    monkeypatch.setattr(page, "app", SimpleNamespace(storage=storage))
    return page


def _shown(client, kind):
    """Return the rendered elements of one NiceGUI class, in page order."""
    return [e for e in client.layout.descendants() if isinstance(e, kind)]


def _labels(client):
    from nicegui import ui

    return [label.text for label in _shown(client, ui.label)]


def _notes(client):
    return [t.removeprefix(NOTE) for t in _labels(client) if str(t).startswith(NOTE)]


def _table_with(client, column):
    """Return the one table that has a column of this name."""
    from nicegui import ui

    (table,) = [
        t
        for t in _shown(client, ui.table)
        if any(c["name"] == column for c in t.columns)
    ]
    return table


def _click(table, name):
    """Click the row of this name, as the browser reports it."""
    (on_row_click,) = [
        listener.handler
        for listener in table._event_listeners.values()
        if listener.type == "rowClick"
    ]
    (row,) = [r for r in table.rows if r["name"] == name]
    on_row_click(SimpleNamespace(args=[{}, row, 0]))


def _sendable(client):
    """Encode what the page would send to the browser."""
    from nicegui import json as browser_json

    return browser_json.dumps({e.id: e._to_dict() for e in _shown(client, object)})


# ---------------------------------------------------------------------------
# Every case at once
# ---------------------------------------------------------------------------


def _fill_with_every_case(run, lock):
    """Give the run one of each unreadable folder and odd file."""
    outside = run.parent.parent / "outside"
    (outside / "inner").mkdir(parents=True)
    (outside / "a.log").write_text("x\n")
    for name in ["1_locked", "2_listed"]:
        _add_test(run, name)
    (run / "3_link").symlink_to(outside / "inner")
    (run / "4_link.log").symlink_to(outside / "a.log")
    (run / "failed").mkdir()
    (run / "failed" / "test.log").write_text(PASSED)
    analysis = run / FIRST / "analysis"
    odd_health = {**HEALTH[0], "status": 5, "service_name": 10**30, "exit_code": 10**30}
    odd_health["error_summary"] = "half \ud800 pair"
    (analysis / "service_health.json").write_text(json.dumps([odd_health]))
    marked = {"results": {"passed": True, "analysis_summary": "half \ud800 pair"}}
    (analysis / "marked.json").write_bytes(
        b"\xef\xbb\xbf" + json.dumps(marked).encode("utf-8")
    )
    (run / LAST / "analysis" / "service_health.json").write_text("null")
    (run / LAST / "analysis" / "analysis_results.json").write_text('{"tester": ')
    lock(outside)
    lock(run / "1_locked")
    lock(run / "2_listed", 0o400)


@needs_permissions
def test_a_run_with_every_case_opens_beside_a_sound_one(
    odd, lock, results_page, render_client, path_questions
):
    from nicegui import ui

    _fill_with_every_case(odd, lock)

    with render_client("/results-every-case") as client:
        results_page.content()
        runs = _table_with(client, "date")
        assert [(r["name"], r["test_count"]) for r in runs.rows] == [
            (ODD, 3),
            (SOUND, 2),
        ]
        unread = ["1_locked", "2_listed", "3_link", "4_link.log"]
        for name in ["analysis_results", "service_health"]:
            unread.append(f"{LAST}/analysis/{name}.json")
        assert _notes(client) == [", ".join(f"{ODD}/{name}" for name in unread)]

        _click(runs, ODD)
        tests = _table_with(client, "services")
        assert [t["name"] for t in tests.rows] == [FIRST, LAST, "failed"]
        assert _notes(client)[1:] == [", ".join(unread)]

        _click(tests, FIRST)
        assert "half ? pair" in _labels(client)
        assert "Marked" in [e.text for e in _shown(client, ui.expansion)]
        assert [text for text in _labels(client) if text.endswith(": Error")] == []
        assert _sendable(client)


# ---------------------------------------------------------------------------
# Folders and links that refuse the look
# ---------------------------------------------------------------------------


@needs_permissions
@pytest.mark.parametrize("mode", [0o000, 0o400], ids=["no-access", "list-only"])
def test_a_locked_test_folder_costs_only_itself(odd, lock, path_questions, mode):
    lock(_add_test(odd, "5_locked"), mode)

    service, detail, tests = _look(odd)

    assert list(tests) == [FIRST, LAST]
    assert all(t["has_events"] and t["service_count"] == 1 for t in tests.values())
    assert detail["core_summary"]["tests"]["passed"] == 2
    listed = {a["path"] for a in detail["artifacts"]}
    assert {f"{t}/logs/server/runtime/stdout.log" for t in tests} <= listed
    assert service.unread_paths(str(odd)) == ["5_locked"]
    (row, _) = service.list_experiments()
    assert row["test_count"] == 2
    assert _statuses(odd) == {ODD: "unknown", SOUND: "completed"}


@needs_permissions
def test_a_recorded_test_whose_folder_is_locked_is_listed(odd, lock, path_questions):
    """Its status comes from the run's summary, and its folder is named."""
    run = odd.parent / SOUND
    lock(run / FIRST)

    service, _, tests = _look(run)

    assert [(t["status"], t["has_events"]) for t in tests.values()] == [
        ("passed", False),
        ("passed", True),
    ]
    assert service.get_test_detail(str(run), FIRST)["services"] == []
    assert service.unread_paths(str(run)) == [FIRST]
    assert service.unread_paths(str(run / FIRST)) == [str(run / FIRST)]


@needs_permissions
@pytest.mark.parametrize("name", ["5_link", "5_link.log", "FAILED", "report.md"])
def test_a_link_into_a_locked_folder_costs_only_itself(
    odd, tmp_path, lock, path_questions, name
):
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "target").write_text("x\n")
    (odd / "EXPERIMENT_REPORT.md").rename(odd / "z.md")
    (odd / name).symlink_to(tmp_path / "outside" / "target")
    lock(tmp_path / "outside")

    service, detail, tests = _look(odd)

    assert list(tests) == [FIRST, LAST]
    assert detail["status"] == "unknown"
    listed = {a["path"] for a in detail["artifacts"]}
    assert {f"{t}/logs/server/runtime/stdout.log" for t in tests} <= listed
    assert service.unread_paths(str(odd)) == [name]
    assert _statuses(odd) == {ODD: "unknown", SOUND: "completed"}


@needs_permissions
@pytest.mark.parametrize(
    "folder", ["logs", "logs/server", "logs/server/runtime", "analysis"]
)
def test_a_locked_folder_of_a_test_is_named_in_its_panel(
    odd, lock, path_questions, folder
):
    other = odd / FIRST / "logs" / "other" / "runtime"
    other.mkdir(parents=True)
    (other / "stdout.log").write_text("other\n")
    lock(odd / FIRST / folder)
    service = ResultsService(str(odd.parent))

    detail = service.get_test_detail(str(odd), FIRST)
    service.get_service_logs(str(odd), FIRST, "server")

    assert service.unread_paths(str(odd / FIRST)) == [folder]
    if folder != "logs":
        assert "other" in [s["service_name"] for s in detail["services"]]
        logs = service.get_service_logs(str(odd), FIRST, "other")
        assert logs["runtime"]["stdout"] == "other\n"


READERS = {
    "tests": lambda service, run: service.list_tests(str(run)),
    "detail": lambda service, run: service.get_test_detail(str(run), FIRST),
    "logs": lambda service, run: service.get_service_logs(str(run), FIRST, "server"),
    "analysis": lambda service, run: service.get_analysis_results(str(run), FIRST),
}


@needs_permissions
@pytest.mark.parametrize(
    "folder, reader",
    [
        ("logs", "tests"),
        ("logs", "detail"),
        ("logs", "logs"),
        ("logs/server", "detail"),
        ("logs/server", "logs"),
        ("logs/server/runtime", "detail"),
        ("logs/server/runtime", "logs"),
        ("analysis", "tests"),
        ("analysis", "detail"),
        ("analysis", "analysis"),
    ],
)
def test_each_reader_alone_names_a_locked_folder(
    odd, lock, path_questions, folder, reader
):
    lock(odd / FIRST / folder)
    service = ResultsService(str(odd.parent))

    READERS[reader](service, odd)

    assert service.unread_paths(str(odd / FIRST)) == [folder]


@needs_permissions
def test_a_locked_folder_with_artifacts_only_is_named(odd, lock, path_questions):
    (odd / "kept" / "deep").mkdir(parents=True)
    lock(odd / "kept" / "deep")

    service, detail, _ = _look(odd)

    assert len(detail["artifacts"]) == 4
    assert service.unread_paths(str(odd)) == ["kept/deep"]


@needs_permissions
def test_the_note_above_a_clicked_test_names_its_locked_file(
    odd, lock, results_page, render_client
):
    lock(odd / FIRST / "events.jsonl")

    with render_client("/results-locked-test-file") as client:
        results_page.content()
        _click(_table_with(client, "date"), ODD)
        _click(_table_with(client, "services"), FIRST)
        assert "events.jsonl" in _notes(client)

        _click(_table_with(client, "services"), LAST)
        assert "events.jsonl" not in _notes(client)


@needs_permissions
def test_a_tests_notes_start_afresh_when_it_is_clicked_again(odd, lock):
    lock(odd / FIRST / "events.jsonl")
    service, _, _ = _look(odd)
    service.get_test_detail(str(odd), FIRST)
    assert service.get_test_events(str(odd), FIRST) == []
    assert service.unread_paths(str(odd / FIRST)) == ["events.jsonl"]

    (odd / FIRST / "events.jsonl").chmod(0o600)

    service.get_test_detail(str(odd), FIRST)
    assert len(service.get_test_events(str(odd), FIRST)) == 1
    assert service.unread_paths(str(odd / FIRST)) == []


@needs_permissions
@pytest.mark.parametrize(
    "name",
    [
        "events.jsonl",
        "error_events.jsonl",
        "logs/server/runtime/stdout.log",
        "logs/server/runtime/compilation_status.txt",
        "analysis/marked.json",
        "test_results.jsonl",
    ],
)
def test_a_locked_file_of_a_test_is_named(odd, lock, name):
    (odd / FIRST / name).write_text("{}\n")
    lock(odd / FIRST / name)
    service, detail, _ = _look(odd)

    service.get_test_detail(str(odd), FIRST)
    service.get_test_events(str(odd), FIRST)
    service.get_service_logs(str(odd), FIRST, "server")
    service.get_analysis_results(str(odd), FIRST)

    assert service.unread_paths(str(odd / FIRST)) == [name]
    assert detail["core_summary"]["tests"]["passed"] == 2


@needs_permissions
@pytest.mark.parametrize(
    "name", ["EXPERIMENT_REPORT.md", "experiment_events.log", "experiment_summary.json"]
)
def test_a_locked_file_of_a_run_is_named(odd, lock, name):
    (odd / name).write_text("{}\n")
    lock(odd / name)

    service, _, tests = _look(odd)

    assert list(tests) == [FIRST, LAST]
    assert service.unread_paths(str(odd)) == [name]
    if name.endswith("events.log"):
        alone = ResultsService(str(odd.parent))
        assert alone.get_experiment_events(str(odd)) == []
        assert alone.unread_paths(str(odd)) == [name]


@pytest.mark.parametrize("content", ["[]", '{"status": '])
def test_a_damaged_run_summary_is_named_until_it_is_repaired(odd, content):
    summary = odd / "experiment_summary.json"
    summary.write_text(content)
    service = ResultsService(str(odd.parent))
    service.list_experiments()
    assert service.unread_paths() == [f"{ODD}/experiment_summary.json"]

    summary.write_text('{"status": "completed"}')

    service.get_experiment_detail(ODD)
    assert service.unread_paths() == []
    summary.write_text(content)
    service.get_experiment_detail(ODD)
    summary.write_text('{"status": "completed"}')
    service.list_experiments()
    assert service.unread_paths() == []


@needs_permissions
def test_a_marked_run_that_cannot_be_listed_is_failed(odd, lock):
    """It can be entered, so its marker and its other known files are found."""
    (odd / "FAILED").touch()
    lock(odd, 0o300)

    assert _statuses(odd) == {ODD: "failed", SOUND: "completed"}


@needs_permissions
def test_runs_that_cannot_be_read_are_named_on_the_page(
    odd, lock, results_page, render_client, path_questions
):
    (odd.parent / "campaign" / SOUND).mkdir(parents=True)
    (odd.parent / "locked-campaign").mkdir()
    (odd.parent.parent / "outside" / "inner").mkdir(parents=True)
    (odd.parent / "linked").symlink_to(odd.parent.parent / "outside" / "inner")
    lock(odd.parent.parent / "outside")
    lock(odd.parent / "campaign" / SOUND)
    lock(odd.parent / "locked-campaign")
    lock(odd)

    with render_client("/results-locked-runs") as client:
        results_page.content()

        assert [r["name"] for r in _table_with(client, "date").rows] == [SOUND]
        unread = [ODD, f"campaign/{SOUND}", "linked", "locked-campaign"]
        assert _notes(client) == [", ".join(unread)]


@needs_permissions
def test_an_output_directory_that_cannot_be_read_is_named_on_the_page(
    odd, lock, results_page, render_client
):
    lock(odd.parent)

    with render_client("/results-locked-outputs") as client:
        results_page.content()

        assert "No experiment results found." in _labels(client)
        assert _notes(client) == [str(odd.parent)]


@needs_permissions
def test_an_output_directory_in_a_locked_folder_is_named_on_the_page(
    odd, lock, path_questions, results_page, render_client, warnings
):
    lock(odd.parent.parent)

    with render_client("/results-outputs-in-a-locked-folder") as client:
        results_page.content()

        assert "No experiment results found." in _labels(client)
        assert _notes(client) == [str(odd.parent.parent)]
    (warning,) = warnings
    assert str(odd.parent) in warning


def test_a_long_note_names_ten_paths_and_counts_the_others(
    results_page, render_client, monkeypatch
):
    names = [str(n) for n in range(12)]
    monkeypatch.setattr(
        results_page.ResultsService, "unread_paths", lambda self, folder=None: names
    )

    with render_client("/results-long-note") as client:
        results_page.content()

        assert _notes(client) == ["0, 1, 2, 3, 4, 5, 6, 7, 8, 9 and 2 more"]


def test_a_missing_folder_or_file_is_not_named(odd):
    shutil.rmtree(odd / FIRST / "analysis")
    (odd / LAST / "events.jsonl").unlink()
    (odd / LAST / "gone.log").symlink_to(odd / "nothing")
    (odd / "gone.log").symlink_to(odd / "nothing")

    service, _, tests = _look(odd)
    service.get_test_events(str(odd), LAST)

    assert list(tests) == [FIRST, LAST]
    assert service.unread_paths() == service.unread_paths(str(odd)) == []


@pytest.mark.parametrize("step", ["listed", "looked-at", "walked", "replaced"])
def test_what_goes_away_while_it_is_read_is_passed_over(odd, monkeypatch, step):
    """Another process removes it between two steps of a reader, or replaces it."""
    folder = _add_test(odd, "5_gone")
    file = folder / "logs" / "server" / "runtime" / "stdout.log"
    listed, scan, removed = Path.iterdir, os.scandir, []
    is_file, look = Path.is_file, os.stat

    def remove():
        if not removed:
            removed.append(folder)
            shutil.rmtree(folder)

    def iterdir(self):
        entries = list(listed(self))
        if step == "listed" and folder in entries:
            remove()
        return iter(entries)

    def is_file_and_goes(self):
        answer = is_file(self)
        if step == "looked-at" and self == file:
            remove()
        return answer

    def look_and_goes(path, **options):
        answer = look(path, **options)
        if step == "looked-at" and str(path) == str(file):
            remove()
        return answer

    def scandir(path="."):
        walked = step in ("walked", "replaced")
        if walked and not removed and str(path) == str(folder / "logs"):
            remove()
            try:
                return scan(path)
            finally:
                if step == "replaced":
                    (folder / "logs").mkdir(parents=True)
        return scan(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(Path, "is_file", is_file_and_goes)
    monkeypatch.setattr(os, "stat", look_and_goes)
    monkeypatch.setattr(os, "scandir", scandir)

    service, detail, tests = _look(odd)
    assert service.unread_paths() == []
    service.get_test_detail(str(odd), "5_gone")
    assert removed

    assert {FIRST, LAST} <= set(tests)
    listed_files = {a["path"] for a in detail["artifacts"]}
    assert {f"{t}/logs/server/runtime/stdout.log" for t in [FIRST, LAST]} <= (
        listed_files
    )
    assert service.unread_paths() == []


@pytest.mark.parametrize("step", ["listed", "looked-at"])
def test_a_log_that_goes_away_once_it_is_found_is_not_named(odd, monkeypatch, step):
    from panther.core.utils.file_utils import FileUtils

    (odd / "run.log").write_text("x\n")
    listed, read = Path.glob, FileUtils.read_text_bounded

    def glob(self, pattern):
        found = list(listed(self, pattern))
        for path in found:
            path.unlink()
        return iter(found)

    def read_too_late(path, *args, **kwargs):
        Path(path).unlink()
        return read(path, *args, **kwargs)

    if step == "listed":
        monkeypatch.setattr(Path, "glob", glob)
    else:
        monkeypatch.setattr(FileUtils, "read_text_bounded", read_too_late)
    service = ResultsService(str(odd.parent))

    assert service.read_log_lines(str(odd)) == []
    assert not (odd / "run.log").exists()
    assert service.unread_paths() == []


def test_a_log_replaced_while_it_is_read_is_not_named(odd, monkeypatch):
    """It was missing when it was read, and is there again afterwards."""
    log = odd / "run.log"
    log.write_text("new\n")
    read_text = Path.read_text

    def read_between(self, *args, **kwargs):
        if self == log:
            raise FileNotFoundError(2, "No such file or directory", str(log))
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_between)
    service = ResultsService(str(odd.parent))

    assert service.read_log_lines(str(odd)) == []
    assert service.unread_paths() == []


def test_a_log_folder_that_goes_away_leaves_no_log(odd, monkeypatch):
    """``Path.glob`` raises there in some Python versions."""

    def glob(self, pattern):
        raise FileNotFoundError(2, "No such file or directory", str(self / "logs"))

    monkeypatch.setattr(Path, "glob", glob)
    service = ResultsService(str(odd.parent))

    assert service.read_log_lines(str(odd)) == []
    assert service.unread_paths() == []


def test_two_readers_beside_a_writer_that_removes_folders(odd):
    """The writer fills and removes a run and a test folder all the while."""
    done = threading.Event()
    problems, looks = [], []

    def read():
        while not done.is_set():
            try:
                service, detail, tests = _look(odd)
                service.get_test_detail(str(odd), "5_passing")
                rows = service.list_experiments()
                assert {ODD, SOUND} <= {r["name"] for r in rows}
                assert {FIRST, LAST} <= set(tests)
                assert detail["core_summary"]["tests"]["total"] >= 2
                assert service.unread_paths() == []
                looks.append(1)
            except Exception as e:
                problems.append(repr(e))
                return

    readers = [threading.Thread(target=read) for _ in range(2)]
    for reader in readers:
        reader.start()
    try:
        for round_number in range(400):
            for folder in [odd, odd.parent / "2026-01-17_10-00-00_passing"]:
                analysis = _add_test(folder, "5_passing") / "analysis"
                # Renamed once it is whole: a reader would name one cut short.
                (analysis / "a.part").write_text("{}")
                (analysis / "a.part").rename(analysis / "a.json")
                shutil.rmtree(folder / "5_passing")
            if problems or (round_number >= 40 and len(looks) >= 40):
                break
    finally:
        done.set()
        for reader in readers:
            reader.join(timeout=60)

    assert problems == []
    assert looks


# ---------------------------------------------------------------------------
# Damaged files
# ---------------------------------------------------------------------------

DEEP = "[" * 100_000 + "]" * 100_000
each_damage = pytest.mark.parametrize(
    "content",
    [b'{"a": ', b"null", b"5", b"\xe9", b"9" * 5000, DEEP.encode()],
    ids=["truncated", "null", "a-number", "not-utf8", "very-long-number", "deep"],
)


@pytest.fixture
def readings(monkeypatch):
    """Return the folders whose logs are read, one entry for each reading."""
    module = importlib.import_module("panther.core.reporting.status_collector")
    collect = module.StatusCollector.collect_experiment_summary
    folders = []

    def count(self):
        folders.append(self.experiment_dir.name)
        return collect(self)

    monkeypatch.setattr(module.StatusCollector, "collect_experiment_summary", count)
    return folders


@each_damage
@pytest.mark.parametrize("name", ["service_health.json", "analysis_results.json"])
def test_a_damaged_analysis_file_costs_only_its_own_part(odd, name, content):
    (odd / LAST / "analysis" / "service_health.json").write_text(json.dumps(HEALTH))
    (odd / FIRST / "analysis" / name).write_bytes(content)
    # Only a cut analysis file leaves the verdict to the test's log
    judged = name == "service_health.json" or content.startswith(b"{")

    service, detail, _ = _look(odd)

    assert detail["core_summary"]["tests"]["passed"] == 1 + judged
    assert [s["test_name"] for s in service.get_service_health(str(odd))] == [LAST]
    status = "completed" if judged else "unknown"
    assert _statuses(odd) == {ODD: status, SOUND: "completed"}
    assert service.unread_paths(str(odd)) == [f"{FIRST}/analysis/{name}"]


def test_a_damaged_entry_leaves_the_others(odd):
    health = odd / FIRST / "analysis" / "service_health.json"
    health.write_text(json.dumps([5, HEALTH[0]]))
    results = {"odd": ["x"], "other": {"results": {"passed": False}}}
    (odd / FIRST / "analysis" / "analysis_results.json").write_text(json.dumps(results))

    service, detail, _ = _look(odd)

    assert detail["core_summary"]["tests"]["failed"] == 1
    assert len(service.get_service_health(str(odd))) == 1
    assert service.unread_paths(str(odd)) == [
        f"{FIRST}/analysis/{n}.json" for n in ["analysis_results", "service_health"]
    ]


@pytest.mark.parametrize(
    "line",
    [
        "{",
        "9" * 5000,
        DEEP,
        "5",
        "null",
        '["test.failed"]',
        '{"event_type": ["test.failed"]}',
        '{"event_type": {"a": 1}}',
    ],
    ids=[
        "truncated",
        "very-long-number",
        "deep",
        "a-number",
        "null",
        "a-list",
        "type-a-list",
        "type-an-object",
    ],
)
def test_a_damaged_outcome_line_leaves_the_others(odd, line):
    """The file is named for a line that is not a JSON object."""
    named = [] if line.startswith('{"') else [f"{FIRST}/error_events.jsonl"]
    record = {"event_type": "test.failed", "timestamp": "2", "error_message": "broke"}
    (odd / FIRST / "error_events.jsonl").write_text(f"{line}\n\n{json.dumps(record)}\n")

    service, detail, _ = _look(odd)

    first, last = sorted(
        detail["core_summary"]["tests"]["results"], key=lambda r: r["name"]
    )
    assert (first["status"], first["error_message"]) == ("failed", "broke")
    assert last["status"] == "passed"
    assert service.unread_paths(str(odd)) == named


def _entry_too_deep_to_copy():
    """Return a health entry, as text, with a value that is nested too deeply.

    Python parses the value, and cannot make the summary a dict with it.
    """
    module = importlib.import_module("panther.core.reporting.status_collector")
    for depth in range(100, 50_000, 50):
        value = json.loads("[" * depth + "]" * depth)
        try:
            module.ServiceHealthSummary("s", "iut", value).to_dict()
        except RecursionError:
            break
    else:
        pytest.fail("no value is too deep")
    return f'{{"service_name": "deep", "error_summary": {"[" * depth + "]" * depth}}}'


def _namings(collector, monkeypatch):
    """Return the files the collector finds and names, call by call."""
    could_not_read, handed_in = collector.paths.could_not_read, []

    def note(path, *args, **kwargs):
        if os.path.lexists(path):
            handed_in.append(Path(path).name)
        return could_not_read(path, *args, **kwargs)

    monkeypatch.setattr(collector.paths, "could_not_read", note)
    return handed_in


def test_many_damaged_outcome_lines_name_the_file_once(odd, monkeypatch):
    (odd / FIRST / "error_events.jsonl").write_text("plain text\n" * 5)
    (odd / FIRST / "test_results.jsonl").write_text("{}\n")

    collector = StatusCollector(odd)
    namings = _namings(collector, monkeypatch)
    collector.collect_experiment_summary()

    assert namings == ["error_events.jsonl"]


def test_many_damaged_entries_name_the_file_once_and_give_one_warning(
    odd, monkeypatch, warnings
):
    health = odd / FIRST / "analysis" / "service_health.json"
    entries = f"5, {json.dumps(HEALTH[0])}, 6, {_entry_too_deep_to_copy()}"
    health.write_text(f"[{entries}]")

    collector = StatusCollector(odd)
    namings = _namings(collector, monkeypatch)
    summary = collector.collect_experiment_summary()

    assert [s.service_name for s in summary.services] == ["server"]
    assert namings == ["service_health.json"]
    assert warnings == [
        f"Leaving out 3 of 4 entries of {ascii(str(health))}; "
        "the first: it is no object"
    ]


@pytest.mark.parametrize("recorded", [False, True])
@pytest.mark.parametrize(
    "log",
    [
        "2026-99-99 10:00:00 - INFO - all tests passed\n",
        "2026-99-99 10:00:00 - INFO - Starting Test: one\n" + PASSED,
        PASSED + "2026-02-30 10:00:00 - INFO - done\n",
    ],
    ids=["first-line", "starting-line", "last-line"],
)
def test_a_test_log_with_a_date_that_is_none_is_named_until_it_is_repaired(
    odd, readings, log, recorded
):
    """The test stays unknown until then, unless its outcome is recorded."""
    if recorded:
        (odd / FIRST / "test_results.jsonl").write_text(
            '{"event_type": "test.completed", "timestamp": "2"}\n'
        )
    (odd / FIRST / "test.log").write_text(log)
    status = "completed" if recorded else "unknown"
    for _ in range(3):
        service = ResultsService(str(odd.parent))
        (row, _) = service.list_experiments()
        assert (row["status"], service.unread_paths()) == (
            status,
            [f"{ODD}/{FIRST}/test.log"],
        )
    assert readings == [ODD]
    service, _, _ = _look(odd)
    assert service.unread_paths(str(odd)) == [f"{FIRST}/test.log"]

    (odd / FIRST / "test.log").write_text(PASSED)

    service = ResultsService(str(odd.parent))
    (row, _) = service.list_experiments()
    assert (row["status"], service.unread_paths()) == ("completed", [])


def test_a_repaired_file_counts_at_the_next_look(odd, readings):
    """Until then the logs are not read again for the list."""
    results = odd / FIRST / "analysis" / "analysis_results.json"
    results.write_text('{"tester": ')
    assert [_statuses(odd)[ODD] for _ in range(3)] == ["completed"] * 3
    assert readings == [ODD]
    later_page = ResultsService(str(odd.parent))
    later_page.list_experiments()
    named = f"{ODD}/{FIRST}/analysis/analysis_results.json"
    assert (later_page.unread_paths(), readings) == ([named], [ODD])

    results.write_text('{"tester": {"results": {"passed": false}}}')

    assert [_statuses(odd)[ODD] for _ in range(3)] == ["failed"] * 3
    assert readings == [ODD, ODD]


@pytest.mark.parametrize("relative_first", [True, False])
def test_each_spelling_of_the_output_folder_names_the_same_paths(
    odd, readings, monkeypatch, relative_first
):
    """The lists read the logs once; the page's default folder is relative."""
    (odd / FIRST / "analysis" / "service_health.json").write_text("null")
    monkeypatch.chdir(odd.parent.parent)
    folders = [odd.parent.name, f"{odd.parent.name}/../{odd.parent.name}"]
    folders.append(str(odd.parent))

    name = f"{FIRST}/analysis/service_health.json"
    listed = []

    for folder in folders if relative_first else reversed(folders):
        service = ResultsService(folder)
        (row,) = [r for r in service.list_experiments() if r["name"] == ODD]
        assert service.unread_paths() == [f"{ODD}/{name}"]
        listed.append((service, row))
    assert readings == [ODD]

    for service, row in listed:
        service.get_experiment_detail(ODD)
        assert service.unread_paths(row["path"]) == [name]


def test_a_file_repaired_while_it_is_read_counts_at_the_next_look(odd, monkeypatch):
    health = odd / FIRST / "analysis" / "service_health.json"
    health.write_text("null")
    load = json.load

    def load_and_repair(stream):
        content = load(stream)
        health.write_text(json.dumps(HEALTH))
        return content

    monkeypatch.setattr(json, "load", load_and_repair)
    service = ResultsService(str(odd.parent))
    assert service.get_service_health(str(odd)) == []

    assert len(service.get_service_health(str(odd))) == 1


def test_a_repaired_file_counts_on_a_page_left_open(odd):
    run = odd.parent / SOUND
    health = run / FIRST / "analysis" / "service_health.json"
    health.write_text("null")
    service, _, _ = _look(run)
    assert service.get_service_health(str(run)) == []

    health.write_text(json.dumps(HEALTH))

    assert len(service.get_service_health(str(run))) == 1
    assert service.unread_paths(str(run)) == []


@needs_permissions
@pytest.mark.parametrize("name", [FIRST, f"{FIRST}/test.log"])
def test_a_path_that_is_unlocked_counts_at_the_next_look(odd, lock, readings, name):
    lock(odd / name)
    assert [_statuses(odd)[ODD] for _ in range(3)] == ["unknown"] * 3
    assert readings == [ODD]

    (odd / name).chmod(0o700)

    assert [_statuses(odd)[ODD] for _ in range(3)] == ["completed"] * 3
    assert readings == [ODD, ODD]


@needs_permissions
@pytest.mark.parametrize("mode", [0o000, 0o300])
def test_a_test_whose_logs_cannot_be_listed_is_failed_and_they_are_named(
    odd, lock, readings, mode
):
    """It reads as one with an empty logs folder until the folder is opened."""
    (odd / FIRST / "test.log").write_text("nothing to go by\n")
    lock(odd / FIRST / "logs", mode)
    for _ in range(3):
        service = ResultsService(str(odd.parent))
        (row, _) = service.list_experiments()
        named = [f"{ODD}/{FIRST}/logs"]
        assert (row["status"], service.unread_paths()) == ("failed", named)
    assert readings == [ODD]

    (odd / FIRST / "logs").chmod(0o700)

    assert _statuses(odd)[ODD] == "unknown"


@needs_permissions
def test_a_locked_folder_that_is_removed_is_no_longer_named(odd, lock):
    (odd / "5_locked").mkdir()
    lock(odd / "5_locked")
    service = ResultsService(str(odd.parent))
    (row, _) = service.list_experiments()
    assert (row["status"], service.unread_paths(str(odd))) == (
        "unknown",
        ["5_locked"],
    )

    (odd / "5_locked").rmdir()

    (row, _) = service.list_experiments()
    assert (row["status"], service.unread_paths()) == ("completed", [])


def test_an_analysis_file_with_a_byte_order_mark_is_read(odd):
    """The panel, the status and the health cards all take it."""
    analysis = odd / FIRST / "analysis"
    results = {"tester": {"results": {"passed": False}}}
    for name, content in [("analysis_results", results), ("service_health", HEALTH)]:
        text = json.dumps(content).encode("utf-8")
        (analysis / f"{name}.json").write_bytes(b"\xef\xbb\xbf" + text)

    service, detail, _ = _look(odd)

    assert detail["core_summary"]["tests"]["failed"] == 1
    assert len(service.get_service_health(str(odd))) == 1
    read = service.get_analysis_results(str(odd), FIRST)
    assert read == {"analysis_results": results, "service_health": HEALTH}
    assert service.unread_paths(str(odd)) == []


# What PANTHER writes for a tester without a result, and for one that raised
NO_RESULT = {"results": None, "duration": 0.1, "status": "no_results"}
RAISED = {"results": None, "error": "broke", "status": "failed"}


@pytest.mark.parametrize("silent", [NO_RESULT, RAISED], ids=["no-result", "raised"])
@pytest.mark.parametrize("silent_first", [True, False])
@pytest.mark.parametrize("passed", [None, True, False])
def test_a_tester_without_a_verdict_is_no_damage(odd, silent, silent_first, passed):
    """The test reads unknown, unless a tester before that one failed."""
    testers = [("silent", silent)]
    if passed is not None:
        verdict = {"results": {"passed": passed}, "status": "completed"}
        testers.insert(1 if silent_first else 0, ("other", verdict))
    results = odd / FIRST / "analysis" / "analysis_results.json"
    results.write_text(json.dumps(dict(testers)))
    status = "failed" if passed is False and not silent_first else "unknown"

    service = ResultsService(str(odd.parent))
    (row, _) = service.list_experiments()

    assert (row["status"], service.unread_paths()) == (status, [])


@pytest.mark.parametrize("entry", [5, None, [1], {"results": [1]}, {"results": 5}])
@pytest.mark.parametrize("odd_last", [True, False])
def test_a_tester_whose_entry_is_no_object_is_named(odd, entry, odd_last):
    """Also after one that failed, which decides the verdict."""
    testers = [("odd", entry), ("other", {"results": {"passed": False}})]
    results = dict(reversed(testers) if odd_last else testers)
    (odd / FIRST / "analysis" / "analysis_results.json").write_text(json.dumps(results))

    service, detail, _ = _look(odd)

    passed_over = odd_last or not isinstance(entry, dict)
    assert detail["status"] == ("failed" if passed_over else "unknown")
    assert service.unread_paths(str(odd)) == [f"{FIRST}/analysis/analysis_results.json"]


# ---------------------------------------------------------------------------
# No verdict moves
# ---------------------------------------------------------------------------

# A verdict's first letter beside a log with an error line, one that says the
# tests passed and one that says neither. The answers were recorded from the
# collector as it was before it named what it cannot read.
LOG_LINES = ["- ERROR - broke\n", "all tests passed\n", "nothing to go by\n"]
TESTER = b'{"results": {"passed": %s}}'
TESTER_PASSED, TESTER_FAILED = TESTER % b"true", TESTER % b"false"


def _verdicts(run):
    """Return the first test's verdict beside each log, as one word."""
    letters = []
    for line in LOG_LINES:
        (run / FIRST / "test.log").write_text(line)
        summary = StatusCollector(run).collect_experiment_summary()
        (status,) = [r.status.value for r in summary.tests if r.name == FIRST]
        letters.append(status[0].upper())
    return "".join(letters)


@pytest.mark.parametrize(
    "tester, verdicts",
    # Alone, before one that passed, before one that failed, and after each
    [
        pytest.param(b'{"results": null}', "UUU UUU UUU UUU FFF", id="results-null"),
        pytest.param(b'{"results": "x"}', "UUU UUU UUU UUU FFF", id="results-a-text"),
        pytest.param(
            b'{"results": ""}', "UUU UUU UUU UUU FFF", id="results-an-empty-text"
        ),
        pytest.param(b'{"results": [1]}', "UUU UUU UUU UUU FFF", id="results-a-list"),
        pytest.param(
            b'{"results": []}', "UUU UUU UUU UUU FFF", id="results-an-empty-list"
        ),
        pytest.param(b'{"results": 5}', "UUU UUU UUU UUU FFF", id="results-a-number"),
        pytest.param(b'{"results": {}}', "FPU PPP FFF PPP FFF", id="results-empty"),
        pytest.param(b"null", "FPU PPP FFF PPP FFF", id="entry-null"),
        pytest.param(b"5", "FPU PPP FFF PPP FFF", id="entry-a-number"),
        pytest.param(b"[1]", "FPU PPP FFF PPP FFF", id="entry-a-list"),
        pytest.param(
            b'{"passed": false}', "FFF FFF FFF FFF FFF", id="entry-with-its-verdict"
        ),
        pytest.param(TESTER % b"null", "FPU PPP FFF PPP FFF", id="passed-null"),
        pytest.param(TESTER % b'"no"', "FPU PPP FFF PPP FFF", id="passed-a-text"),
        pytest.param(TESTER % b'"\xe9"', "UUU UUU UUU UUU UUU", id="not-utf8"),
        pytest.param(
            TESTER % (b"9" * 5000), "UUU UUU UUU UUU UUU", id="very-long-number"
        ),
        pytest.param(TESTER % DEEP.encode(), "UUU UUU UUU UUU UUU", id="deep"),
        pytest.param(b'{"results": {"pass', "FPU FPU FPU FPU FPU", id="cut-short"),
        pytest.param(TESTER_PASSED, "PPP PPP FFF PPP FFF", id="passed"),
        pytest.param(TESTER_FAILED, "FFF FFF FFF FFF FFF", id="failed"),
    ],
)
def test_a_tester_of_any_shape_leaves_the_verdict_as_it_was(odd, tester, verdicts):
    given = []
    for testers in [
        [tester],
        [tester, TESTER_PASSED],
        [tester, TESTER_FAILED],
        [TESTER_PASSED, tester],
        [TESTER_FAILED, tester],
    ]:
        entries = b", ".join(b'"t%d": %s' % pair for pair in enumerate(testers))
        results = odd / FIRST / "analysis" / "analysis_results.json"
        results.write_bytes(b"{%s}" % entries)
        given.append(_verdicts(odd))

    assert " ".join(given) == verdicts


@pytest.mark.parametrize(
    "content, verdicts",
    [
        pytest.param(b"", "FPU", id="empty"),
        pytest.param(b"null", "UUU", id="null"),
        pytest.param(b"0", "UUU", id="a-number"),
        pytest.param(b'"x"', "UUU", id="a-text"),
        pytest.param(b"[]", "UUU", id="an-empty-list"),
        pytest.param(b"[" + TESTER_FAILED + b"]", "UUU", id="a-list"),
        pytest.param(b"{}", "FPU", id="an-empty-object"),
        pytest.param(b"\xe9", "UUU", id="not-utf8"),
        pytest.param(b"9" * 5000, "UUU", id="very-long-number"),
        pytest.param(DEEP.encode(), "UUU", id="deep"),
        pytest.param(b"{} {}", "FPU", id="more-than-one"),
    ],
)
def test_an_analysis_file_of_any_shape_leaves_the_verdict_as_it_was(
    odd, content, verdicts
):
    (odd / FIRST / "analysis" / "analysis_results.json").write_bytes(content)

    assert _verdicts(odd) == verdicts


@needs_permissions
@pytest.mark.parametrize(
    "folder, mode, verdicts",
    [
        ("analysis/analysis_results.json", 0o000, "FPU"),
        ("analysis", 0o300, "FFF"),
        ("logs", 0o000, "FPF"),
        ("logs", 0o300, "FPF"),
        ("logs", 0o400, "FPU"),
        ("logs/server", 0o000, "FPU"),
        ("logs/server", 0o400, "FPU"),
    ],
)
def test_a_locked_folder_or_file_leaves_the_verdict_as_it_was(
    odd, lock, folder, mode, verdicts
):
    """The test holds an analysis file that says failed, and an error file."""
    results = odd / FIRST / "analysis" / "analysis_results.json"
    if folder.startswith("analysis"):
        results.write_bytes(b'{"tester": %s}' % TESTER_FAILED)
    else:
        (odd / FIRST / "logs" / "server" / "s.err.log").write_text("broke\n")
    lock(odd / FIRST / folder, mode)

    assert _verdicts(odd) == verdicts


@needs_permissions
def test_a_logs_folder_that_links_into_a_locked_one_leaves_the_verdict_as_it_was(
    odd, tmp_path, lock, path_questions
):
    shutil.rmtree(odd / FIRST / "logs")
    (tmp_path / "outside" / "inner").mkdir(parents=True)
    (odd / FIRST / "logs").symlink_to(tmp_path / "outside" / "inner")
    lock(tmp_path / "outside")

    assert _verdicts(odd) == "FPU"
    # Where Path.exists raises, what the log says of fast-fail goes too
    (odd / FIRST / "test.log").write_text("Fast-fail terminating\n")
    summary = StatusCollector(odd).collect_experiment_summary()
    assert summary.fast_fail.triggered == (path_questions == "answers-false")


@needs_permissions
def test_a_logs_folder_that_links_into_a_locked_one_is_named(odd, tmp_path, lock):
    (odd / FIRST / "test.log").write_text("nothing to go by\n")
    shutil.rmtree(odd / FIRST / "logs")
    (tmp_path / "outside" / "inner").mkdir(parents=True)
    (odd / FIRST / "logs").symlink_to(tmp_path / "outside" / "inner")
    lock(tmp_path / "outside")

    service = ResultsService(str(odd.parent))
    service.list_experiments()

    assert service.unread_paths() == [f"{ODD}/{FIRST}/logs"]


def test_an_analysis_file_that_links_to_itself_leaves_the_verdict_to_the_log(odd):
    results = odd / FIRST / "analysis" / "analysis_results.json"
    results.symlink_to(results)

    assert _verdicts(odd) == "FPU"


@needs_permissions
@pytest.mark.parametrize("refused", ["file", "folder"])
def test_the_python_version_still_decides_on_an_analysis_out_of_reach(
    odd, tmp_path, lock, path_questions, refused
):
    """Unknown where ``Path.exists`` raises; else the file counts as missing.

    A link counts as missing in every version: it is not followed to be asked.
    """
    if refused == "file":
        (tmp_path / "outside").mkdir()
        (tmp_path / "outside" / "a.json").write_text("{}")
        results = odd / FIRST / "analysis" / "analysis_results.json"
        results.symlink_to(tmp_path / "outside" / "a.json")
        lock(tmp_path / "outside")
    else:
        lock(odd / FIRST / "analysis")

    is_unknown = path_questions == "raises" and refused == "folder"
    assert _verdicts(odd) == ("UUU" if is_unknown else "FPU")
    named = "analysis/analysis_results.json" if refused == "file" else "analysis"
    service, _, _ = _look(odd)
    assert service.unread_paths(str(odd)) == [f"{FIRST}/{named}"]


@needs_permissions
def test_an_analysis_that_comes_within_reach_counts_at_the_next_look(
    odd, lock, path_questions
):
    """The list names it without the window, so its status is not kept."""
    folder = odd / FIRST / "analysis"
    (folder / "analysis_results.json").write_bytes(b'{"tester": %s}' % TESTER_FAILED)
    lock(folder)
    service = ResultsService(str(odd.parent))
    (row, _) = service.list_experiments()
    status = "unknown" if path_questions == "raises" else "completed"
    named = [f"{ODD}/{FIRST}/analysis"]
    assert (row["status"], service.unread_paths()) == (status, named)

    lock(folder, 0o700)

    service = ResultsService(str(odd.parent))
    (row, _) = service.list_experiments()
    assert (row["status"], service.unread_paths()) == ("failed", [])


@pytest.mark.parametrize("tester, letter", [(TESTER_PASSED, "P"), (TESTER_FAILED, "F")])
def test_the_verdict_behind_a_byte_order_mark_counts(odd, tester, letter):
    """The one that moves: the mark made the file one that was cut short."""
    results = odd / FIRST / "analysis" / "analysis_results.json"
    results.write_bytes(b'\xef\xbb\xbf{"tester": %s}' % tester)

    assert _verdicts(odd) == letter * 3


@needs_permissions
@pytest.mark.parametrize("with_tests", [True, False])
def test_a_repaired_experiment_log_counts_at_the_next_look(
    odd, lock, readings, with_tests
):
    """Its fast-fail lines fail a run whose tests passed, or that has none."""
    if not with_tests:
        shutil.rmtree(odd / FIRST)
        shutil.rmtree(odd / LAST)
    log = odd / "experiment.log"
    log.write_text("Fast-fail terminating\n")
    lock(log)
    status = "completed" if with_tests else "unknown"
    for _ in range(3):
        service = ResultsService(str(odd.parent))
        (row, _) = service.list_experiments()
        assert (row["status"], service.unread_paths()) == (
            status,
            [f"{ODD}/experiment.log"],
        )
    assert readings == [ODD]

    log.chmod(0o600)

    service = ResultsService(str(odd.parent))
    (row, _) = service.list_experiments()
    assert (row["status"], service.unread_paths()) == ("failed", [])


@pytest.mark.parametrize("with_tests", [True, False])
def test_a_byte_that_is_no_text_costs_nothing_of_the_experiment_log(odd, with_tests):
    """A program may write one into the log, whose fast-fail lines still count."""
    if not with_tests:
        shutil.rmtree(odd / FIRST)
        shutil.rmtree(odd / LAST)
    (odd / "experiment.log").write_bytes(b"caf\xe9\nFast-fail terminating\n")

    service = ResultsService(str(odd.parent))
    (row, _) = service.list_experiments()

    assert (row["status"], service.unread_paths()) == ("failed", [])


def test_a_collection_that_raises_does_not_bring_back_an_older_summary(
    odd, monkeypatch
):
    health = odd / FIRST / "analysis" / "service_health.json"
    health.write_text("null")
    service, _, _ = _look(odd)
    assert service.get_experiment_summary(str(odd))
    module = importlib.import_module("panther.core.reporting.status_collector")

    def fail(self, *args):
        raise RuntimeError("broken")

    monkeypatch.setattr(module.StatusCollector, "_determine_experiment_status", fail)
    health.write_text("[5]")

    assert [service.get_experiment_summary(str(odd)) for _ in range(2)] == [None] * 2
    assert service.unread_paths(str(odd)) == [f"{FIRST}/analysis/service_health.json"]


@needs_permissions
@pytest.mark.parametrize("mode", [0o000, 0o300, 0o400])
def test_a_locked_folder_below_the_logs_is_named_until_it_is_unlocked(
    odd, lock, readings, mode
):
    (odd / FIRST / "test.log").write_text("nothing to go by\n")
    server = odd / FIRST / "logs" / "server"
    (server / "s.err.log").write_text("broke\n")
    lock(server, mode)
    for _ in range(3):
        service = ResultsService(str(odd.parent))
        (row, _) = service.list_experiments()
        assert (row["status"], service.unread_paths()) == (
            "unknown",
            [f"{ODD}/{FIRST}/logs/server"],
        )
    assert readings == [ODD]

    server.chmod(0o700)

    assert _statuses(odd)[ODD] == "failed"


@needs_permissions
def test_an_error_file_in_a_locked_folder_is_named(odd, tmp_path, lock):
    (odd / FIRST / "test.log").write_text("nothing to go by\n")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "s.err.log").write_text("broke\n")
    error_file = odd / FIRST / "logs" / "server" / "s.err.log"
    error_file.symlink_to(tmp_path / "outside" / "s.err.log")
    lock(tmp_path / "outside")

    service = ResultsService(str(odd.parent))
    (row, _) = service.list_experiments()

    named = [f"{ODD}/{FIRST}/logs/server/s.err.log"]
    assert (row["status"], service.unread_paths()) == ("unknown", named)


@needs_permissions
@pytest.mark.parametrize("name", ["a", "z"])
def test_a_link_among_the_logs_into_a_locked_folder_is_named(
    odd, tmp_path, lock, readings, name
):
    """It can hide the error file: a search can end at it."""
    (odd / FIRST / "test.log").write_text("nothing to go by\n")
    (odd / FIRST / "logs" / "server" / "s.err.log").write_text("broke\n")
    (tmp_path / "outside" / "inner").mkdir(parents=True)
    (odd / FIRST / "logs" / name).symlink_to(tmp_path / "outside" / "inner")
    lock(tmp_path / "outside")
    for _ in range(2):
        service = ResultsService(str(odd.parent))
        service.list_experiments()
        assert service.unread_paths() == [f"{ODD}/{FIRST}/logs/{name}"]
    assert readings == [ODD]

    (tmp_path / "outside").chmod(0o700)

    assert _statuses(odd)[ODD] == "failed"


@pytest.mark.parametrize(
    "analysis, status",
    [
        ('{"t": {"results": null}}', "unknown"),
        ('{"t": {"results": [1]}}', "unknown"),
        ("[]", "unknown"),
        ('{"t": {"results": {"passed": true}}}', "failed"),
        ('{"t": 5}', "failed"),
        ("{", "failed"),
    ],
)
def test_the_run_stays_as_it_was_beside_a_log_that_speaks_of_fast_fail(
    odd, analysis, status
):
    """A test whose analysis gives its result up says nothing on fast-fail."""
    (odd / FIRST / "test.log").write_text("Fast-fail terminating\n")
    results = odd / FIRST / "analysis" / "analysis_results.json"
    results.write_text(analysis)

    summary = StatusCollector(odd).collect_experiment_summary()

    assert summary.status.value == status
    assert summary.fast_fail.triggered == (status == "failed")


def test_an_empty_error_file_fails_no_test(odd):
    (odd / FIRST / "test.log").write_text("nothing to go by\n")
    (odd / FIRST / "logs" / "server" / "s.err.log").write_text("")
    assert _statuses(odd)[ODD] == "unknown"


def test_a_health_entry_too_deep_to_copy_leaves_the_others(odd):
    deep = _entry_too_deep_to_copy()
    entries = json.dumps(HEALTH)[1:-1]
    health = odd / FIRST / "analysis" / "service_health.json"
    health.write_text(f"[{deep}, {entries}]")

    service, detail, _ = _look(odd)

    assert detail["status"] == "completed"
    names = [s["service_name"] for s in service.get_service_health(str(odd))]
    assert names == ["server"]
    assert service.unread_paths(str(odd)) == [f"{FIRST}/analysis/service_health.json"]


@pytest.mark.parametrize(
    "content",
    [pytest.param(None, marks=needs_permissions), "a: [", "[1]", "a: \x01"],
    ids=["locked", "cut-short", "a-list", "a-control-character"],
)
def test_an_unusable_configuration_is_named_until_it_is_repaired(odd, lock, content):
    config = odd / "experiment_config.yaml"
    config.write_text(content or "fast_fail: {enabled: true}\n")
    if content is None:
        lock(config)
    service = ResultsService(str(odd.parent))
    service.list_experiments()
    assert service.unread_paths() == [f"{ODD}/experiment_config.yaml"]
    assert not service.get_experiment_summary(str(odd))["fast_fail"]["enabled"]

    config.chmod(0o600)
    config.write_text("fast_fail: {enabled: true}\n")

    assert service.get_experiment_summary(str(odd))["fast_fail"]["enabled"]
    assert service.unread_paths() == []


@pytest.mark.parametrize("look", ["list", "detail"])
def test_a_run_that_gets_its_summary_loses_the_names_of_its_logs_reading(odd, look):
    health = odd / FIRST / "analysis" / "service_health.json"
    health.write_text("null")
    service = ResultsService(str(odd.parent))
    service.list_experiments()
    assert service.unread_paths() == [f"{ODD}/{FIRST}/analysis/service_health.json"]

    (odd / "experiment_summary.json").write_text('{"status": "completed"}')
    if look == "list":
        service.list_experiments()
    else:
        service.get_experiment_detail(ODD)

    assert service.unread_paths() == []
    # The Summary tab still collects from the logs, and names the file again,
    # also when it shows the summary it holds.
    for _ in range(2):
        assert service.get_service_health(str(odd)) == []
        named = [f"{ODD}/{FIRST}/analysis/service_health.json"]
        assert service.unread_paths() == named
        service.list_experiments()
        assert service.unread_paths() == []
    health.write_text(json.dumps(HEALTH))
    assert len(service.get_service_health(str(odd))) == 1


# ---------------------------------------------------------------------------
# Odd values in the browser
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, status, text",
    [
        (None, "Unknown", ""),
        (5, "Unknown", "5"),
        (["x"], "Unknown", "['x']"),
        (10**30, "Unknown", str(10**30)),
        ("a\ud800b", "A?b", "a?b"),
        ("failed", "Failed", "failed"),
    ],
    ids=["null", "a-number", "a-list", "beyond-64-bits", "half-a-pair", "text"],
)
def test_a_health_card_shows_any_value_as_text(render_client, value, status, text):
    from nicegui import ui

    module = importlib.import_module(
        "panther.webapp.components.display.service_health_card"
    )
    keys = ["service_name", "service_type", "status", "exit_code", "error_summary"]

    with render_client("/results-health-card") as client:
        module.service_health_card({**dict.fromkeys(keys, value), "test_name": value})

        assert _shown(client, ui.badge)[0].text == status
        assert _labels(client)[:2] == [text, f"Type: {text}"]
        assert _sendable(client)


@pytest.mark.parametrize("summary", ["a\ud800b", 10**30, {"a": 1}, ["x"]])
def test_an_analysis_summary_of_any_type_is_shown_as_text(
    odd, results_page, render_client, summary
):
    from panther.webapp.services.results.test_data_mixin import shown_text

    results = {"results": {"passed": True, "analysis_summary": summary}}
    (odd / FIRST / "analysis" / "odd.json").write_text(json.dumps(results))

    with render_client("/results-analysis-summary") as client:
        results_page.content()
        _click(_table_with(client, "date"), ODD)
        _click(_table_with(client, "services"), FIRST)

        assert shown_text(summary) in _labels(client)
        assert _sendable(client)


def test_an_analysis_file_too_deep_to_show_leaves_the_others(
    results_page, render_client, monkeypatch
):
    """Newer Python versions read JSON that is nested deeper than they write it."""
    from nicegui import ui

    deep = []
    for _ in range(5000):
        deep = [deep]
    results = {"a_deep": deep, "b_sound": {"results": {"passed": True}}}
    monkeypatch.setattr(
        results_page.ResultsService, "get_analysis_results", lambda *_: results
    )

    with render_client("/results-deep-analysis") as client:
        results_page.content()
        _click(_table_with(client, "date"), ODD)
        _click(_table_with(client, "services"), FIRST)

        titles = [e.text for e in _shown(client, ui.expansion)]
        assert {"A Deep", "B Sound"} <= set(titles)
        assert "Passed" in [b.text for b in _shown(client, ui.badge)]


# ---------------------------------------------------------------------------
# Statuses, the marker and the texts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status, group",
    [
        ("FAILED", "failed"),
        ("Completed", "completed"),
        ("passed", "completed"),
        ("stopped", "interrupted"),
        ("Timeout", "timeout"),
        ("no such status", "unknown"),
    ],
)
def test_the_cards_and_the_filter_go_by_the_statuss_group(
    odd, results_page, render_client, status, group
):
    from nicegui import ui

    (odd / "experiment_summary.json").write_text(json.dumps({"status": status}))

    with render_client("/results-status-group") as client:
        results_page.content()
        table = _table_with(client, "date")
        labels = _labels(client)
        counts = [int(labels[labels.index(n) + 1]) for n in ["Completed", "Failed"]]
        assert counts == [1 + (group == "completed"), int(group == "failed")]

        (status_filter,) = _shown(client, ui.select)
        for option in ["completed", "failed", "interrupted", "timeout", "unknown"]:
            status_filter.value = option
            assert (ODD in [r["name"] for r in table.rows]) == (option == group)


def test_a_running_status_is_in_none_of_the_filters_groups(render_client):
    module = importlib.import_module("panther.webapp.components.status.status_badge")

    groups = {module.status_group(s) for s in ["running", "In_Progress"]}

    assert groups == {"running"}


def test_the_tests_table_has_the_colours_of_the_badge(odd, results_page, render_client):
    statuses = {"interrupted": "orange", "timeout": "deep-orange", "FAILED": "red"}
    tests = [{"name": status, "status": status} for status in statuses]
    (odd / "experiment_summary.json").write_text(
        json.dumps({"tests": {"results": tests}})
    )

    with render_client("/results-test-colours") as client:
        results_page.content()
        _click(_table_with(client, "date"), ODD)
        table = _table_with(client, "services")

        assert {r["status"]: r["status_color"] for r in table.rows} == statuses
        template = table.slots["body-cell-status"].template
        assert ':color="props.row.status_color"' in template


@pytest.mark.parametrize(
    "name, is_folder, status",
    [
        ("FAILED", False, "failed"),
        ("FAILED", True, "completed"),
        ("failed", False, "completed"),
        ("failed", True, "completed"),
    ],
    ids=["file", "folder", "small-letters", "folder-in-small-letters"],
)
def test_only_a_file_named_failed_in_capitals_is_the_marker(
    odd, name, is_folder, status
):
    """A disk that ignores case, as a Mac's does, finds the others by it too."""
    run = odd.parent / SOUND
    if is_folder:
        (run / name).mkdir()
    else:
        (run / name).touch()

    assert _statuses(run)[SOUND] == status
    assert _look(run)[1]["status"] == status


@pytest.fixture
def warnings():
    """Return the warnings of the results service and the collector, as text."""
    messages = []
    handler = logging.Handler(logging.WARNING)
    handler.emit = lambda record: messages.append(record.getMessage())
    loggers = [
        logging.getLogger(name)
        for name in [
            ResultsService.__module__,
            "panther.core.reporting.status_collector",
        ]
    ]
    for logger in loggers:
        logger.addHandler(handler)
    yield messages
    for logger in loggers:
        logger.removeHandler(handler)


@needs_permissions
def test_an_unreadable_log_is_tried_and_warned_about_once(odd, warnings, monkeypatch):
    from panther.core.utils.file_utils import FileUtils

    log = odd.parent / SOUND / "experiment.log"
    log.write_text("x\n")
    log.chmod(0)
    (log.parent / "other.log").write_text("other\n")
    read, tried = FileUtils.read_text_bounded, []

    def count(path, *args, **kwargs):
        tried.append(Path(path).name)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(FileUtils, "read_text_bounded", count)
    service = ResultsService(str(odd.parent))

    assert service.read_log_lines(str(log.parent)) == ["other"]
    assert tried == ["experiment.log", "other.log"]
    # The window reads the log again for its Logs tab.
    assert service.read_log_lines(str(log.parent)) == ["other"]
    assert [str(log) in text for text in warnings] == [True]
    assert service.unread_paths(str(log.parent)) == ["experiment.log"]


def _lock_log(run, lock):
    (run / "experiment.log").write_text("x\n")
    lock(run / "experiment.log")


def _damage_config(run, lock):
    (run / "experiment_config.yaml").write_text("[1]")


def _damage_metrics(run, lock):
    (run / "metrics.json").write_text('{"memory": 5}')


def _lock_listing(run, lock):
    lock(run, 0o300)


def _damage_test_log(run, lock):
    (run / FIRST / "test.log").write_text("2026-99-99 10:00:00\n")


@needs_permissions
@pytest.mark.parametrize(
    "damage, texts",
    [
        (
            _lock_log,
            [
                "Failed to parse experiment.log of {}: ",
                "Failed to extract fast-fail info of {}: ",
            ],
        ),
        (_damage_config, ["Failed to parse config YAML of {} for fast-fail: "]),
        (_damage_metrics, ["Failed to extract resource usage of {}: "]),
        (
            _lock_listing,
            [
                "Error scanning experiment dir {}: ",
                "Error scanning {} for service health: ",
            ],
        ),
        (
            _damage_test_log,
            [f"Failed to extract test result for '{FIRST}' of {{}}: "],
        ),
    ],
    ids=["log", "config", "metrics", "listing", "test-log"],
)
def test_each_warning_of_the_collector_names_the_run(
    odd, lock, warnings, damage, texts
):
    damage(odd, lock)

    ResultsService(str(odd.parent)).get_experiment_summary(str(odd))

    assert len(warnings) == len(texts)
    for warning, text in zip(warnings, texts):
        assert warning.startswith(text.format(ascii(str(odd))))
