"""The experiment report tells the truth about a failed run.

A test whose deploy failed leaves no ``analysis_results.json``, and its
``test.log`` holds PANTHER's real ``[ERROR] - module - message`` lines. The
storage observer's ``test.failed`` and ``test.completed`` records in the test
directory then decide the test's status: the newest one wins, a failure wins a
tie, and the record decides over the log's keywords and over a log that cannot
be decoded. The error text stays the first error line of ``test.log`` (the
record's message when the log has none). Given the run's fast-fail handler,
the report says fast-fail was triggered only when the experiment manager
recorded on an enabled handler the error it terminated the run on, naming
that error's severity; the fast-fail lines of the logs do not count. The image
line counts the build logs under ``docker_builds/``, not the compose files.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from omegaconf import OmegaConf

from panther.core.docker_builder import DockerBuilder
from panther.core.exceptions.fast_fail import (
    DockerComposeException,
    FastFailHandler,
    PortConflictException,
)
from panther.core.reporting.experiment_reporter import ExperimentReporter
from panther.core.reporting.status_collector import (
    ExperimentStatus,
    StatusCollector,
    TestStatus,
)

DEPLOY_ERROR = "Docker command failed with return code 1"
TESTER_ERROR = "Tester ivy_client explicitly failed: 3 requirements violated"


def _jsonl(path, records):
    """Write ``records`` to ``path``, one JSON object per line."""
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


def _experiment_dir(tmp_path):
    """Return an experiment directory with fast-fail enabled in its config."""
    experiment_dir = tmp_path / "2026-01-01_00-00-00_deploy"
    experiment_dir.mkdir()
    (experiment_dir / "experiment.log").write_text(
        "2026-01-01 00:00:00 [INFO] - experiment_manager - Starting experiment\n"
        "2026-01-01 00:00:09 [INFO] - experiment_manager - Cleanup done\n"
    )
    (experiment_dir / "experiment_config.yaml").write_text(
        "fast_fail:\n  enabled: true\n"
    )
    return experiment_dir


def _deploy_failed_test(experiment_dir):
    """Write a test directory shaped like a run whose compose up failed."""
    test_dir = experiment_dir / "deploy"
    test_dir.mkdir()
    (test_dir / "test.log").write_text(
        "2026-01-01 00:00:01 [INFO] - test_case - Starting Test: deploy\n"
        "2026-01-01 00:00:05 [ERROR] - environment_management - "
        f"Failed to deploy services: {DEPLOY_ERROR}\n"
    )
    _jsonl(
        test_dir / "error_events.jsonl",
        [
            {
                "event_id": "e1",
                "error_type": "environment.deployment_failed",
                "timestamp": "2026-01-01T00:00:05.100000",
                "severity": "error",
                "details": {"error_message": DEPLOY_ERROR},
            },
            {
                "event_id": "e2",
                "event_type": "test.failed",
                "timestamp": "2026-01-01T00:00:05.200000",
                "severity": "error",
                "error_message": DEPLOY_ERROR,
                "data": {"error_message": DEPLOY_ERROR},
            },
        ],
    )
    _jsonl(
        test_dir / "test_results.jsonl",
        [
            {
                "event_id": "e0",
                "event_type": "test.started",
                "timestamp": "2026-01-01T00:00:01.000000",
                "test_id": "deploy",
            }
        ],
    )
    (test_dir / "docker_compose.yml").write_text("services: {}\n")
    (test_dir / "docker_compose.generated.yml").write_text("services: {}\n")
    builds = test_dir / "docker_builds"
    builds.mkdir()
    for image in ("picoquic", "ivy", "gdb"):
        (builds / f"{image}_latest_buildx.log").write_text("built\n")
    return test_dir


def _terminated_handler():
    """Return an enabled handler that recorded the deploy error it stopped on."""
    handler = FastFailHandler(enabled=True)
    error = DockerComposeException(DEPLOY_ERROR, "docker compose up", 1)
    assert handler.handle_error(error, raise_on_critical=False) is False
    handler.terminating_error = error
    return handler


def test_a_deploy_failure_reads_failed_with_its_error_and_image_builds(tmp_path):
    """The failed test, the failed experiment and the three image builds."""
    experiment_dir = _experiment_dir(tmp_path)
    _deploy_failed_test(experiment_dir)

    summary = StatusCollector(experiment_dir).collect_experiment_summary()

    assert summary.status == ExperimentStatus.FAILED
    assert summary.failed_tests == 1
    (test,) = summary.tests
    assert test.status == TestStatus.FAILED
    assert test.error_message == (
        f"environment_management - Failed to deploy services: {DEPLOY_ERROR}"
    )
    assert summary.resources.docker_images_created == 3


def test_a_recorded_termination_reads_fast_fail_triggered(tmp_path):
    """The handler's recorded termination reaches both reports."""
    experiment_dir = _experiment_dir(tmp_path)
    _deploy_failed_test(experiment_dir)

    results = ExperimentReporter(
        experiment_dir, fast_fail_handler=_terminated_handler()
    ).generate_reports()

    assert results["json"] and results["markdown"]
    report = (experiment_dir / "EXPERIMENT_REPORT.md").read_text(encoding="utf-8")
    assert "❌ Failed" in report
    assert "**Failed**: 1" in report
    assert "Fast-Fail Triggered**: Yes" in report
    assert f"Critical docker_runtime error: {DEPLOY_ERROR}" in report
    assert "Docker Image Builds**: 3" in report
    assert "Docker Images Created" not in report
    data = json.loads((experiment_dir / "experiment_summary.json").read_text())
    assert data["fast_fail"]["triggered"] is True
    assert data["fast_fail"]["error_category"] == "docker_runtime"
    assert data["fast_fail"]["termination_time"] is not None


