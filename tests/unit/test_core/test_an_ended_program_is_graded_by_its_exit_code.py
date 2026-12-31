"""A service reads failed when its program ended with an error, except a violation.

The code is the one the start script logged for the program's last run, or the
container's own when that log names none. A tester that ended with 1 after its
analysis reported a violation keeps its grade, and the reports say why. A record
that cannot be read costs the code alone.

These tests write the start scripts' log lines themselves, to reach the lines a
whole script does not leave: another service's, cut ones and those with no number.
The tests of the two network environments run the scripts.
"""

import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from panther.core.outputs.service_health_analyzer import (
    ServiceHealth,
    ServiceHealthAnalyzer,
)
from panther.core.reporting.experiment_reporter import ExperimentReporter
from panther.core.reporting.status_collector import ServiceHealthSummary
from panther.core.test_cases.analysis.output_analyzer import OutputAnalyzer
from panther.plugins.services.testers.tester_interface import ITesterManager

START = "Current working directory: /app"
RUNS = "Running command: ./server -p 4443"
POST_RUN = "Executing post-run commands..."
FAILED_1 = "ERROR: Command failed with exit status 1"
TIMED_OUT = "WARNING: Command timed out after 60 seconds"
WELL = "All commands executed successfully. Service '{}' entrypoint complete."
BADLY = "Service '{}' entrypoint complete with errors (exit code: {})."
STOP = "PANTHER's stop request: "
SEGFAULT = "ERROR: Command terminated by signal (segmentation fault)"


def write_log(log_file, *messages):
    """Write a start script's log, one line per message."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"[2026-01-02 03:04:05] {message}\n" for message in messages]
    log_file.write_text("".join(lines), encoding="utf-8")


def cut_log(log_file, characters):
    """Cut a log's last characters, as a full disk or an early copy does."""
    text = log_file.read_text(encoding="utf-8")
    log_file.write_text(text[:-characters], encoding="utf-8")


@pytest.fixture
def logs(tmp_path):
    """Return the log folder of the service svc, whose program wrote a line."""
    folder = tmp_path / "logs" / "svc"
    (folder / "runtime").mkdir(parents=True)
    (folder / "runtime" / "stdout.log").write_text("HTTP status: 200\n")
    return folder


def graded(logs, name="svc", **options):
    """Return the health the analysis gives a service."""
    return ServiceHealthAnalyzer().analyze_service(name, "iut", logs, **options)


def note_of(health):
    """Return the note beside a service's exit code, as its record holds it."""
    return health.to_dict().get("exit_note")


@pytest.mark.parametrize(
    ("messages", "status", "exit_code"),
    [
        pytest.param([BADLY.format("svc", 7)], "failed", 7, id="closing-line"),
        pytest.param([WELL.format("svc")], "healthy", 0, id="closed-well"),
        # Runs of older versions name the status before the shell cuts it
        pytest.param([BADLY.format("svc", -666)], "failed", 102, id="negative"),
        # A line of another service, or one the program's words resemble
        pytest.param([BADLY.format("svc2", 7)], "failed", 1, id="longer-name"),
        pytest.param([BADLY.format("sv", 7)], "failed", 1, id="shorter-name"),
        pytest.param([f"x {BADLY.format('svc', 7)}"], "failed", 1, id="not-whole"),
        # The status line then names the code
        pytest.param([BADLY.format("svc", 7)[:-2]], "failed", 1, id="cut"),
        pytest.param([BADLY.format("svc", "x")], "failed", 1, id="no-number"),
        pytest.param([BADLY.format("svc", "9" * 5000)], "failed", 1, id="too-long"),
        pytest.param([BADLY.format("svc", "\u0663")], "failed", 1, id="other-digits"),
        pytest.param([], "failed", 1, id="none"),
        # A post-run command may log a line of its own before the script's
        pytest.param(
            [BADLY.format("svc", 7), BADLY.format("svc", 1)], "failed", 1, id="last"
        ),
    ],
)
def test_the_closing_line_gives_the_code_of_its_own_service(
    logs, messages, status, exit_code
):
    write_log(logs / "svc_entrypoint.log", START, RUNS, FAILED_1, POST_RUN, *messages)

    health = graded(logs)

    assert (health.status, health.exit_code) == (status, exit_code)


