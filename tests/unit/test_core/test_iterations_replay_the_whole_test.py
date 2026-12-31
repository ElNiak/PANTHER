"""A test's ``iterations`` runs the whole test that many times.

Each replay is a test case of its own: its name, folder, saved configuration,
events, times and result. A replay that finds a violation does not keep the
later ones from running. Once the run is over, however it ended, one line per
replayed test says how its replays ended, and the reports say the same; the
counts add up to ``iterations``. A test that runs once gets none of it.

The test cases here are real; only what needs Docker is stood in for.
"""

import json
import logging
import re
import threading

import pytest
import yaml

from panther.config.core.models.experiment import ExperimentConfig
from panther.core.events.experiment.events import ExperimentInitializedEvent
from panther.core.exceptions.experiment_exceptions import TestExecutionError
from panther.core.exceptions.fast_fail import (
    DockerComposeException,
    ResourceExhaustionException,
)
from panther.core.metrics.metrics_collector import MetricsCollector
from panther.core.reporting.status_collector import REPLAYS_NOTE
from panther.core.test_cases.analysis.output_analyzer import OutputAnalyzer
from panther.core.test_cases.test_case_impl import TestCase

NEEDS_DOCKER = (
    "setup_services",
    "prepare_services",
    "setup_environment",
    "deploy_services",
    "execute_steps",
    "validate_assertions",
    "teardown_environment",
)


def _test(name="Handshake", iterations=1):
    """Return the settings of a test with one service."""
    return {
        "name": name,
        "iterations": iterations,
        "network_environment": {"type": "docker_compose"},
        "services": {
            "server": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
            }
        },
    }


def _verdict(passed):
    """Return what the analysis gives for one tester."""
    return {"tester": {"status": "completed", "results": {"passed": passed}}}


def _open_log_files(manager):
    """Return the open log files under the manager's experiment folder."""
    loggers = [logging.root, *logging.root.manager.loggerDict.values()]
    return [
        handler.baseFilename
        for logger in loggers
        for handler in getattr(logger, "handlers", [])
        if isinstance(handler, logging.FileHandler)
        and handler.stream is not None
        and handler.baseFilename.startswith(str(manager.experiment_dir))
    ]


@pytest.fixture
def ran(monkeypatch):
    """Stand in for the Docker phases; list the folders that ran, in order."""
    folders = []
    for phase in NEEDS_DOCKER:
        monkeypatch.setattr(TestCase, phase, lambda self: None)

    def analysis(self, outputs):
        folders.append(self.test_case.test_experiment_dir.name)
        return _verdict(True)

    monkeypatch.setattr(OutputAnalyzer, "collect_outputs", lambda self: {})
    monkeypatch.setattr(OutputAnalyzer, "run_tester_analysis", analysis)
    return folders


@pytest.fixture
def ending(monkeypatch, ran):
    """Return a function that makes the n-th run fail, or raise the error given."""

    def at(number, error=None):
        def analysis(self, outputs):
            ran.append(self.test_case.test_experiment_dir.name)
            if len(ran) == number and error is not None:
                raise error
            return _verdict(len(ran) != number)

        monkeypatch.setattr(OutputAnalyzer, "run_tester_analysis", analysis)

    return at


@pytest.fixture
def manager(real_experiment_manager, no_handler_left):
    """Return a real manager that runs its tests and is cleaned up at the end."""
    real_experiment_manager.dry_run = False
    real_experiment_manager.metrics_collector = None
    yield real_experiment_manager
    real_experiment_manager.cleanup()


def _load(manager, *tests):
    """Give the manager its tests."""
    manager.initialize_experiments(ExperimentConfig(tests=list(tests)))


def _finish(manager):
    """Clean the manager up; return its log, its summary and its report."""
    manager.cleanup()
    folder = manager.experiment_dir
    return (
        (folder / "experiment.log").read_text(encoding="utf-8"),
        json.loads((folder / "experiment_summary.json").read_text(encoding="utf-8")),
        (folder / "EXPERIMENT_REPORT.md").read_text(encoding="utf-8"),
    )


def _folders(manager):
    return [case.test_experiment_dir.name for case in manager.test_cases]