def test_a_critical_error_without_a_termination_reads_not_triggered(tmp_path):
    """A critical error the run went on after is not a fast-fail termination."""
    experiment_dir = _experiment_dir(tmp_path)
    _deploy_failed_test(experiment_dir)
    handler = FastFailHandler(enabled=True)
    error = DockerComposeException(DEPLOY_ERROR, "docker compose up", 1)
    handler.handle_error(error, raise_on_critical=False)
    # The handler keeps a copy of the error, without its traceback
    kept = handler.critical_error
    assert (type(kept), kept.args, vars(kept)) == (type(error), error.args, vars(error))

    ExperimentReporter(experiment_dir, fast_fail_handler=handler).generate_reports()

    report = (experiment_dir / "EXPERIMENT_REPORT.md").read_text(encoding="utf-8")
    assert "Fast-Fail Triggered**: No" in report
    data = json.loads((experiment_dir / "experiment_summary.json").read_text())
    assert data["fast_fail"]["triggered"] is False


def test_a_passing_test_without_analysis_results_reads_passed(tmp_path):
    """A test.completed record decides over an ERROR noise line in test.log."""
    experiment_dir = _experiment_dir(tmp_path)
    test_dir = experiment_dir / "passing"
    test_dir.mkdir()
    (test_dir / "test.log").write_text(
        "2026-01-01 00:00:01 [INFO] - test_case - Starting Test: passing\n"
        "2026-01-01 00:00:02 [ERROR] - docker_builder - pip warning in build\n"
        "2026-01-01 00:00:08 [INFO] - test_case - Test 'passing' completed "
        "successfully.\n"
    )
    _jsonl(
        test_dir / "test_results.jsonl",
        [
            {
                "event_id": "e0",
                "event_type": "test.started",
                "timestamp": "2026-01-01T00:00:01.000000",
            },
            {
                "event_id": "e1",
                "event_type": "test.completed",
                "timestamp": "2026-01-01T00:00:08.000000",
            },
        ],
    )

    summary = StatusCollector(experiment_dir).collect_experiment_summary()

    (test,) = summary.tests
    assert test.status == TestStatus.PASSED
    assert test.error_message is None
    assert summary.status == ExperimentStatus.COMPLETED