@pytest.mark.parametrize("name", ["a.b", "a-b", "a+(b)", "a[b]*", "it's", "a\\d"])
def test_a_services_name_is_compared_as_it_is_written(tmp_path, name):
    folder = tmp_path / name
    log_file = folder / f"{name}_entrypoint.log"
    write_log(log_file, START, RUNS, POST_RUN, BADLY.format(name, 7))
    assert graded(folder, name).exit_code == 7

    write_log(
        tmp_path / "combined.log",
        f"The command of {name} ended with exit status 5",
        f"{name} ended with exit status 5",
    )
    (tmp_path / "other").mkdir()
    log_file.rename(tmp_path / "other" / log_file.name)
    assert graded(folder, name).exit_code == 5


@pytest.mark.parametrize(
    ("line", "exit_code"),
    [
        (FAILED_1, 1),
        ("ERROR: Command failed with exit status 255 (general error)", 255),
        ("ERROR: Command failed with unknown exit status 3", 3),
        (SEGFAULT, 139),
        ("ERROR: Command terminated by Ctrl+C (SIGINT)", 130),
        ("ERROR: Command terminated by SIGTERM", 143),
        ("WARNING: Command ended with status 137 after 3 s, before the run", 137),
        ("WARNING: Command ended with status 124 (no run timeout set): an", 124),
        (TIMED_OUT, 124),
    ],
)
def test_the_status_line_gives_the_code_while_the_post_run_commands_run(
    logs, line, exit_code
):
    ready = "ERROR: Server process 7 has exited and port 4443 never became ready"
    write_log(logs / "svc_entrypoint.log", START, RUNS, ready, line, POST_RUN)

    assert graded(logs).exit_code == exit_code


@pytest.mark.parametrize(
    "line",
    [
        "ERROR: Command failed with exit stat",
        "ERROR: Command failed with unknown exit status x",
    ],
)
def test_an_end_whose_code_nothing_names_shows_no_code(logs, line):
    write_log(logs / "svc_entrypoint.log", START, RUNS, line, POST_RUN)

    health = graded(logs, container_exit_code=3)

    assert (health.status, health.exit_code) == ("healthy", None)
    assert note_of(health) is None


def test_the_closing_line_names_a_program_that_was_killed_at_its_time_limit(logs):
    closing = BADLY.format("svc", 137)
    write_log(logs / "svc_entrypoint.log", START, RUNS, TIMED_OUT, *[POST_RUN, closing])

    assert (graded(logs).status, graded(logs).exit_code) == ("failed", 137)


@pytest.mark.parametrize(
    ("container_code", "status"), [(None, "healthy"), (134, "failed")]
)
def test_a_line_cut_inside_its_number_names_no_code(logs, container_code, status):
    log_file = logs / "svc_entrypoint.log"
    write_log(
        log_file, START, RUNS, "ERROR: Command failed with unknown exit status 134"
    )
    cut_log(log_file, len("4\n"))

    health = graded(logs, container_exit_code=container_code)

    assert (health.status, health.exit_code) == (status, container_code)


def test_a_cut_line_still_says_that_the_run_command_was_started(logs):
    write_log(logs / "svc_entrypoint.log", START, RUNS)
    cut_log(logs / "svc_entrypoint.log", len(" 4443\n"))

    assert (graded(logs).status, graded(logs).exit_code) == ("healthy", None)


