"""A test's detail survives a damaged file, a line that is no event and an odd value.

A test's detail opens although one of its files cannot be read: that file is left
out, and so is an analysis file that cannot be decoded or is nested too deeply to
parse, which a debug line names. The host's own encoding decides what can be
decoded. In the event logs, a line can be valid JSON and still be no event, such
as a number or a list. In a test's ``events.jsonl`` it is skipped and counted with
the malformed lines; in ``experiment_events.log``, which also holds plain text, it
is shown as a plain-text line. Only a newline or a carriage return ends a line,
and a byte-order mark before the first one is no part of it.

A test's name, status, duration and error message come from the experiment's
summary file, which can be edited by hand. A name that is too long or that leads
out of the experiment's folder is listed without files, and opens none. A
status that is not text reads ``unknown``, a duration that is not a number is left
out, and an error message that is not text is shown as text. The page shows the
whole message, on its own lines, whatever markup it holds.
"""

import json
import logging
import os
from pathlib import Path

import pytest

from panther.core.utils.file_utils import FileUtils
from panther.webapp.services.results import ResultsService

TEST = "quic_handshake"
# An event with both spellings of its type and id: the long ones win.
EVENT = {
    "event_type": "test.started",
    "type": "started",
    "event_id": "e1",
    "id": "1",
    "timestamp": "2026-01-15T10:00:00",
}
# An event written with the short field names, and the names the readers add to it.
SHORT = {"type": "test.completed", "id": "e2", "timestamp": "2026-01-15T10:00:10"}
SHORT_READ = {**SHORT, "event_type": "test.completed", "event_id": "e2"}
# Python 3.10, 3.11 and 3.13 raise RecursionError at this depth.
DEEP = "[" * 100_000 + "]" * 100_000

each_line_that_is_no_event = pytest.mark.parametrize(
    "line",
    # Python refuses to parse an integer of 5000 digits, unless told otherwise.
    ["5", "[1]", '"type"', "null", "9" * 5000, DEEP],
    ids=[
        "a-number",
        "a-list",
        "a-string",
        "null",
        "a-very-long-number",
        "nested-too-deeply",
    ],
)


@pytest.fixture
def reader_log(caplog):
    """Capture the test readers' own log records, whatever propagates."""
    reader_logger = logging.getLogger(ResultsService.get_test_events.__module__)
    caplog.set_level(logging.DEBUG, logger=reader_logger.name)
    reader_logger.addHandler(caplog.handler)
    yield caplog
    reader_logger.removeHandler(caplog.handler)


def _messages(caplog, level):
    """Return each record's text once; a propagated record is captured twice."""
    records = {id(record): record for record in caplog.records}
    return [r.getMessage() for r in records.values() if r.levelno == level]


@pytest.fixture
def latin_1_file(tmp_path):
    """Return an analysis file written in Latin-1, beside a good one."""
    analysis = tmp_path / TEST / "analysis"
    analysis.mkdir(parents=True)
    (analysis / "good.json").write_text('{"results": {"passed": true}}')
    latin_1 = analysis / "latin-1.json"
    latin_1.write_bytes('{"note": "dépassé"}'.encode("iso-8859-1"))
    return latin_1


def _set_host_encoding(monkeypatch, host):
    """Set what a text read decodes with by default."""
    read_text = Path.read_text

    def read_as_host(self, encoding=None, errors=None):
        return read_text(self, encoding=encoding or host, errors=errors)

    monkeypatch.setattr(Path, "read_text", read_as_host)


def _out_of_memory(*args, **kwargs):
    raise MemoryError


def test_an_analysis_file_that_cannot_be_decoded_is_left_out(
    tmp_path, latin_1_file, reader_log, monkeypatch
):
    _set_host_encoding(monkeypatch, "utf-8")

    detail = ResultsService(str(tmp_path)).get_test_detail(str(tmp_path), TEST)

    assert detail["analysis"] == {"good": {"results": {"passed": True}}}
    assert any(
        str(latin_1_file) in text for text in _messages(reader_log, logging.DEBUG)
    )


