"""PANTHER saves and grades a test through no link that its container left.

A container can write in the folders of the run that are mounted in it: the whole
folder of the test under Localhost and Shadow, a service's log folder under Docker
Compose. It can so put a link in the place of a file that PANTHER writes there after
the test, or of a log that the grade and the report are made from. What a link leads
to is neither changed nor read: the file is left out, or counts as missing, and one
WARNING names the place. A named pipe, whose opening would wait, is refused alike.

Each link leads to a folder that the test made beside the run.
"""

import json
import logging
import os
import shutil
import signal
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from panther.core.events.test import events as test_events
from panther.core.observer.impl.storage_observer import StorageObserver
from panther.core.outputs.service_health_analyzer import ServiceHealthAnalyzer
from panther.core.reporting.status_collector import StatusCollector
from panther.core.test_cases.analysis.output_analyzer import OutputAnalyzer
from panther.plugins.services.testers.tester_interface import ITesterManager

TEST = "0_case"
SECRET = "the host's own text"
RESULT = f"{TEST}_result.yaml"
WRITTEN = [
    RESULT,
    "analysis/analysis_results.json",
    "analysis/svc_results.json",
    "analysis/service_health.json",
]
LOGGERS = [
    "panther.core.outputs.service_health_analyzer",
    "panther.core.reporting.result_serialization",
    "panther.core.reporting.status_collector",
]


@pytest.fixture(autouse=True)
def nothing_waits():
    """Fail a test that waits for the other end of a named pipe."""

    def give_up(*_args):
        pytest.fail("PANTHER waits for a named pipe")

    before = signal.signal(signal.SIGALRM, give_up)
    signal.alarm(5)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, before)


class Warnings(logging.Handler):
    """Keep the messages of the WARNINGs and errors a logger hands it."""

    def __init__(self):
        """Start with no message."""
        super().__init__(logging.WARNING)
        self.messages = []

    def emit(self, record):
        """Keep the record's message."""
        self.messages.append(f"{record.levelname} {record.getMessage()}")


@pytest.fixture
def said():
    """Return the WARNINGs and errors that PANTHER logs, in their order."""
    handler = Warnings()
    loggers = [logging.getLogger(name) for name in LOGGERS]
    for logger in loggers:
        logger.addHandler(handler)
    yield handler
    for logger in loggers:
        logger.removeHandler(handler)


@pytest.fixture
def outside(tmp_path):
    """Return a folder beside the run that nothing may read or change."""
    folder = tmp_path / "outside"
    folder.mkdir()
    return folder


@pytest.fixture
def run_dir(tmp_path):
    """Return the folder of a test whose service left a log in each place."""
    folder = tmp_path / "experiment" / TEST
    logs = folder / "logs" / "svc"
    for phase in ("compile", "runtime"):
        (logs / phase).mkdir(parents=True)
    (logs / "compile" / "stdout.log").write_text("built\n")
    (logs / "runtime" / "stdout.log").write_text("ran\n")
    (logs / "runtime" / "stderr.log").write_text("ERROR: its own\n")
    return folder


def put_link(place, outside, text):
    """Put a link where a container can, to a file outside that holds a text."""
    target = outside / "host.txt"
    target.write_text(text)
    place.parent.mkdir(parents=True, exist_ok=True)
    place.unlink(missing_ok=True)
    place.symlink_to(target)
    return target


def move_out(folder, outside):
    """Move a folder out of the run, and leave a link to it in its place."""
    target = outside / "folder"
    folder.rename(target)
    folder.symlink_to(target)
    return target


def one_warning_names(messages, place):
    """Say whether a WARNING, and nothing else, was logged and names a place."""
    return len(messages) == 1 and messages[0].startswith(f"WARNING {place} is ")


def entrypoint_log(*messages):
    """Return the text of a start script's log, one line per message."""
    return "".join(f"[2026-01-02 03:04:05] {message}\n" for message in messages)


# ---------------------------------------------------------------------------
# What is written after a test
# ---------------------------------------------------------------------------


