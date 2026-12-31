"""The summary and the report of a run name the whole cause of a failed test.

The cause comes from the test's log, else from its stored failure. An error of the
set-up names the folder or the command to repair last, so a long cause keeps its
end, and a cut one says how much is left out and which file holds it all. Only the
date and the level that begin a log line are left out, not every text in square
brackets. A cause can hold line breaks and Markdown's own marks: they neither break
the report nor hide a part of it. A password that an error quotes is shown too: no
word of a cause is hidden.
"""

import json
import logging

import markdown2
import pytest
from markdown_it import MarkdownIt

from panther.core.exceptions.fast_fail import DockerComposeException, FastFailHandler
from panther.core.reporting.experiment_reporter import ExperimentReporter

TEST = "0_server_starts"
FOLDER = "/srv/runs/" + "a_long_folder_name/" * 15 + "logs/server"
# What would end a list item, a table's row, a code block or a tag if it were
# written as it is
HOSTILE = (
    "a | b || c\n# A heading\n\n- an item\n```\n| x | y |\n|---|---|\n"
    "<b>bold</b> <!-- & [Errno 13] C:\\new \\| `tick\n---\nTHE END"
)


@pytest.fixture(params=["jinja", "basic"])
def report(request, tmp_path):
    """Return a function that reports a run with one failed test."""

    def write(
        log=None,
        stored=None,
        health=None,
        stopped_on=None,
        stored_in="error_events.jsonl",
    ):
        """Write the test's files and both reports; return the reports' texts."""
        folder = tmp_path / "run" / TEST
        folder.mkdir(parents=True)
        event = {
            "event_type": "test.failed",
            "timestamp": "2026-01-01T00:00:09",
            "error_message": stored or "the stored failure",
        }
        (folder / stored_in).write_text(json.dumps(event) + "\n")
        if log is not None:
            (folder / "test.log").write_text(log, encoding="utf-8")
        if health is not None:
            (folder / "analysis").mkdir()
            (folder / "analysis" / "service_health.json").write_text(json.dumps(health))
        handler = FastFailHandler(enabled=True)
        handler.terminating_error = stopped_on
        reporter = ExperimentReporter(folder.parent, fast_fail_handler=handler)
        if request.param == "basic":
            reporter.jinja_env = None
        assert reporter.generate_reports() == {"json": True, "markdown": True}
        summary = (folder.parent / "experiment_summary.json").read_text("utf-8")
        markdown = (folder.parent / "EXPERIMENT_REPORT.md").read_text("utf-8")
        return json.loads(summary), markdown

    return write


def _record(message, level="ERROR"):
    return f"2026-01-01 00:00:05 [{level}] - environment_management - {message}\n"


def _cause(summary):
    (test,) = summary["tests"]["results"]
    return test["error_message"]


def _parsed(markdown):
    return MarkdownIt("commonmark").enable("table").parse(markdown)


def _shown(markdown):
    """Return the text a reader sees of each paragraph, heading and cell."""
    breaks = {"html_inline": "\n", "softbreak": "\n"}
    texts = []
    for token in _parsed(markdown):
        if token.type == "inline":
            assert {c.content for c in token.children if c.type == "html_inline"} <= {
                "<br>"
            }
            texts.append("".join(breaks.get(c.type, c.content) for c in token.children))
    return texts


def _outline(markdown):
    """Return the report's blocks, without the text in them."""
    return [token.type for token in _parsed(markdown)]


def test_a_long_cause_is_named_to_its_end(report):
    cause = f"Failed to setup environment: cannot make the folder {FOLDER}"

    summary, markdown = report(_record(cause) + _record("Teardown", "INFO"))

    assert _cause(summary) == f"environment_management - {cause}"
    assert f"Error: environment_management - {cause}" in _shown(markdown)


@pytest.mark.parametrize(
    "cause",
    [
        "Failed to deploy: [Errno 13] Permission denied: '/srv/logs'",
        "[Errno 13] Permission denied",
        "Command '['docker', 'compose', 'up']' failed",
        "Failed with [ERROR] and [2026-01-01 00:00:05]",
    ],
)
def test_only_the_log_lines_own_prefix_is_left_out(report, cause):
    summary, markdown = report(_record(cause))

    assert _cause(summary) == f"environment_management - {cause}"
    assert f"environment_management - {cause}" in markdown