def test_an_analysis_file_is_decoded_as_the_host_does(
    tmp_path, latin_1_file, monkeypatch
):
    _set_host_encoding(monkeypatch, "iso-8859-1")

    detail = ResultsService(str(tmp_path)).get_test_detail(str(tmp_path), TEST)

    assert detail["analysis"] == {
        "good": {"results": {"passed": True}},
        "latin-1": {"note": "dépassé"},
    }


def test_an_analysis_file_that_cannot_be_read_is_left_out(
    tmp_path, latin_1_file, reader_log, monkeypatch
):
    read_text = Path.read_text

    def refuse_one(self, *args, **kwargs):
        if self == latin_1_file:
            raise PermissionError(13, "Permission denied", str(self))
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", refuse_one)

    detail = ResultsService(str(tmp_path)).get_test_detail(str(tmp_path), TEST)

    assert detail["analysis"] == {"good": {"results": {"passed": True}}}
    assert any(
        str(latin_1_file) in text for text in _messages(reader_log, logging.DEBUG)
    )


@pytest.mark.usefixtures("latin_1_file")
def test_an_error_that_is_not_the_analysis_files_is_not_hidden(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "read_text", _out_of_memory)

    with pytest.raises(MemoryError):
        ResultsService(str(tmp_path)).get_analysis_results(str(tmp_path), TEST)


def test_an_error_that_is_not_the_event_lines_is_not_hidden(tmp_path, monkeypatch):
    (tmp_path / TEST).mkdir()
    (tmp_path / TEST / "events.jsonl").write_text("{}\n")
    (tmp_path / "experiment_events.log").write_text("{}\n")
    monkeypatch.setattr(json, "loads", _out_of_memory)
    service = ResultsService(str(tmp_path))

    with pytest.raises(MemoryError):
        service.get_test_events(str(tmp_path), TEST)
    with pytest.raises(MemoryError):
        service.get_experiment_events(str(tmp_path))


@each_line_that_is_no_event
def test_a_test_event_line_that_is_no_event_is_skipped(tmp_path, reader_log, line):
    events_file = tmp_path / TEST / "events.jsonl"
    events_file.parent.mkdir()
    events_file.write_text(
        f"not json\n{line}\n{json.dumps(EVENT)}\n{json.dumps(SHORT)}\n"
    )

    events = ResultsService(str(tmp_path)).get_test_events(str(tmp_path), TEST)

    assert events == [
        {**EVENT, "_source": "events.jsonl"},
        {**SHORT_READ, "_source": "events.jsonl"},
    ]
    assert _messages(reader_log, logging.WARNING) == [
        f"Skipped 2 malformed line(s) in {events_file}"
    ]


@each_line_that_is_no_event
def test_an_experiment_event_line_that_is_no_event_shows_as_text(tmp_path, line):
    (tmp_path / "experiment_events.log").write_text(
        f"plain text\n{line}\n{json.dumps(EVENT)}\n{json.dumps(SHORT)}\n"
    )

    events = ResultsService(str(tmp_path)).get_experiment_events(str(tmp_path))

    assert events == [
        {"event_type": "log", "timestamp": "", "data": {"message": "plain text"}},
        {"event_type": "log", "timestamp": "", "data": {"message": line}},
        EVENT,
        SHORT_READ,
    ]