@pytest.mark.parametrize(
    ("end", "exit_code", "note"),
    [
        pytest.param([], 0, "a post-run command ended with 3", id="exit-0"),
        pytest.param(
            [TIMED_OUT],
            *[124, "time limit; a post-run command ended with 3"],
            id="time-limit",
        ),
    ],
)
def test_a_refused_stop_request_hides_no_failed_post_run_command(
    logs, end, exit_code, note
):
    write_log(
        logs / "svc_entrypoint.log",
        *[START, RUNS, *end, POST_RUN],
        f"{STOP}the command had already ended",
        "Command 1 in phase POST_RUN exited with status 3: Command 1",
        "ERROR: Command failed with exit status 3",
        f"{STOP}done",
    )

    health = graded(logs, container_exit_code=3)

    assert (health.status, health.exit_code) == ("healthy", exit_code)
    assert note_of(health) == note


def test_a_failure_before_the_run_command_is_not_the_programs(logs):
    write_log(logs / "svc_entrypoint.log", START, FAILED_1, RUNS, POST_RUN)

    assert (graded(logs).status, graded(logs).exit_code) == ("healthy", 0)


def test_only_the_last_attempt_counts(logs):
    ended = [START, RUNS, FAILED_1, POST_RUN, BADLY.format("svc", 1)]
    write_log(logs / "svc_entrypoint.log", *ended, START, RUNS)
    assert (graded(logs).status, graded(logs).exit_code) == ("healthy", None)

    write_log(logs / "svc_entrypoint.log", START, RUNS, *ended)
    assert (graded(logs).status, graded(logs).exit_code) == ("failed", 1)


def test_the_code_of_a_restarted_service_is_its_containers(logs):
    """The log may still end with the attempt before the last restart."""
    ended = [START, RUNS, FAILED_1, POST_RUN, BADLY.format("svc", 1)]
    write_log(logs / "svc_entrypoint.log", *ended)

    up = graded(logs, restart_count=2, container_exit_code=None)
    down = graded(logs, restart_count=2, container_exit_code=5)

    assert (up.status, up.exit_code) == ("degraded", None)
    assert (down.status, down.exit_code) == ("failed", 5)


def test_a_service_that_never_ran_takes_its_code_from_the_closing_line(logs):
    """Its container may be gone when PANTHER asks Docker."""
    write_log(
        logs / "svc_entrypoint.log",
        START,
        "ERROR: Service 'svc' has nothing to run: no command ran",
        POST_RUN,
        BADLY.format("svc", 102),
    )

    health = graded(logs)

    assert (health.status, health.exit_code) == ("failed", 102)
    assert health.error_summary == "Service 'svc' has nothing to run: no command ran"


def test_a_program_that_panther_stopped_keeps_its_grade(logs):
    write_log(
        logs / "svc_entrypoint.log",
        *[START, RUNS],
        f"{STOP}passed on to the command",
        f"{STOP}the command ended with status 143",
        POST_RUN,
        f"{STOP}service 'svc' entrypoint complete",
        f"{STOP}done",
    )

    health = graded(logs, container_exit_code=143)

    assert (health.status, health.exit_code) == ("healthy", None)


@pytest.mark.parametrize(
    "messages",
    [
        pytest.param(
            [f"{STOP}the command had already ended", SEGFAULT, POST_RUN],
            id="it-had-ended",
        ),
        pytest.param(
            [SEGFAULT, POST_RUN, f"{STOP}the command had already ended"],
            id="it-had-ended-before-the-post-run-commands",
        ),
        pytest.param(
            [f"{STOP}not passed on: no timeout command runs it", SEGFAULT, POST_RUN],
            id="nothing-could-pass-the-request-on",
        ),
    ],
)
@pytest.mark.parametrize("closed", [True, False])
def test_a_stop_request_that_reached_no_program_hides_no_crash(logs, messages, closed):
    end = [BADLY.format("svc", 139), f"{STOP}done"] if closed else []
    write_log(logs / "svc_entrypoint.log", START, RUNS, *messages, *end)

    health = graded(logs, container_exit_code=139 if closed else None)

    assert (health.status, health.exit_code) == ("failed", 139)