def analyzer_of(run_dir, said, environments=1):
    """Return the output analyzer of a test with one tester, in some environments."""
    tester = Mock(spec=ITesterManager)
    tester.service_name = "svc"
    tester.analyze_outputs.return_value = {"passed": True, "checks": 3}
    tester.get_output_patterns.return_value = []
    logger = logging.Logger("a-test-case", logging.DEBUG)
    logger.addHandler(said)
    environment = SimpleNamespace(
        services_managers=[tester],
        _get_service_log_directory=lambda name: run_dir / "logs" / name,
    )
    return OutputAnalyzer(
        SimpleNamespace(
            logger=logger,
            emitter_registry=None,
            service_managers=[tester],
            environment_plugin_manager=[environment] * environments,
            test_experiment_dir=run_dir,
            test_name=TEST,
        )
    )


def save_all(run_dir, said):
    """Save the analysis of a tester and the services' health, as a test does."""
    analyzer = analyzer_of(run_dir, said)
    analyzer.run_tester_analysis({})
    return analyzer.run_service_health_analysis()


def written_in(run_dir):
    """Return the written files that are there, a link aside."""
    return [
        name
        for name in WRITTEN
        if (run_dir / name).is_file() and not (run_dir / name).is_symlink()
    ]


@pytest.mark.parametrize("name", WRITTEN)
@pytest.mark.parametrize("target", ["a-file", "nothing"])
def test_a_file_is_not_written_through_a_link(run_dir, outside, said, name, target):
    kept = put_link(run_dir / name, outside, SECRET)
    if target == "nothing":
        kept.unlink()

    save_all(run_dir, said)

    assert [f.read_text() for f in outside.iterdir()] == [SECRET] * kept.exists()
    assert kept.exists() == (target == "a-file")
    assert (run_dir / name).is_symlink()
    assert one_warning_names(said.messages, run_dir / name)
    assert written_in(run_dir) == [n for n in WRITTEN if n != name]


@pytest.mark.parametrize("name", WRITTEN)
def test_a_file_is_not_written_in_a_named_pipe(run_dir, said, name):
    (run_dir / name).parent.mkdir(exist_ok=True)
    os.mkfifo(run_dir / name)

    save_all(run_dir, said)

    assert one_warning_names(said.messages, run_dir / name)
    assert written_in(run_dir) == [n for n in WRITTEN if n != name]


@pytest.mark.parametrize("target", [".", "nothing"])
def test_no_file_is_written_in_a_folder_behind_a_link(run_dir, outside, said, target):
    (run_dir / "analysis").symlink_to(outside / target)

    save_all(run_dir, said)

    assert list(outside.iterdir()) == []
    assert one_warning_names(said.messages, run_dir / "analysis")
    # The test's result file lies beside that folder
    assert written_in(run_dir) == [RESULT]


def test_without_a_link_the_files_hold_what_they_held(run_dir, said):
    (run_dir / RESULT).write_text("an earlier and longer text\n" * 99)

    (health,) = save_all(run_dir, said)

    assert said.messages == []
    results = json.loads((run_dir / WRITTEN[1]).read_text())
    assert results["svc"]["results"] == {"passed": True, "checks": 3}
    for name, content in [
        (WRITTEN[1], results),
        (WRITTEN[2], results["svc"]["results"]),
        (WRITTEN[3], [health.to_dict()]),
    ]:
        assert (run_dir / name).read_text() == json.dumps(content, indent=2)
    assert (run_dir / RESULT).read_text() == yaml.safe_dump(results)


# ---------------------------------------------------------------------------
# What a service's health is made from
# ---------------------------------------------------------------------------

RUNS = "Running command: ./server"
ENDED_7 = "Service 'svc' entrypoint complete with errors (exit code: 7)."
LDD_FAILED = "ERROR: ldd command failed with exit status 1"
# Each log, with a text that changes the service's record
LOGS = [
    ("logs/svc/runtime/stderr.log", f"ERROR: {SECRET}\n"),
    ("logs/svc/runtime/stdout.log", "Segmentation fault, exit code: 139\n"),
    ("logs/svc/test/stderr.log", f"ERROR: {SECRET}\n"),
    ("logs/svc/compile/compilation_status.txt", "compilation failed\n"),
    ("logs/svc/compile/stdout.log", "completed with exit code: 3\n"),
    ("logs/svc/compile/stderr.log", "fatal error\n"),
    (
        "logs/svc/svc_entrypoint.log",
        entrypoint_log(RUNS, "Executing post-run commands...", ENDED_7),
    ),
    (
        "logs/combined.log",
        entrypoint_log("The command of svc ended with exit status 7"),
    ),
]
# What still counts a link: no text is read for these
COUNTED = {
    "log_size_bytes",
    "output_files_found",
    "has_output_artifacts",
    "output_completeness",
}