def test_each_replay_is_a_test_case_with_a_folder_of_its_own(manager, ran):
    """The number ahead of a folder's name stays the test's place in the file."""
    _load(manager, _test("First"), _test("Second", 3), _test("Third"))

    assert [case.test_config.name for case in manager.test_cases] == [
        "First",
        "Second replay 1 of 3",
        "Second replay 2 of 3",
        "Second replay 3 of 3",
        "Third",
    ]
    assert _folders(manager) == [
        "0_First",
        "1_Second_replay_1_of_3",
        "1_Second_replay_2_of_3",
        "1_Second_replay_3_of_3",
        "2_Third",
    ]

    assert manager.run_tests() is True

    assert ran == _folders(manager)
    assert (manager.passed_test_count, manager.failed_test_count) == (5, 0)


def test_a_test_case_knows_which_replay_it_is(manager, ran):
    """A service manager holds its test case, and reads the number there."""
    _load(manager, _test("Once"), _test("Often", 2))

    assert [(c.replay_number, c.replay_count) for c in manager.test_cases] == [
        (1, 1),
        (1, 2),
        (2, 2),
    ]


def test_the_saved_files_replay_the_test_no_more_often_than_asked(manager, ran):
    """The experiment's file keeps the 2; the test in a replay's file says 1."""
    _load(manager, _test("Often", 2))
    manager.run_tests()

    saved = [
        yaml.safe_load(
            (case.test_experiment_dir / "test_config.yaml").read_text(encoding="utf-8")
        )["tests"]
        for case in manager.test_cases
    ]
    assert [(test["name"], test["iterations"]) for [test] in saved] == [
        ("Often replay 1 of 2", 1),
        ("Often replay 2 of 2", 1),
    ]
    whole = yaml.safe_load(
        (manager.experiment_dir / "experiment_config.yaml").read_text(encoding="utf-8")
    )
    text = json.dumps(whole)
    assert '"iterations": 2' in text
    assert "replay 1 of 2" not in text


def test_the_longest_name_that_is_let_through_has_its_folders(manager, ran):
    """Each character of a name is one byte of the folder's name."""
    longest = "ä" * (255 - len("0_") - len(" replay 01 of 10"))
    _load(manager, _test(longest, 10))

    assert {len(name.encode()) for name in _folders(manager)} == {255}
    with pytest.raises(ValueError, match="Test name too long to replay"):
        ExperimentConfig(tests=[_test(longest + "ä", 10)])


def test_the_mark_of_a_replay_is_in_no_saved_file(manager, ran):
    _load(manager, _test("Often", 2))
    manager.run_tests()

    files = [f for f in manager.experiment_dir.rglob("*.yaml") if f.is_file()]
    assert len(files) >= 3
    for file in files:
        assert "replay_ending" not in file.read_text(encoding="utf-8"), file


def test_a_configuration_loaded_twice_has_all_its_runs_counted(manager, ran, ending):
    """Its test cases are added to those that are there, and all of them run."""
    ending(6)
    experiment = ExperimentConfig(tests=[_test("Once"), _test("Often", 3)])
    manager.initialize_experiments(experiment)
    manager.initialize_experiments(experiment)

    manager.run_tests()

    assert (manager.passed_test_count, manager.failed_test_count) == (7, 1)
    [counts] = manager.replay_results()
    assert str(counts) == "5 of 6 replays passed, 1 failed"


def test_two_configurations_in_one_manager_are_counted_apart(manager, ran, ending):
    ending(4)
    _load(manager, _test("Often", 2))
    _load(manager, _test("First"), _test("Often", 3))

    manager.run_tests()

    assert [str(counts) for counts in manager.replay_results()] == [
        "2 of 2 replays passed",
        "2 of 3 replays passed, 1 failed",
    ]


def test_a_violation_keeps_no_later_replay_from_running(manager, ran, ending):
    """The line, the summary and the report name the same counts."""
    ending(2)
    _load(manager, _test("Often", 3), _test("Once"))

    assert manager.run_tests() is True

    assert len(ran) == 4
    assert (manager.passed_test_count, manager.failed_test_count) == (3, 1)
    log, summary, report = _finish(manager)
    assert "Test 'Often': 2 of 3 replays passed, 1 failed" in log
    assert "Test 'Once'" not in log
    assert summary["replays"] == [
        {
            "test": "Often",
            "replays": 3,
            "passed": 2,
            "failed": 1,
            "interrupted": 0,
            "not_run": 0,
        }
    ]
    assert f"## Replays\n{REPLAYS_NOTE}\n\n- **Often**: 2 of 3 replays pas" in report
    assert summary["tests"]["total"] == 4