@pytest.mark.parametrize(
    ("code", "status", "note", "crashed"),
    [
        (0, "healthy", None, False),
        (124, "healthy", "time limit", False),
        (131, "failed", None, False),
        (132, "failed", None, True),
        (136, "failed", None, True),
        (137, "failed", None, False),
        (139, "failed", None, True),
        (None, "healthy", None, False),
    ],
)
def test_a_log_nobody_can_read_leaves_the_containers_code(
    logs, code, status, note, crashed
):
    (logs / "svc_entrypoint.log").write_bytes(b"\xff\xfe\x00 no line of the script")

    health = graded(logs, container_exit_code=code)

    assert (health.status, health.exit_code) == (status, code)
    assert (note_of(health), health.crashed) == (note, crashed)


def test_a_log_nobody_may_open_costs_the_code_alone(logs):
    log_file = logs / "svc_entrypoint.log"
    write_log(log_file, START, RUNS, POST_RUN, BADLY.format("svc", 1))

    def refuse(path, *args, **kwargs):
        if path == log_file:
            raise PermissionError(path)
        return open(path, *args, **kwargs)

    module = "panther.core.outputs.service_health_analyzer"
    with patch(f"{module}.open", refuse, create=True):
        health = graded(logs)

    assert (health.status, health.exit_code) == ("healthy", None)


def test_without_a_start_scripts_log_the_programs_words_are_still_searched(logs):
    assert (graded(logs).status, graded(logs).exit_code) == ("failed", 200)


@pytest.mark.parametrize("words", ["exit code: 124", "HTTP status: 124"])
def test_no_words_of_the_program_make_a_time_limit(logs, words):
    (logs / "runtime" / "stdout.log").write_text(f"{words}\n")

    health = graded(logs)

    assert (health.status, health.exit_code) == ("failed", 124)
    assert note_of(health) is None

    # Docker's record or the start script's log says so
    recorded = graded(logs, container_exit_code=124)
    closing = BADLY.format("svc", 124)
    write_log(logs / "svc_entrypoint.log", START, RUNS, TIMED_OUT, POST_RUN, closing)
    for health in (recorded, graded(logs)):
        assert (health.status, health.exit_code) == ("healthy", 124)
        assert note_of(health) == "time limit"
        assert health.to_dict().get("time_limit_reached") is True


@pytest.mark.parametrize(
    ("messages", "status", "exit_code"),
    [
        pytest.param(
            [
                "The command of svc2 ended with exit status 7",
                "svc2 ended with exit status 7",
            ],
            "healthy",
            None,
            id="another-service",
        ),
        pytest.param(
            [
                "The command of svc ended with exit status 1x",
                "svc ended with exit status 7",
            ],
            "failed",
            7,
            id="no-number",
        ),
        pytest.param(
            [
                "The command of svc ended with exit status 124",
                "svc ended with exit status 124",
            ],
            "healthy",
            124,
            id="time-limit",
        ),
        pytest.param(["Starting svc..."], "healthy", None, id="still-running"),
        pytest.param([], "healthy", None, id="empty"),
    ],
)
def test_the_log_all_services_share_gives_each_its_own_code(
    logs, messages, status, exit_code
):
    write_log(logs.parent / "combined.log", *messages)

    health = graded(logs)

    assert (health.status, health.exit_code) == (status, exit_code)


def test_a_shared_log_cut_inside_a_number_names_no_code(logs):
    log_file = logs.parent / "combined.log"
    write_log(log_file, "The command of svc ended with exit status 124")
    cut_log(log_file, len("24\n"))

    assert (graded(logs).status, graded(logs).exit_code) == ("healthy", None)

    write_log(
        log_file,
        "The command of svc ended with exit status 124",
        "svc ended with exit status 124",
    )
    cut_log(log_file, len("24\n"))

    health = graded(logs)

    assert (health.status, health.exit_code) == ("healthy", 124)
    assert note_of(health) == "time limit"


def test_a_long_reason_leaves_room_for_the_restarts(logs):
    (logs / "runtime" / "stderr.log").write_text(f"ERROR: {'x' * 300}\n")

    health = graded(logs, container_exit_code=139, restart_count=3)

    assert len(health.error_summary) == 200
    assert health.error_summary.startswith(
        "The container ended with exit code 139 (signal 11, SIGSEGV); "
        "Docker restarted it 3 times; ERROR: xxx"
    )