def record_of(health):
    """Return the record of a service's health, without what still counts a link."""
    return {k: v for k, v in health.to_dict().items() if k not in COUNTED}


def health_of(run_dir, said, environments=1):
    """Return the record of the service's health, as the end of a test makes it."""
    analyzer = analyzer_of(run_dir, said, environments)
    (health,) = analyzer.run_service_health_analysis()
    return record_of(health)


@pytest.mark.parametrize("target", ["outside", "in-the-run"])
@pytest.mark.parametrize(("name", "text"), LOGS, ids=[name for name, _ in LOGS])
def test_a_log_behind_a_link_counts_as_missing(
    run_dir, outside, said, name, text, target
):
    place = run_dir / name
    place.parent.mkdir(exist_ok=True)
    place.unlink(missing_ok=True)
    without = health_of(run_dir, said)
    place.write_text(text)
    assert health_of(run_dir, said) != without, "the text changes the record"
    folder = outside if target == "outside" else run_dir
    put_link(place, folder, text)

    # Each environment of a test looks at the same logs
    assert health_of(run_dir, said, environments=2) == without

    assert one_warning_names(said.messages, place)


@pytest.mark.parametrize("name", [name for name, _ in LOGS])
def test_a_named_pipe_in_a_logs_place_counts_as_missing(run_dir, said, name):
    place = run_dir / name
    place.parent.mkdir(exist_ok=True)
    place.unlink(missing_ok=True)
    without = health_of(run_dir, said)
    os.mkfifo(place)

    assert health_of(run_dir, said) == without
    assert one_warning_names(said.messages, place)


def test_the_shared_log_grades_a_service_whose_own_is_a_link(run_dir, outside, said):
    (run_dir / "logs/combined.log").write_text(dict(LOGS)["logs/combined.log"])
    place = run_dir / "logs/svc/svc_entrypoint.log"
    put_link(place, outside, entrypoint_log(RUNS))

    assert health_of(run_dir, said)["exit_code"] == 7
    assert one_warning_names(said.messages, place)


def test_the_error_of_ldd_is_not_read_through_a_link(run_dir, outside, said):
    log = run_dir / "logs" / "svc" / "svc_entrypoint.log"
    log.write_text(entrypoint_log("Current working directory: /app", LDD_FAILED))
    place = run_dir / "logs" / "svc" / "runtime" / "ldd_error.log"
    place.write_text(f"{SECRET}\n")
    assert SECRET in health_of(run_dir, said)["not_run_reason"]
    put_link(place, outside, f"{SECRET}\n")

    reason = health_of(run_dir, said)["not_run_reason"]

    assert reason == LDD_FAILED.removeprefix("ERROR: ")
    assert one_warning_names(said.messages, place)


@pytest.mark.parametrize("phase", ["compile", "runtime"])
def test_a_phase_folder_behind_a_link_counts_as_missing(run_dir, outside, said, phase):
    folder = run_dir / "logs" / "svc" / phase
    (folder / "stderr.log").write_text(f"fatal error: {SECRET}\n")
    (folder / "cmd-1-status.txt").write_text("0")
    target = move_out(folder, outside)

    behind = health_of(run_dir, said)

    assert behind["phases_completed"][phase] is False
    assert one_warning_names(said.messages, folder)
    folder.unlink()
    assert behind == health_of(run_dir, said)
    assert sorted(f.name for f in target.iterdir())[-1] == "stdout.log"