def _refuse_reads(path):
    """Write a file that this user may not read, and return it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n")
    path.chmod(0)
    if os.access(path, os.R_OK):
        pytest.skip("this user reads a mode-000 file")
    return path


def _write_events(tmp_path, reader, content):
    """Write one event file as bytes, and return what its reader makes of it."""
    if reader == "test":
        (tmp_path / TEST).mkdir()
        (tmp_path / TEST / "events.jsonl").write_bytes(content)
        events = ResultsService(str(tmp_path)).get_test_events(str(tmp_path), TEST)
        return [{k: v for k, v in e.items() if k != "_source"} for e in events]
    (tmp_path / "experiment_events.log").write_bytes(content)
    return ResultsService(str(tmp_path)).get_experiment_events(str(tmp_path))


each_event_reader = pytest.mark.parametrize("reader", ["test", "experiment"])


def test_an_analysis_file_nested_too_deeply_is_left_out(
    tmp_path, latin_1_file, reader_log
):
    try:
        json.loads(DEEP)
    except RecursionError:
        pass
    else:
        pytest.skip("this Python, as 3.15 does, parses the file")
    latin_1_file.unlink()
    deep = latin_1_file.with_name("deep.json")
    deep.write_text(DEEP)

    detail = ResultsService(str(tmp_path)).get_test_detail(str(tmp_path), TEST)

    assert detail["analysis"] == {"good": {"results": {"passed": True}}}
    assert any(str(deep) in text for text in _messages(reader_log, logging.DEBUG))


def test_an_unreadable_event_file_costs_only_its_own_events(tmp_path, reader_log):
    locked = _refuse_reads(tmp_path / TEST / "events.jsonl")
    (tmp_path / TEST / "error_events.jsonl").write_text(json.dumps(EVENT))

    events = ResultsService(str(tmp_path)).get_test_events(str(tmp_path), TEST)

    assert events == [{**EVENT, "_source": "error_events.jsonl"}]
    assert any(str(locked) in text for text in _messages(reader_log, logging.DEBUG))


def test_an_unreadable_experiment_event_log_gives_no_event(tmp_path, reader_log):
    _refuse_reads(tmp_path / "experiment_events.log")

    assert ResultsService(str(tmp_path)).get_experiment_events(str(tmp_path)) == []
    assert any(
        "experiment_events.log" in text for text in _messages(reader_log, logging.DEBUG)
    )


def test_an_unreadable_service_log_leaves_the_others(tmp_path):
    phase = tmp_path / TEST / "logs" / "server" / "runtime"
    _refuse_reads(phase / "stdout.log")
    (phase / "stderr.log").write_text("kept\n")

    logs = ResultsService(str(tmp_path)).get_service_logs(str(tmp_path), TEST, "server")

    assert logs == {"runtime": {"stdout": None, "stderr": "kept\n"}}


def test_an_unreadable_compilation_status_leaves_the_logs(tmp_path, reader_log):
    phase = tmp_path / TEST / "logs" / "server" / "compile"
    locked = _refuse_reads(phase / "compilation_status.txt")
    (phase / "stdout.log").write_text("kept\n")

    logs = ResultsService(str(tmp_path)).get_service_logs(str(tmp_path), TEST, "server")

    assert logs == {"compile": {"stdout": "kept\n", "stderr": None}}
    (warning,) = _messages(reader_log, logging.WARNING)
    assert str(locked) in warning


@each_event_reader
def test_events_with_timestamps_of_several_types_are_all_kept(tmp_path, reader):
    """A null timestamp sorts as a missing one, any other as its text."""
    stamps = [["x"], 5, "2026-01-15T10:00:00", None]
    lines = [json.dumps({"id": i, "timestamp": t}) for i, t in enumerate(stamps)]
    lines.append(json.dumps({"id": "none"}))

    events = _write_events(tmp_path, reader, "\n".join(lines).encode("utf-8"))

    assert [e["id"] for e in events] == [3, "none", 2, 1, 0]
    assert events[3]["timestamp"] == 5


@each_event_reader
def test_only_a_newline_or_a_carriage_return_ends_a_line(tmp_path, reader):
    """The three characters of the first note are allowed unescaped in JSON text."""
    notes = ["a\x85b\u2028c\u2029d", "second", "third", "fourth"]
    written = [{**EVENT, "note": note} for note in notes]
    first, second, third, fourth = (json.dumps(e, ensure_ascii=False) for e in written)
    content = f"{first}\r\n{second}\r{third}\n{fourth}"

    events = _write_events(tmp_path, reader, content.encode("utf-8"))

    assert events == written


def test_a_plain_text_line_keeps_its_other_line_breaks(tmp_path):
    line = "a\x0bb\x0cc\x1cd\x1de\x1ef\x85g\u2028h\u2029i"

    events = _write_events(tmp_path, "experiment", f"{line}\nnext\n".encode("utf-8"))

    assert [e["data"]["message"] for e in events] == [line, "next"]


@each_event_reader
def test_a_byte_order_mark_does_not_cost_the_first_event(tmp_path, reader):
    content = b"\xef\xbb\xbf" + json.dumps(EVENT).encode("utf-8")

    assert _write_events(tmp_path, reader, content) == [EVENT]


@pytest.mark.parametrize("max_bytes", [2, 100], ids=["over-the-limit", "whole"])
def test_the_bounded_reader_drops_a_byte_order_mark(tmp_path, max_bytes):
    marked = tmp_path / "marked.txt"
    marked.write_bytes(b"\xef\xbb\xbfabcd")

    text = FileUtils.read_text_bounded(marked, max_bytes=max_bytes)

    assert text == "abcd"[:max_bytes]


def _fill_test_folder(folder):
    """Create a folder that every per-test reader finds something in."""
    (folder / "analysis").mkdir(parents=True)
    (folder / "analysis" / "a.json").write_text('{"found": 1}')
    (folder / "events.jsonl").write_text(json.dumps(EVENT))
    (folder / "logs" / "server" / "runtime").mkdir(parents=True)
    (folder / "logs" / "server" / "runtime" / "stdout.log").write_text("found\n")


def _read_all(experiment, name):
    """Return what each of the four per-test readers gives for a test's name."""
    service, path = ResultsService(str(experiment.parent)), str(experiment)
    return [
        service.get_test_detail(path, name),
        service.get_test_events(path, name),
        service.get_service_logs(path, name, "server"),
        service.get_analysis_results(path, name),
    ]