@pytest.mark.parametrize(
    "line",
    [
        "2026-01-01 00:00:05 [ERROR] - environment - the build broke",
        "\x1b[31m2026-01-01 00:00:05 [ERROR] - environment - the build broke\x1b[0m",
        "[2026-01-01 00:00:05] [worker] [ERROR] environment - the build broke",
        "[ERROR] environment - the build broke",
        "2026-01-01 00:00:05 [TRACE] - environment - the build broke: failed",
    ],
)
def test_a_short_cause_reads_as_before(report, line):
    """A control: neither the date nor the level shows."""
    summary, markdown = report(f"{line}\n{_record('Teardown', 'INFO')}")

    cause = line.split("environment")[1].replace("\x1b[0m", "")
    assert _cause(summary) == f"environment{cause}"
    assert f"  - Error: environment{cause}\n" in markdown


@pytest.mark.parametrize(
    "source", ["test.log", "error_events.jsonl", "test_results.jsonl"]
)
def test_a_cause_cut_in_the_middle_says_so_and_where_all_of_it_is(report, source):
    text = "x" * 5_000 + "y" * 20_000 + FOLDER
    given = (
        {"log": f"[ERROR] {text}\n"}
        if source == "test.log"
        else {"stored": text, "stored_in": source}
    )

    summary, markdown = report(**given)

    cause = _cause(summary)
    start, end = cause.split(
        f" [... {len(text) - 12_000} characters left out, the whole text is in "
        f"{TEST}/{source} ...] "
    )
    assert (len(start), len(end)) == (2_000, 10_000)
    assert text.startswith(start) and text.endswith(end)
    assert f"Error: {cause}" in _shown(markdown)


def test_a_cause_of_the_longest_whole_length_is_not_cut(report):
    summary, _ = report(f"[ERROR] {'x' * 12_000}\n")

    assert _cause(summary) == "x" * 12_000


def test_a_cause_one_character_longer_is_cut(report):
    summary, _ = report(f"[ERROR] {'x' * 12_001}\n")

    assert " [... 1 characters left out, the whole text is in " in _cause(summary)


def test_a_line_that_begins_with_a_date_alone_does_not_end_the_cause(report):
    cause = "the server printed:\n2026-01-01 00:00:04 cannot bind\nand stopped"

    summary, _ = report(_record(cause) + _record("Teardown", "INFO"))

    assert _cause(summary) == f"environment_management - {cause}"


def test_a_cause_of_several_lines_ends_where_the_next_record_begins(report):
    cause = "Buildx build failed: #0 building\n#1 [internal] load\n\nERROR: no space"

    summary, markdown = report(_record(cause) + _record("Teardown failed", "INFO"))

    assert _cause(summary) == f"environment_management - {cause}"
    assert f"Error: environment_management - {cause}" in _shown(markdown)


@pytest.mark.parametrize(
    ("message", "trace", "is_kept"),
    [
        ("Failed to stop: boom", "RuntimeError: boom", False),
        ("Failed to stop: a: b\nc", "panther.errors.Broken: a: b\nc", False),
        ("Command failed", "ModuleNotFoundError: No module named 'z3'", True),
        ("Failed to stop: denied", "OSError: the folder x: denied", True),
    ],
)
def test_a_traceback_is_left_out_only_when_it_repeats_the_cause(
    report, message, trace, is_kept
):
    record = (
        f"{message}\nTraceback (most recent call last):\n  File 'a.py', line 1\n{trace}"
    )

    summary, _ = report(_record(record) + _record("Teardown", "INFO"))

    expected = record if is_kept else message
    assert _cause(summary) == f"environment_management - {expected}"


@pytest.mark.parametrize(
    ("message", "is_kept"),
    [
        ("Failed to set up: cannot start", True),
        ("Failed to set up: [Errno 28] No space left: '/srv/x': cannot start", False),
    ],
)
@pytest.mark.parametrize(
    "led_to",
    [
        "The above exception was the direct cause of the following exception:",
        "During handling of the above exception, another exception occurred:",
    ],
)
def test_a_traceback_stays_when_an_earlier_error_is_not_in_the_cause(
    report, led_to, message, is_kept
):
    calls = "Traceback (most recent call last):\n  File 'a.py', line 1\n    run()\n"
    record = (
        f"{message}\n{calls}OSError: [Errno 28] No space left: '/srv/x'\n\n{led_to}"
        f"\n\n{calls}panther.errors.Broken: cannot start"
    )

    summary, _ = report(_record(record) + _record("Teardown", "INFO"))

    expected = record if is_kept else message
    assert _cause(summary) == f"environment_management - {expected}"