@pytest.mark.parametrize("name", ["logs", "logs/svc"])
def test_a_log_folder_behind_a_link_counts_as_missing(run_dir, outside, said, name):
    move_out(run_dir / name, outside)

    (health,) = save_all(run_dir, said)

    assert one_warning_names(said.messages, run_dir / name)
    assert (health.status, health.log_size_bytes) == ("unknown", 0)
    assert health.phases_completed == {}
    (run_dir / name).unlink()
    assert health == save_all(run_dir, said)[0]


def test_the_saved_health_holds_no_text_from_behind_a_link(run_dir, outside, said):
    place = run_dir / "logs" / "svc" / "runtime" / "stderr.log"
    put_link(place, outside, f"ERROR: {SECRET}\n")

    save_all(run_dir, said)

    (entry,) = json.loads((run_dir / "analysis" / "service_health.json").read_text())
    assert (entry["status"], entry["stderr_errors"]) == ("healthy", [])
    assert SECRET not in json.dumps(entry)
    assert one_warning_names(said.messages, place)


@pytest.mark.parametrize("given", ["none", "another-folder"])
def test_without_the_runs_folder_the_one_above_the_logs_is_trusted(
    run_dir, outside, said, given
):
    options = {} if given == "none" else {"run_dir": outside}
    place = run_dir / "logs" / "svc" / "runtime" / "stderr.log"
    put_link(place, outside, f"ERROR: {SECRET}\n")

    health = ServiceHealthAnalyzer().analyze_service(
        "svc", "iut", run_dir / "logs" / "svc", **options
    )

    assert (health.stderr_errors, health.phases_completed["runtime"]) == ([], True)
    assert one_warning_names(said.messages, place)


def test_the_folder_trusted_without_the_runs_is_no_higher(run_dir, outside, said):
    """A caller that names no run may keep the logs' folder behind a link."""
    move_out(run_dir / "logs", outside)

    health = ServiceHealthAnalyzer().analyze_service(
        "svc", "iut", run_dir / "logs" / "svc"
    )

    assert health.stderr_errors == ["ERROR: its own"]
    assert said.messages == []


def test_a_plain_file_in_a_phase_folders_place_leaves_the_phase_incomplete(
    run_dir, said
):
    shutil.rmtree(run_dir / "logs/svc/runtime")
    without = health_of(run_dir, said)
    (run_dir / "logs/svc/runtime").write_text("no folder\n")

    assert health_of(run_dir, said) == without
    assert without["phases_completed"]["runtime"] is False
    assert said.messages == []


def test_a_start_scripts_log_is_utf_8_whatever_the_locale(run_dir, said, monkeypatch):
    def open_elsewhere(*args, encoding=None, **options):
        return open(*args, encoding=encoding or "ascii", **options)

    module = "panther.core.outputs.service_health_analyzer.open"
    monkeypatch.setattr(module, open_elsewhere, raising=False)
    log = run_dir / "logs/svc/svc_entrypoint.log"
    log.write_text(
        entrypoint_log("ERROR: No serveur \u00e9tabli", "ERROR: Command not run: x"),
        encoding="utf-8",
    )

    assert health_of(run_dir, said)["not_run_reason"] == "No serveur \u00e9tabli"


def test_a_link_that_is_no_log_and_one_above_the_run_change_nothing(
    run_dir, tmp_path, said
):
    before = health_of(run_dir, said)
    (run_dir / "logs/svc/runtime/latest.log").symlink_to("stdout.log")
    (tmp_path / "linked").symlink_to(tmp_path / "experiment")

    assert health_of(tmp_path / "linked" / TEST, said) == before
    assert said.messages == []


# ---------------------------------------------------------------------------
# What a run's summary is made from
# ---------------------------------------------------------------------------

LOG = "2026-01-02 03:04:05 - INFO - Starting Test: case\n"
HEALTH = [{"service_name": SECRET, "service_type": "iut", "status": "failed"}]
FAILED = {
    "event_type": "test.failed",
    "timestamp": "2026-01-02T03:04:05",
    "error_message": SECRET,
}
SUMMARISED = [
    ("test.log", LOG + f"2026-01-02 03:09:05 - ERROR - {SECRET}\n"),
    ("error_events.jsonl", json.dumps(FAILED) + "\n"),
    ("test_results.jsonl", json.dumps({"event_type": "test.completed"}) + "\n"),
    ("analysis/analysis_results.json", '{"svc": {"results": {"passed": false}}}'),
    ("analysis/service_health.json", json.dumps(HEALTH)),
    ("logs/svc/metrics.json", '{"memory": {"peak_mb": 77}}'),
]