# ---------------------------------------------------------------------------
# The tester's verdict
# ---------------------------------------------------------------------------


def verdict(value, name="tester"):
    """Return what a tester's analysis gives for one service's verdict."""
    return {"passed": False, "detailed_results": {name: {"verdict": value}}}


VIOLATION = verdict("NON_COMPLIANT")


def make_case(tmp_path, code, restart_count=0):
    """Return a test case with one tester that ended with a code, and its log."""
    test_dir = tmp_path / "experiment" / "0_case"
    folder = test_dir / "logs" / "tester"
    write_log(
        folder / "tester_entrypoint.log",
        *[START, RUNS, POST_RUN, BADLY.format("tester", code)],
    )
    (folder / "runtime").mkdir()
    (folder / "runtime" / "stdout.log").write_text("ran\n")
    tester = Mock(
        spec=ITesterManager,
        container_last_exit_code=code,
        container_restart_count=restart_count,
    )
    tester.service_name = "tester"
    tester.get_output_patterns.return_value = []
    environment = SimpleNamespace(
        services_managers=[tester],
        _get_service_log_directory=lambda name: test_dir / "logs" / name,
    )
    return tester, SimpleNamespace(
        logger=logging.Logger("grade-test"),
        emitter_registry=None,
        service_managers=[tester],
        environment_plugin_manager=[environment],
        test_experiment_dir=test_dir,
        test_name="0_case",
    )


@pytest.mark.parametrize(
    ("results", "code", "status", "note"),
    [
        pytest.param(VIOLATION, 1, "healthy", "violation reported", id="violation"),
        # A crash after a violation is a crash
        pytest.param(VIOLATION, 139, "failed", None, id="violation-then-a-crash"),
        pytest.param(VIOLATION, 2, "failed", None, id="violation-and-another-code"),
        pytest.param(VIOLATION, 0, "healthy", None, id="violation-and-a-normal-end"),
        pytest.param(verdict("INCONCLUSIVE"), 1, "failed", None, id="inconclusive"),
        pytest.param(verdict("TESTER_CRASH"), 1, "failed", None, id="tester-crash"),
        pytest.param(
            verdict("NON_COMPLIANT", "server"), 1, "failed", None, id="other-service"
        ),
        pytest.param(verdict(["NON_COMPLIANT"]), 1, "failed", None, id="a-list"),
        pytest.param(
            {"detailed_results": {"tester": "NON_COMPLIANT"}},
            *[1, "failed", None],
            id="no-record",
        ),
        pytest.param({"detailed_results": ["tester"]}, 1, "failed", None, id="no-map"),
        pytest.param(["tester"], 1, "failed", None, id="results-of-another-kind"),
        pytest.param({"passed": False}, 1, "failed", None, id="no-verdict"),
        pytest.param(None, 1, "failed", None, id="no-results"),
    ],
)
def test_only_a_reported_violation_excuses_a_testers_exit_code_1(
    tmp_path, results, code, status, note
):
    tester, case = make_case(tmp_path, code)
    tester.analyze_outputs.return_value = results
    analyzer = OutputAnalyzer(case)

    analyzer.run_tester_analysis({})
    (health,) = analyzer.run_service_health_analysis()

    assert (health.status, health.exit_code, note_of(health)) == (status, code, note)
    folder = case.test_experiment_dir / "analysis"
    (saved,) = json.loads((folder / "service_health.json").read_text())
    assert (saved["status"], saved.get("exit_note")) == (status, note)
    assert saved.get("violation_reported") is (results is VIOLATION)


def test_no_words_of_the_note_excuse_a_code():
    health = ServiceHealth("svc", "iut", {"runtime": True}, 1)
    health.exit_note = "no violation reported"

    assert health.status == "failed"