@pytest.mark.parametrize("source", ["log", "stored"])
@pytest.mark.parametrize(
    "cause",
    [
        "docker compose -f x.yml up: cannot read the private key /srv/a.key: denied",
        "-f a.yml: undefined secret tls_cert; openssl -newkey rsa:2048; apt-key add",
        "Command '['docker', 'login', '--password', 'hunter2', '/srv/a']' failed",
        "broken\n#5 RUN API_TOKEN=hunter2 git clone https://me:hunter2@x.org/a /srv/a",
        "broken\npassword: hunter2\nAuthorization: Bearer hunter2",
    ],
)
def test_no_word_of_an_error_is_hidden(report, source, cause):
    """A password in an error shows, as it does in the test's own log."""
    given = {source: _record(cause) if source == "log" else cause}
    health = [{"service_name": "s", "service_type": "iut", "error_summary": cause}]

    summary, markdown = report(**given, health=health)

    whole = f"environment_management - {cause}" if source == "log" else cause
    assert _cause(summary) == whole
    assert f"Error: {whole}" in _shown(markdown)
    assert cause in _shown(markdown)


def test_a_hostile_cause_breaks_no_list(report):
    summary, markdown = report(_record(HOSTILE))

    assert _cause(summary) == f"environment_management - {HOSTILE}"
    assert f"Error: environment_management - {HOSTILE}" in _shown(markdown)


def test_a_hostile_cause_adds_no_block_to_the_report(report):
    _, markdown = report(_record(HOSTILE))
    plain = markdown.replace(
        next(line for line in markdown.split("\n") if "THE END" in line),
        "  - Error: plain",
    )

    assert _outline(markdown) == _outline(plain)


def test_both_markdown_readers_show_a_pipe_and_a_backslash_as_written(report):
    """The web page uses markdown2, which knows an escaped pipe in a table only."""
    text = "RUN curl x | sh || C:\\new \\| end"
    health = [{"service_name": "s", "service_type": "iut", "error_summary": text}]
    error = DockerComposeException(text, "up", 1)

    _, markdown = report(_record(text), health=health, stopped_on=error)

    for html in (
        MarkdownIt("commonmark").enable("table").render(markdown),
        markdown2.markdown(markdown, extras=["fenced-code-blocks", "tables"]),
    ):
        assert f"Error: environment_management - {text}<" in html
        assert f"<td>{text}</td>" in html
        reason = html.split("Termination Reason")[1].split("</li>")[0]
        assert reason.endswith(text)


@pytest.mark.parametrize("kind", ["iut", "tester"])
def test_a_hostile_error_of_a_service_stays_in_its_cell(report, kind):
    health = [
        {"service_name": "s1", "service_type": kind, "error_summary": HOSTILE},
        {"service_name": "s2", "service_type": kind},
    ]

    _, markdown = report(_record("x"), health=health)

    cells = _shown(markdown)
    first, second = cells.index("s1"), cells.index("s2")
    assert second - first == 6
    assert cells[first + 5] == HOSTILE
    assert cells[second + 5] == "None"


def test_a_hostile_cause_that_stopped_the_run_is_shown_whole(report):
    error = DockerComposeException(HOSTILE, "up", 1)

    summary, markdown = report(_record("x"), stopped_on=error)

    reason = summary["fast_fail"]["reason"]
    assert reason.endswith(HOSTILE)
    assert f"Termination Reason: {reason}" in _shown(markdown)


def test_a_long_cause_that_stopped_the_run_names_the_runs_log(report):
    error = DockerComposeException("x" * 20_000 + FOLDER, "up", 1)

    summary, _ = report(_record("x"), stopped_on=error)

    reason = summary["fast_fail"]["reason"]
    assert "characters left out, the whole text is in experiment.log ...]" in reason
    assert reason.endswith(FOLDER)


def test_a_stored_cause_that_utf_8_cannot_hold_costs_no_report(report):
    summary, markdown = report(stored="cannot open /srv/\udce9t\u00e9")

    assert _cause(summary) == "cannot open /srv/\\udce9t\u00e9"
    assert "Error: cannot open /srv/\\udce9t\u00e9" in _shown(markdown)


def test_the_terminal_names_the_whole_cause(
    real_experiment_manager, minimal_test_config
):
    """A control: the status line is short, and the error line after it is whole."""
    manager = real_experiment_manager
    manager.global_config.progress.show_test_status = True
    lines = []
    handler = logging.Handler()
    handler.emit = lambda record: lines.append(record.getMessage())
    manager.logger.addHandler(handler)
    try:
        test_case = type("Case", (), {"test_config": minimal_test_config})()
        error = RuntimeError(f"[bold] {HOSTILE} {FOLDER}")
        manager.record_failed_test(test_case, error)
        manager._handle_test_error(test_case, error, 0)
    finally:
        manager.logger.removeHandler(handler)

    status, whole = lines[0], lines[-1]
    assert status.endswith("...")
    assert whole.endswith(f"failed: {error}")