def summary_of(collector):
    """Return a run's summary, without the size of its logs, which is not read."""
    summary = collector.collect_experiment_summary().to_dict()
    summary["resources"].pop("total_log_size_mb")
    return summary


@pytest.fixture
def summarised(run_dir):
    """Return the folder of a test that has a log and an analysis folder."""
    (run_dir / "test.log").write_text(LOG)
    (run_dir / "analysis").mkdir()
    return run_dir


@pytest.mark.parametrize("kind", ["link", "link-to-nothing", "pipe"])
@pytest.mark.parametrize(
    ("name", "text"), SUMMARISED, ids=[name for name, _ in SUMMARISED]
)
def test_the_summary_counts_a_file_behind_a_link_as_missing(
    summarised, outside, said, name, text, kind
):
    place = summarised / name
    place.unlink(missing_ok=True)
    without = summary_of(StatusCollector(summarised.parent))
    place.write_text(text)
    assert summary_of(StatusCollector(summarised.parent)) != without
    if kind == "pipe":
        place.unlink()
        os.mkfifo(place)
    else:
        target = put_link(place, outside, text)
        if kind == "link-to-nothing":
            target.unlink()

    # A run's end collects twice, for the log's line and for the report
    collector = StatusCollector(summarised.parent)
    assert [summary_of(collector) for _ in range(2)] == [without] * 2

    assert one_warning_names(said.messages, place)
    # The web pages name it among what could not be read, a metrics file aside
    assert (place in collector.paths.unread) == (place.name != "metrics.json")


@pytest.mark.parametrize("there", [True, False], ids=["a-folder", "nothing"])
def test_the_summary_reads_no_analysis_folder_behind_a_link(
    summarised, outside, said, there
):
    (summarised / "analysis/analysis_results.json").write_text(SUMMARISED[3][1])
    (summarised / "analysis/service_health.json").write_text(SUMMARISED[4][1])
    target = move_out(summarised / "analysis", outside)
    if not there:
        shutil.rmtree(target)

    behind = summary_of(StatusCollector(summarised.parent))

    assert one_warning_names(said.messages, summarised / "analysis")
    (summarised / "analysis").unlink()
    assert behind == summary_of(StatusCollector(summarised.parent))


def test_one_warning_counts_the_metrics_files_behind_links(
    summarised, outside, said, monkeypatch
):
    """A container chooses how many it leaves."""
    rglob = Path.rglob
    monkeypatch.setattr(Path, "rglob", lambda *asked: sorted(rglob(*asked)))
    text = SUMMARISED[-1][1]
    for number in (2, 0, 1):
        put_link(summarised / f"logs/svc/metrics{number}.json", outside, text)
    # Its shape ends the search for figures
    (summarised / "logs/svc/metrics_odd.json").write_text("5")
    collector = StatusCollector(summarised.parent)

    for _ in range(2):
        assert summary_of(collector)["resources"]["peak_memory_mb"] is None

    named = [m for m in said.messages if "is a link" in m]
    place = summarised / "logs/svc/metrics0.json"
    assert one_warning_names(named, place)
    assert "(and 2 more metrics files)" in named[0]


def test_a_metrics_file_is_not_read_through_a_folder_swapped_after_the_search(
    summarised, outside, said, monkeypatch
):
    folder = summarised / "logs/svc"
    (folder / "metrics.json").write_text(SUMMARISED[-1][1])
    rglob = Path.rglob

    def search_and_swap(path, pattern):
        found = list(rglob(path, pattern))
        if pattern == "metrics*.json" and not folder.is_symlink():
            move_out(folder, outside)
        return found

    monkeypatch.setattr(Path, "rglob", search_and_swap)

    summary = summary_of(StatusCollector(summarised.parent))

    assert folder.is_symlink()
    assert summary["resources"]["peak_memory_mb"] is None
    assert one_warning_names(said.messages, folder)