def test_a_tester_failure_keeps_the_tester_line_of_the_log(tmp_path):
    """The log's tester verdict is the error text, not the record's summary."""
    experiment_dir = _experiment_dir(tmp_path)
    test_dir = experiment_dir / "tester"
    test_dir.mkdir()
    (test_dir / "test.log").write_text(
        "2026-01-01 00:00:01 [INFO] - test_case - Starting Test: tester\n"
        f"2026-01-01 00:00:07 [ERROR] - test_case - {TESTER_ERROR}\n"
    )
    _jsonl(
        test_dir / "error_events.jsonl",
        [
            {
                "event_id": "e1",
                "event_type": "test.failed",
                "timestamp": "2026-01-01T00:00:07.500000",
                "error_message": "Tester analysis failed",
            }
        ],
    )

    summary = StatusCollector(experiment_dir).collect_experiment_summary()

    (test,) = summary.tests
    assert test.status == TestStatus.FAILED
    assert test.error_message == f"test_case - {TESTER_ERROR}"


def test_a_failed_record_gives_its_message_when_the_log_has_no_error_line(
    tmp_path,
):
    """With no error-like line in test.log the record's message is the text."""
    experiment_dir = _experiment_dir(tmp_path)
    test_dir = experiment_dir / "quiet"
    test_dir.mkdir()
    (test_dir / "test.log").write_text(
        "2026-01-01 00:00:01 [INFO] - test_case - Starting Test: quiet\n"
    )
    _jsonl(
        test_dir / "error_events.jsonl",
        [
            {
                "event_id": "e1",
                "event_type": "test.failed",
                "timestamp": "2026-01-01T00:00:02.000000",
                "error_message": DEPLOY_ERROR,
            }
        ],
    )

    summary = StatusCollector(experiment_dir).collect_experiment_summary()

    (test,) = summary.tests
    assert test.status == TestStatus.FAILED
    assert test.error_message == DEPLOY_ERROR


def _outcome_records(test_dir, failed_at, completed_at):
    """Write a test.failed and a test.completed record at the given times."""
    _jsonl(
        test_dir / "error_events.jsonl",
        [
            {
                "event_id": "e1",
                "event_type": "test.failed",
                "timestamp": failed_at,
                "error_message": DEPLOY_ERROR,
            }
        ],
    )
    _jsonl(
        test_dir / "test_results.jsonl",
        [
            {
                "event_id": "e2",
                "event_type": "test.completed",
                "timestamp": completed_at,
            }
        ],
    )


@pytest.mark.parametrize(
    ("failed_at", "completed_at", "expected"),
    [
        ("2026-01-01T00:00:02", "2026-01-01T00:00:08", TestStatus.PASSED),
        ("2026-01-01T00:00:08", "2026-01-01T00:00:02", TestStatus.FAILED),
        ("2026-01-01T00:00:05", "2026-01-01T00:00:05", TestStatus.FAILED),
    ],
    ids=["completed-later-passes", "failed-later-fails", "tie-fails"],
)
def test_the_newest_outcome_record_decides(tmp_path, failed_at, completed_at, expected):
    """The newer of a failure and a completion decides; a failure wins a tie."""
    experiment_dir = _experiment_dir(tmp_path)
    test_dir = experiment_dir / "retried"
    test_dir.mkdir()
    (test_dir / "test.log").write_text(
        "2026-01-01 00:00:01 [INFO] - test_case - Starting Test: retried\n"
    )
    _outcome_records(test_dir, failed_at, completed_at)

    (test,) = StatusCollector(experiment_dir).collect_experiment_summary().tests

    assert test.status == expected


def test_a_test_with_records_and_no_log_takes_the_recorded_outcome(tmp_path):
    """A test directory without test.log reads its failure record."""
    experiment_dir = _experiment_dir(tmp_path)
    test_dir = experiment_dir / "no_log"
    test_dir.mkdir()
    _outcome_records(test_dir, "2026-01-01T00:00:08", "2026-01-01T00:00:02")

    (test,) = StatusCollector(experiment_dir).collect_experiment_summary().tests

    assert test.status == TestStatus.FAILED
    assert test.error_message == DEPLOY_ERROR


def test_an_undecodable_log_keeps_the_recorded_failure(tmp_path):
    """A test.log holding bytes that are not UTF-8 leaves the record's verdict."""
    experiment_dir = _experiment_dir(tmp_path)
    test_dir = experiment_dir / "binary"
    test_dir.mkdir()
    (test_dir / "test.log").write_bytes(
        b"2026-01-01 00:00:01 [INFO] - test_case - container said \xff\xfe\n"
    )
    _outcome_records(test_dir, "2026-01-01T00:00:08", "2026-01-01T00:00:02")

    summary = StatusCollector(experiment_dir).collect_experiment_summary()

    (test,) = summary.tests
    assert test.status == TestStatus.FAILED
    assert test.error_message == DEPLOY_ERROR
    assert summary.status == ExperimentStatus.FAILED