def test_a_test_that_runs_once_is_reported_as_before(manager, ran):
    """No line, no part of the report and no key of the summary is added."""
    _load(manager, _test("Once"), _test("Twin"))
    configured = list(manager.experiment_config.tests)
    manager.run_tests()

    assert [case.test_config for case in manager.test_cases] == configured
    assert all(c.test_config is t for c, t in zip(manager.test_cases, configured))
    log, summary, report = _finish(manager)
    assert "replay" not in log
    assert "replays" not in summary
    assert "eplay" not in report


@pytest.mark.parametrize(
    ("error", "line"),
    [
        (KeyboardInterrupt(), "1 of 5 replays passed, 1 interrupted, 3 not run"),
        (SystemExit(143), "1 of 5 replays passed, 1 interrupted, 3 not run"),
    ],
    ids=["Ctrl-C", "SIGTERM"],
)
def test_a_stop_in_a_replay_accounts_for_every_replay(
    manager, ran, ending, error, line
):
    ending(2, error)
    _load(manager, _test("Often", 5))

    with pytest.raises(type(error)):
        manager.run_tests()

    assert len(ran) == 2
    log, summary, report = _finish(manager)
    assert f"Test 'Often': {line}\n" in log.replace("\x1b[0m", "")
    assert f"- **Often**: {line}\n" in report
    [counts] = summary["replays"]
    assert (counts["interrupted"], counts["not_run"]) == (1, 3)
    # What the sentence above the counts says of the other sections
    assert REPLAYS_NOTE in report
    assert (summary["tests"]["failed"], summary["tests"]["unknown"]) == (1, 3)
    assert "### ❌ Failed/Problem Tests (4)" in report


def test_a_fast_fail_in_a_replay_ends_the_run_as_for_any_test(manager, ran, ending):
    ending(2, DockerComposeException("compose is gone", "docker compose up", 1))
    _load(manager, _test("Often", 4), _test("Later", 2))

    with pytest.raises(TestExecutionError):
        manager.run_tests()

    log, summary, _ = _finish(manager)
    assert "Test 'Often': 1 of 4 replays passed, 1 failed, 2 not run" in log
    assert "Test 'Later': 0 of 2 replays passed, 2 not run" in log
    assert len(summary["replays"]) == 2


def test_an_error_without_fast_fail_ends_its_own_replay_only(manager, ran, ending):
    ending(2, DockerComposeException("compose is gone", "docker compose up", 1))
    manager.fast_fail_handler.enabled = False
    _load(manager, _test("Often", 4))

    manager.run_tests()

    log, _, _ = _finish(manager)
    assert "Test 'Often': 3 of 4 replays passed, 1 failed" in log
    assert "not run" not in log


def test_an_error_of_an_unforeseen_type_is_a_failed_replay(manager, ran, monkeypatch):
    """A test case hands on errors of its own types; this one is of none."""
    plain = TestCase.run

    def run(self):
        plain(self)
        if len(ran) == 2:
            raise LookupError("no such entry")

    monkeypatch.setattr(TestCase, "run", run)
    _load(manager, _test("Often", 4))

    manager.run_tests()

    log, _, _ = _finish(manager)
    assert "Test 'Often': 3 of 4 replays passed, 1 failed" in log
    assert "not run" not in log


def test_a_low_disk_leaves_the_later_replays_not_run(manager, ran, monkeypatch):
    low = ResourceExhaustionException("disk is low", "disk", "1 GB", "5 GB")
    monkeypatch.setattr(
        manager, "_take_low_disk", lambda case: low if len(ran) == 2 else None
    )
    _load(manager, _test("Often", 4))

    with pytest.raises(TestExecutionError):
        manager.run_tests()

    log, _, _ = _finish(manager)
    assert "Test 'Often': 2 of 4 replays passed, 2 not run" in log


def test_an_interrupt_after_a_counted_replay_keeps_its_outcome(
    manager, ran, monkeypatch
):
    """The replay passed; the interrupt comes while its result is counted."""

    def stop(outcome):
        raise KeyboardInterrupt

    monkeypatch.setattr(manager, "_record_test_metric", stop)
    _load(manager, _test("Often", 3))

    with pytest.raises(KeyboardInterrupt):
        manager.run_tests()

    log, summary, _ = _finish(manager)
    assert "Test 'Often': 1 of 3 replays passed, 2 not run" in log
    [counts] = summary["replays"]
    ended = ("passed", "failed", "interrupted", "not_run")
    assert sum(counts[how] for how in ended) == counts["replays"]