def test_a_test_folder_that_is_a_link_is_still_summarised(summarised, outside, said):
    """No container can put it there: the experiment's folder is not mounted."""
    for name, text in SUMMARISED[:-1]:
        (summarised / name).write_text(text)
    before = summary_of(StatusCollector(summarised.parent))
    assert before["tests"]["results"][0]["error_message"]
    move_out(summarised, outside)

    assert summary_of(StatusCollector(summarised.parent)) == before
    assert said.messages == []


# ---------------------------------------------------------------------------
# What the storage observer reads back from a test's folder
# ---------------------------------------------------------------------------


@pytest.fixture
def stored(run_dir):
    """Return the storage observer of a test, whose events are written."""
    observer = StorageObserver(storage_path=str(run_dir))
    observer.on_event(test_events.TestFailedEvent("tid", "case", "broke"))
    observer.flush_all()
    assert observer.query_events()
    yield observer
    observer.close()


def named_by(observer, name):
    """Return the lines of the observer's log that name a link in a place."""
    log = (observer.storage_path / "storage_observer.log").read_text()
    return [x for x in log.splitlines() if f"{observer.storage_path / name} is a" in x]


def warnings_of(observer):
    """Return the WARNINGs and errors of the observer's log."""
    log = (observer.storage_path / "storage_observer.log").read_text()
    return [x for x in log.splitlines() if "WARNING" in x or "ERROR" in x]


def test_the_stored_events_are_not_read_through_a_link(stored, outside):
    line = json.dumps({"type": SECRET}) + "\n"
    put_link(stored.storage_path / "events.jsonl", outside, line)

    assert [stored.query_events() for _ in range(2)] == [[], []]
    # The statistics of a flush and the backup read that file too
    stored.flush_all()
    assert stored.backup_data()

    (warning,) = named_by(stored, "events.jsonl")
    assert "WARNING" in warning


@pytest.mark.parametrize("compressed", [False, True])
def test_a_backup_leaves_out_a_file_behind_a_link(stored, outside, compressed):
    stored.enable_compression = compressed
    whole = stored.storage_path / "error_events.jsonl"
    os.utime(whole, (1_700_000_000, 1_700_000_000))
    put_link(stored.storage_path / "events.jsonl", outside, SECRET)

    assert stored.backup_data()

    (backup,) = stored.storage_path.glob("backup_*")
    if compressed:
        with tarfile.open(backup) as archive:
            archive.extractall(outside)
        backup = outside / backup.name.removesuffix(".tar.gz")
    names = {path.name for path in backup.iterdir()}
    assert "events.jsonl" not in names
    assert {"error_events.jsonl", "storage_statistics.json"} <= names
    assert (backup / whole.name).read_bytes() == whole.read_bytes()
    assert (backup / whole.name).stat().st_mtime == 1_700_000_000
    assert len(named_by(stored, "events.jsonl")) == 1


def put(kind, place, outside):
    """Put something else than the file it was in a stored file's place."""
    if kind.startswith("link"):
        target = put_link(place, outside, SECRET)
        if kind != "link-to-a-file":
            target.unlink()
        if kind == "link-to-a-folder":
            target.mkdir()
        return
    place.unlink()
    if kind == "pipe":
        os.mkfifo(place)
    elif kind == "folder":
        place.mkdir()


PUT = {
    "link-to-a-file": "is a link",
    "link-to-nothing": "is a link",
    "link-to-a-folder": "is a link",
    "pipe": "is not a plain file",
    "folder": "is a folder",
    "nothing": "is missing",
}


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("kind", PUT)
def test_a_backup_names_each_written_file_that_it_leaves_out(
    stored, outside, kind, compressed
):
    stored.enable_compression = compressed
    place = stored.storage_path / "error_events.jsonl"
    put(kind, place, outside)

    assert stored.backup_data()

    (backup,) = stored.storage_path.glob("backup_*")
    if compressed:
        with tarfile.open(backup) as archive:
            names = {name.split("/")[1] for name in archive.getnames()}
    else:
        names = {path.name for path in backup.iterdir()}
    assert {"events.jsonl", "storage_statistics.json"} <= names
    assert place.name not in names
    (line,) = warnings_of(stored)
    assert f"{place} {PUT[kind]}: " in line


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("kind", PUT)
def test_no_backup_is_left_when_no_file_can_be_stored(
    stored, outside, kind, compressed
):
    stored.enable_compression = compressed
    written = sorted(stored._written_files)
    for place in written:
        put(kind, place, outside)
        shutil.rmtree(outside)
        outside.mkdir()
    before = set(stored.storage_path.iterdir())

    assert stored.backup_data() is False

    assert set(stored.storage_path.iterdir()) == before
    assert stored.storage_stats["last_backup"] is None
    assert len(warnings_of(stored)) == len(written)
    # The time between two backups has not begun
    if kind != "nothing":
        written[0].rmdir() if kind == "folder" else written[0].unlink()
    written[0].write_text("again\n")
    assert stored.backup_data()