def test_an_undecodable_log_still_gives_its_error_line(tmp_path):
    """The log is read past a byte that is not UTF-8: its error line is the text."""
    experiment_dir = _experiment_dir(tmp_path)
    test_dir = experiment_dir / "binary_tester"
    test_dir.mkdir()
    (test_dir / "test.log").write_bytes(
        b"2026-01-01 00:00:01 [INFO] - test_case - container said \xff\xfe\n"
        b"2026-01-01 00:00:07 [ERROR] - test_case - "
        + TESTER_ERROR.encode("utf-8")
        + b"\n"
    )
    _jsonl(
        test_dir / "error_events.jsonl",
        [
            {
                "event_id": "e1",
                "event_type": "test.failed",
                "timestamp": "2026-01-01T00:00:07.500000",
                "error_message": "Tester analysis failed",
            }
        ],
    )

    (test,) = StatusCollector(experiment_dir).collect_experiment_summary().tests

    assert test.status == TestStatus.FAILED
    assert test.error_message == f"test_case - {TESTER_ERROR}"


def test_a_failure_after_the_log_is_read_keeps_the_recorded_failure(tmp_path):
    """A failure after test.log is read leaves the record's verdict and error."""
    experiment_dir = _experiment_dir(tmp_path)
    test_dir = experiment_dir / "bad_time"
    test_dir.mkdir()
    # 30 February matches the timestamp pattern, and strptime refuses it
    (test_dir / "test.log").write_text(
        "2026-02-30 00:00:01 [INFO] - test_case - Starting Test: bad_time\n"
    )
    _outcome_records(test_dir, "2026-01-01T00:00:08", "2026-01-01T00:00:02")

    (test,) = StatusCollector(experiment_dir).collect_experiment_summary().tests

    assert test.status == TestStatus.FAILED
    assert test.error_message == DEPLOY_ERROR


def test_an_interrupted_test_reads_failed_by_its_record(tmp_path):
    """The manager records an interruption as a failure, over the log keyword."""
    experiment_dir = _experiment_dir(tmp_path)
    test_dir = experiment_dir / "interrupted"
    test_dir.mkdir()
    (test_dir / "test.log").write_text(
        "2026-01-01 00:00:01 [INFO] - test_case - Starting Test: interrupted\n"
        "2026-01-01 00:00:03 [INFO] - test_case - aborted by user\n"
    )
    _jsonl(
        test_dir / "error_events.jsonl",
        [
            {
                "event_id": "e1",
                "event_type": "test.failed",
                "timestamp": "2026-01-01T00:00:03.500000",
                "error_message": "Test interrupted",
            }
        ],
    )

    summary = StatusCollector(experiment_dir).collect_experiment_summary()

    (test,) = summary.tests
    assert test.status == TestStatus.FAILED
    assert summary.status == ExperimentStatus.FAILED


def test_a_disabled_handler_with_a_terminating_error_reads_not_triggered(tmp_path):
    """Only an enabled handler's recorded termination reads triggered."""
    experiment_dir = _experiment_dir(tmp_path)
    _deploy_failed_test(experiment_dir)
    handler = _terminated_handler()
    handler.enabled = False

    fast_fail = (
        StatusCollector(experiment_dir, fast_fail_handler=handler)
        .collect_experiment_summary()
        .fast_fail
    )

    assert fast_fail.triggered is False
    assert fast_fail.reason is None


def test_the_reason_names_the_terminating_errors_severity(tmp_path):
    """A HIGH-severity error the run stopped on is not called critical."""
    experiment_dir = _experiment_dir(tmp_path)
    _deploy_failed_test(experiment_dir)
    handler = FastFailHandler(enabled=True)
    handler.terminating_error = PortConflictException(
        "Port 4443 is in use", 4443, "server"
    )

    fast_fail = (
        StatusCollector(experiment_dir, fast_fail_handler=handler)
        .collect_experiment_summary()
        .fast_fail
    )

    assert fast_fail.triggered is True
    assert fast_fail.reason == "High network_setup error: Port 4443 is in use"