def _files_listed(experiment):
    """Return each listed test's name and what the list says of its files."""
    tests = ResultsService(str(experiment.parent)).list_tests(str(experiment))
    return [
        (t["name"], t["has_events"], t["has_analysis"], t["service_count"])
        for t in tests
    ]


@pytest.mark.parametrize(
    "name",
    ["..", "../outside", "{root}/outside", "linked/../outside", "x" * 300],
    ids=["parent", "beside", "absolute", "through-a-link", "too-long"],
)
def test_a_name_that_leads_to_no_folder_of_the_experiment_opens_none(tmp_path, name):
    """Such a test is listed without files, and the test after it as ever."""
    name = name.format(root=tmp_path)
    experiment = tmp_path / "experiment"
    _fill_test_folder(tmp_path)
    _fill_test_folder(tmp_path / "outside")
    _fill_test_folder(experiment / TEST)
    # The parent of the link's target holds a folder "outside" too.
    _fill_test_folder(tmp_path / "elsewhere" / "outside")
    (tmp_path / "elsewhere" / "folder").mkdir()
    os.symlink(tmp_path / "elsewhere" / "folder", experiment / "linked")
    summary = {"tests": {"results": [{"name": name}, {"name": TEST}]}}
    (experiment / "experiment_summary.json").write_text(json.dumps(summary))

    assert _files_listed(experiment) == [(name, False, False, 0), (TEST, True, True, 1)]
    assert _read_all(experiment, name) == [None, [], {}, None]


@pytest.mark.parametrize("relative", [False, True], ids=["whole-path", "relative"])
@pytest.mark.parametrize(
    "name",
    [
        "linked",
        "group/test",
        "group/../group/test",
        "../experiment/group/test",
        "{root}/experiment/group/test",
        "..hidden",
    ],
    ids=["linked", "nested", "back", "out-and-back", "absolute", "two-dots"],
)
def test_a_name_that_ends_inside_the_experiment_is_read(
    tmp_path, monkeypatch, name, relative
):
    """The page names the experiment relative to the working directory."""
    name = name.format(root=tmp_path)
    experiment = tmp_path / "experiment"
    _fill_test_folder(experiment / "..hidden")
    _fill_test_folder(experiment / "group" / "test")
    _fill_test_folder(tmp_path / "elsewhere")
    os.symlink(tmp_path / "elsewhere", experiment / "linked")
    summary = {"tests": {"results": [{"name": name}]}}
    (experiment / "experiment_summary.json").write_text(json.dumps(summary))
    if relative:
        monkeypatch.chdir(tmp_path)
        experiment = Path("experiment")

    assert _files_listed(experiment) == [(name, True, True, 1)]
    detail, events, logs, analysis = _read_all(experiment, name)
    assert detail["analysis"] == analysis == {"a": {"found": 1}}
    assert [e["event_id"] for e in events] == ["e1"]
    assert logs["runtime"]["stdout"] == "found\n"