def test_a_backup_folder_that_was_there_stays(stored, outside, tmp_path):
    for place in stored._written_files:
        place.unlink()
    (tmp_path / "kept").mkdir()

    assert stored.backup_data(str(tmp_path / "kept")) is False

    assert (tmp_path / "kept").is_dir()


@pytest.mark.parametrize("then", ["a-link", "nothing"])
def test_a_backup_keeps_the_times_of_the_file_that_it_read(
    stored, outside, monkeypatch, then
):
    """Whatever a container puts in the file's place while it is copied."""
    place = stored.storage_path / "error_events.jsonl"
    text = place.read_text()
    place.chmod(0o640)
    os.utime(place, (1_700_000_000, 1_700_000_000))
    copyfileobj = shutil.copyfileobj

    def copy_and_swap(source, target, *args):
        copyfileobj(source, target, *args)
        if target.name.endswith(f"/{place.name}"):
            put_link(place, outside, SECRET).chmod(0o600)
            if then == "nothing":
                place.unlink()

    monkeypatch.setattr(shutil, "copyfileobj", copy_and_swap)

    assert stored.backup_data()

    (backup,) = stored.storage_path.glob("backup_*")
    copy = backup / place.name
    assert copy.read_text() == text
    assert (copy.stat().st_mtime, copy.stat().st_mode & 0o777) == (1.7e9, 0o640)
    assert (backup / "storage_statistics.json").exists()


@pytest.mark.parametrize("export_format", ["json", "csv", "xml"])
def test_an_export_leaves_out_a_category_behind_a_link(
    stored, tmp_path, outside, export_format
):
    line = json.dumps({"type": SECRET, "event_type": SECRET}) + "\n"
    put_link(stored.storage_path / "error_events.jsonl", outside, line)
    export = tmp_path / "export"

    assert stored.export_data(str(export), export_format)

    assert SECRET not in export.read_text()
    assert len(named_by(stored, "error_events.jsonl")) == 1


def test_an_export_fails_when_a_link_takes_the_statistics_place(
    stored, tmp_path, outside, monkeypatch
):
    """The flush before the export writes that file anew, so only a swap does it."""
    place = stored.storage_path / "storage_statistics.json"
    put_link(place, outside, json.dumps(SECRET))
    monkeypatch.setattr(stored, "flush_all", lambda: None)

    assert not stored.export_data(str(tmp_path / "export"))

    assert not Path(tmp_path / "export").exists()
    (line,) = named_by(stored, place.name)
    assert f"Failed to export data: {place} is a link" in line
    assert "which the copy" not in line


def test_without_a_link_the_stored_files_are_read_back(stored, tmp_path):
    assert stored.export_data(str(tmp_path / "export"))
    assert stored.backup_data()

    exported = json.loads((tmp_path / "export").read_text())
    statistics = stored.storage_path / "storage_statistics.json"
    assert exported["metadata"]["statistics"] == json.loads(statistics.read_text())
    assert exported["events"]["error_events"][0]["error_message"] == "broke"
    # A category without a file has no entry, as before
    assert "network_events" not in exported["events"]
    # A category that was never written is not named
    assert warnings_of(stored) == []
    (backup,) = stored.storage_path.glob("backup_*")
    for copy in backup.iterdir():
        assert copy.read_bytes() == (stored.storage_path / copy.name).read_bytes()
    shutil.rmtree(backup)