def test_a_dry_run_counts_the_replays_and_reports_no_outcome(manager, ran):
    manager.dry_run = True
    _load(manager, _test("Often", 3))

    assert manager.run_tests() is True

    assert ran == []
    log, summary, report = _finish(manager)
    assert "Would execute 3 test cases" in log
    assert "replays passed" not in log
    assert "replays" not in summary
    assert "## Replays" not in report


def test_the_initialized_event_counts_the_replays(manager, ran):
    """It agrees with the event that follows once the test cases are made."""
    events = []

    class Recorder:
        def on_event(self, event):
            if isinstance(event, ExperimentInitializedEvent):
                events.append(event)

    recorder = Recorder()
    manager.event_manager.register_observer(recorder)
    try:
        _load(manager, _test("Often", 3), _test("Once"))
    finally:
        manager.event_manager.unregister_observer(recorder)

    assert [event.data["config"]["test_count"] for event in events] == [4]


def test_replays_of_names_alike_as_folders_stay_apart(manager, ran):
    """Two names that differ only in characters a folder name replaces."""
    _load(manager, _test("A/b", 2), _test("A b", 2), _test("A b replay 1 of 3"))
    manager.run_tests()

    folders = _folders(manager)
    assert folders[:4] == [
        "0_A_b_replay_1_of_2",
        "0_A_b_replay_2_of_2",
        "1_A_b_replay_1_of_2",
        "1_A_b_replay_2_of_2",
    ]
    assert len(set(folders)) == len(ran) == 5
    log, _, _ = _finish(manager)
    assert "Test 'A/b': 2 of 2 replays passed" in log
    assert "Test 'A b': 2 of 2 replays passed" in log


def test_a_replays_records_hold_nothing_of_another(manager, ran, tmp_path):
    """Its events, its log and its time are its own."""
    collector = MetricsCollector(
        experiment_name="replays", output_dir=str(tmp_path / "metrics")
    )
    manager.metrics_collector = collector
    _load(manager, _test("Often", 3))
    manager.run_tests()

    for number, case in enumerate(manager.test_cases, start=1):
        files = [f for f in case.test_experiment_dir.rglob("*") if f.is_file()]
        assert "events.jsonl" in [file.name for file in files]
        for file in files:
            text = file.read_text(encoding="utf-8", errors="replace")
            for other in {1, 2, 3} - {number}:
                assert f"replay {other} of 3" not in text, file
                assert f"replay_{other}_of_3" not in text, file
        log = (case.test_experiment_dir / "test.log").read_text(encoding="utf-8")
        assert log.count("completed successfully") == 1
    timed = str(vars(collector))
    for number in (1, 2, 3):
        assert f"test_case_Often replay {number} of 3" in timed


def test_the_open_log_files_do_not_grow_with_the_replays(manager, ran, monkeypatch):
    """Each test case logs to files of its own, which stay open otherwise."""
    counts = []
    plain = TestCase.run

    def run(self):
        counts.append(len(_open_log_files(manager)))
        return plain(self)

    monkeypatch.setattr(TestCase, "run", run)
    _load(manager, _test("Often", 12))
    assert not [f for f in _open_log_files(manager) if f.endswith("test.log")]

    manager.run_tests()

    assert len(counts) == 12
    # The run's own first lines come before the first replay
    assert max(counts[1:]) == counts[1] <= counts[0]
    for case in manager.test_cases:
        text = (case.test_experiment_dir / "test.log").read_text(encoding="utf-8")
        assert "Starting Test: Often replay" in text
        assert "completed successfully" in text


def test_a_thread_of_an_ended_replay_still_writes_its_log(manager, ran):
    """A monitor may outlive its test, and write while the files are closed."""
    _load(manager, _test("Often", 6))
    first = manager.test_cases[0]
    stop, written = threading.Event(), []

    def monitor():
        while not stop.is_set() or len(written) < 200:
            first.logger.info("late line %d.", len(written))
            written.append(1)

    thread = threading.Thread(target=monitor)
    thread.start()
    try:
        manager.run_tests()
    finally:
        stop.set()
        thread.join(timeout=60)

    assert not thread.is_alive()
    text = (first.test_experiment_dir / "test.log").read_text(encoding="utf-8")
    # One reading of the file: the thread can write 100,000 lines and more
    found = {int(n) for n in re.findall(r"late line (\d+)\.", text)}
    assert set(range(len(written))) - found == set()