def test_a_violation_excuses_no_other_service(tmp_path):
    tester, case = make_case(tmp_path, 1)
    tester.analyze_outputs.return_value = VIOLATION
    server = SimpleNamespace(service_name="server", container_last_exit_code=1)
    case.environment_plugin_manager[0].services_managers.append(server)
    log = case.test_experiment_dir / "logs" / "server" / "server_entrypoint.log"
    write_log(log, START, RUNS, POST_RUN, BADLY.format("server", 1))
    analyzer = OutputAnalyzer(case)

    analyzer.run_tester_analysis({})
    grades = analyzer.run_service_health_analysis()

    assert [(health.service_name, health.status) for health in grades] == [
        ("tester", "healthy"),
        ("server", "failed"),
    ]


def test_a_restarted_tester_that_found_a_violation_is_degraded(tmp_path):
    tester, case = make_case(tmp_path, 1, restart_count=2)
    tester.analyze_outputs.return_value = VIOLATION
    analyzer = OutputAnalyzer(case)

    analyzer.run_tester_analysis({})
    (health,) = analyzer.run_service_health_analysis()

    assert (health.status, note_of(health)) == ("degraded", "violation reported")
    assert health.error_summary == "Docker restarted it 2 times"


@pytest.mark.parametrize("second", ["raises", "no-testers", "never-run"])
def test_a_verdict_excuses_only_the_run_it_was_given_for(tmp_path, second):
    tester, case = make_case(tmp_path, 1)
    tester.analyze_outputs.return_value = VIOLATION
    analyzer = OutputAnalyzer(case)
    if second == "never-run":
        (health,) = analyzer.run_service_health_analysis()
        assert health.status == "failed"
        return
    analyzer.run_tester_analysis({})

    if second == "raises":
        tester.analyze_outputs.side_effect = RuntimeError("no analysis")
    else:
        case.service_managers = []
    analyzer.run_tester_analysis({})
    (health,) = analyzer.run_service_health_analysis()

    assert (health.status, note_of(health)) == ("failed", None)


# ---------------------------------------------------------------------------
# The reports
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("with_jinja", [True, False], ids=["jinja", "basic"])
def test_both_report_writers_show_the_code_with_its_note(tmp_path, with_jinja):
    reason = "The run command ended with exit code 139 (signal 11, SIGSEGV)"
    grades = [
        ServiceHealth("crashed", "iut", exit_code=139, error_summary=reason),
        ServiceHealth("up", "iut", {"runtime": True}),
        ServiceHealth("old", "iut", {"runtime": True}, exit_code=0),
        ServiceHealth("tester", "tester", {"runtime": True}, exit_code=1),
    ]
    entries = [grade.to_dict() for grade in grades]
    entries[2]["exit_note"] = None
    entries[3].update(status="healthy", exit_note="violation reported")
    # A run of an older version has no such key
    del entries[2]["exit_note"]
    analysis = tmp_path / "0_case" / "analysis"
    analysis.mkdir(parents=True)
    (analysis / "service_health.json").write_text(json.dumps(entries))
    reporter = ExperimentReporter(tmp_path, "run")
    if not with_jinja:
        reporter.jinja_env = None

    assert reporter.generate_reports() == {"json": True, "markdown": True}

    report = (tmp_path / "EXPERIMENT_REPORT.md").read_text(encoding="utf-8")
    assert f"| crashed | failed | OK | N/A | 139 | {reason} |" in report
    assert "| up | healthy | OK | 1/1 | N/A | None |" in report
    assert "| old | healthy | OK | 1/1 | 0 | None |" in report
    assert "| tester | healthy | OK | 1/1 | 1 (violation reported) | None |" in report
    summary = json.loads((tmp_path / "experiment_summary.json").read_text())
    notes = {entry["service_name"]: entry["exit_note"] for entry in summary["services"]}
    assert notes == {
        "crashed": None,
        "up": None,
        "old": None,
        "tester": "violation reported",
    }


def test_a_note_without_a_code_is_not_shown():
    assert ServiceHealthSummary("s", "iut", "healthy").exit_code_text == "N/A"
    odd = ServiceHealthSummary("s", "iut", "healthy", exit_code=[1], exit_note=5)
    assert odd.exit_code_text == "[1] (5)"