def test_given_a_handler_fast_fail_log_lines_do_not_read_triggered(tmp_path):
    """Cascade and test-level fast-fail lines count only without a handler."""
    experiment_dir = _experiment_dir(tmp_path)
    with (experiment_dir / "experiment.log").open("a") as log:
        log.write(
            "2026-01-01 00:00:06 [CRITICAL] - fast_fail - ERROR CASCADE DETECTED: "
            "HIGH: Cascade detected: 2 docker_runtime errors in 300s\n"
        )
    test_dir = _deploy_failed_test(experiment_dir)
    with (test_dir / "test.log").open("a") as log:
        log.write("2026-01-01 00:00:06 [INFO] - test_case - Fast-fail triggered\n")

    with_handler = StatusCollector(
        experiment_dir, fast_fail_handler=FastFailHandler(enabled=True)
    ).collect_experiment_summary()
    without_handler = StatusCollector(experiment_dir).collect_experiment_summary()

    assert with_handler.fast_fail.triggered is False
    assert with_handler.fast_fail.reason is None
    (test,) = with_handler.tests
    assert test.fast_fail_triggered is False
    assert without_handler.fast_fail.triggered is True
    (inferred,) = without_handler.tests
    assert inferred.fast_fail_triggered is True


class _FailingDeploy:
    """A test case whose run fails the way a failed compose up does."""

    def __init__(self, test_dir, name="deploy"):
        self.test_config = SimpleNamespace(name=name)
        self.test_experiment_dir = test_dir

    def run(self):
        raise DockerComposeException(DEPLOY_ERROR, "docker compose up", 1)


@pytest.fixture
def no_docker():
    """Keep cleanup's Docker step away from any daemon."""
    with patch.object(
        DockerBuilder, "get_instance", side_effect=RuntimeError("no Docker here")
    ):
        yield


def _save_global_config(manager):
    """Write experiment_config.yaml's global half, as initialize_experiments does.

    The report's Fast-Fail Enabled line comes from this file; the
    real_experiment_manager fixture never calls initialize_experiments, so
    without it the line reads No whatever the run's setting.
    """
    with open(
        manager.experiment_dir / "experiment_config.yaml", "w", encoding="utf-8"
    ) as config_file:
        config_file.write("# Global Configuration\n")
        config_file.write(OmegaConf.to_yaml(manager.global_config.model_dump()))


def test_a_run_fast_fail_stopped_reports_the_termination(
    real_experiment_manager, no_docker
):
    """The manager's terminating error reaches the report its cleanup writes."""
    manager = real_experiment_manager
    manager.dry_run = False
    assert manager.global_config.fast_fail.enabled is True
    _save_global_config(manager)
    manager.test_cases = [_FailingDeploy(manager.experiment_dir / "deploy")]

    with pytest.raises(Exception, match=DEPLOY_ERROR):
        manager.run_tests()
    manager.cleanup()

    report = (manager.experiment_dir / "EXPERIMENT_REPORT.md").read_text(
        encoding="utf-8"
    )
    assert "Fast-Fail Enabled**: ✅ Yes" in report
    assert "Fast-Fail Triggered**: Yes" in report
    assert "Critical docker_runtime error" in report


def test_a_run_that_went_on_after_a_cascade_reads_not_triggered(
    real_experiment_manager, no_docker
):
    """Fast-fail off, two deploy failures log a cascade, and the run goes on."""
    manager = real_experiment_manager
    manager.dry_run = False
    manager.global_config.fast_fail.enabled = False
    manager.fast_fail_handler.enabled = False
    _save_global_config(manager)
    manager.test_cases = [
        _FailingDeploy(manager.experiment_dir / name, name)
        for name in ("first", "second")
    ]

    assert manager.run_tests() is False
    manager.cleanup()

    log = (manager.experiment_dir / "experiment.log").read_text(encoding="utf-8")
    assert "ERROR CASCADE DETECTED" in log
    report = (manager.experiment_dir / "EXPERIMENT_REPORT.md").read_text(
        encoding="utf-8"
    )
    assert "Fast-Fail Enabled**: ❌ No" in report
    assert "Fast-Fail Triggered**: No" in report