def _recorded(tmp_path, entry):
    """Record one test with these fields; return its row and its detail's info."""
    (tmp_path / TEST).mkdir()
    summary = {"tests": {"results": [{"name": TEST, **entry}]}}
    (tmp_path / "experiment_summary.json").write_text(json.dumps(summary))
    service = ResultsService(str(tmp_path))
    (row,) = service.list_tests(str(tmp_path))
    return row, service.get_test_detail(str(tmp_path), TEST)["info"]


@pytest.mark.parametrize(
    "status, shown",
    [("passed", "passed"), (None, "unknown"), (5, "unknown"), (["x"], "unknown")],
    ids=["text", "null", "a-number", "a-list"],
)
def test_a_test_status_that_is_not_text_reads_unknown(tmp_path, status, shown):
    row, info = _recorded(tmp_path, {"status": status})

    assert (row["status"], info["status"]) == (shown, shown)


@pytest.mark.parametrize(
    "duration, shown",
    [
        (2.5, 2.5),
        (0, 0),
        ("many", None),
        (True, None),
        ([1], None),
        (float("nan"), None),
        (float("inf"), None),
        (10**400, None),
    ],
    ids=["float", "zero", "text", "true", "list", "nan", "infinity", "too-large"],
)
def test_a_duration_that_is_not_a_number_is_left_out(tmp_path, duration, shown):
    row, info = _recorded(tmp_path, {"duration": duration})

    assert (row["duration"], info["duration"]) == (shown, shown)


@pytest.mark.parametrize(
    "message, shown",
    [("it broke", "it broke"), ({"code": 5}, "{'code': 5}"), (5, "5"), (None, None)],
    ids=["text", "an-object", "a-number", "null"],
)
def test_an_error_message_that_is_not_text_is_shown_as_text(tmp_path, message, shown):
    row, info = _recorded(tmp_path, {"error_message": message})

    assert (row["error_message"], info["error_message"]) == (shown, shown)


def test_a_test_entry_holds_no_character_the_page_cannot_send(tmp_path):
    """JSON can spell half of a character pair, which no UTF-8 text can hold."""
    half = "a\ud800b"
    results = [{"name": half, "status": half, "error_message": half}, {"name": TEST}]
    (tmp_path / "experiment_summary.json").write_text(
        json.dumps({"tests": {"results": results}})
    )

    tests = ResultsService(str(tmp_path)).list_tests(str(tmp_path))

    assert [t["name"] for t in tests] == ["a?b", TEST]
    assert (tests[0]["status"], tests[0]["error_message"]) == ("a?b", "a?b")


def test_the_page_shows_the_whole_error_message(tmp_path, render_client):
    from nicegui import ui

    from panther.webapp.components.display.test_detail_panel import test_detail_panel

    path = "/srv/runs/" + "a_long_folder_name/" * 200
    message = f"a | b\n<b>x</b> `[red] {{{{ y }}}} [Errno 13]\n{path}THE END"
    _recorded(tmp_path, {"error_message": message})

    with render_client("/whole-error-message") as client:
        test_detail_panel(ResultsService(str(tmp_path)), str(tmp_path), TEST)
        labels = [e for e in client.layout.descendants() if isinstance(e, ui.label)]

    # A label's text is no HTML; the classes keep its lines and break a long path
    (shown,) = [label for label in labels if label.text == message]
    assert {"whitespace-pre-wrap", "break-words"} <= set(shown.classes)
