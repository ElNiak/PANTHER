"""progress.show_docker_events decides whether a successful build writes a line.

The logger observer writes one line per Docker build that ends: INFO for a
build that succeeded, ERROR for one that failed. With the config's
``progress.show_docker_events`` false, a successful build writes no line,
while a failed build is still logged at ERROR. Each test removes the file
handlers its observer left under its tmp_path.
"""

import logging

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.events.service.events import (
    DockerBuildCompletedEvent,
    DockerBuildFailedEvent,
)
from panther.core.observer.factory import create_logger, get_observer_factory

pytestmark = pytest.mark.usefixtures("no_handler_left")


class _LineRecorder(logging.Handler):
    """Keep the level and message of every line a logger writes."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelno, record.getMessage()))


def _completed_build():
    """Return a Docker build that succeeded."""
    return DockerBuildCompletedEvent(
        service_id="probe_svc",
        service_name="probe_svc",
        image_name="probe_img",
        success=True,
        build_duration=2.5,
    )


def _failed_build():
    """Return a Docker build that failed."""
    return DockerBuildFailedEvent(
        service_id="probe_svc",
        service_name="probe_svc",
        dockerfile_path="/probe/D",
        error_message="BUILD-REASON",
    )


def _recorded_observer(tmp_path, show_docker_events, enable_progress_bar):
    """Build the experiment's logger observer and record its lines.

    Args:
        tmp_path: Folder of the event log file.
        show_docker_events: The config's progress.show_docker_events.
        enable_progress_bar: The config's progress.enable_progress_bar.

    Returns:
        The observer and the recorder of its lines.
    """
    config = GlobalConfig()
    config.progress.show_docker_events = show_docker_events
    config.progress.enable_progress_bar = enable_progress_bar
    try:
        observer = create_logger(
            global_config=config,
            auto_register=False,
            log_level="INFO",
            output_file=str(tmp_path / "event_log.log"),
        )
    finally:
        # The factory keeps the last config it was given: give it the defaults back
        get_observer_factory(GlobalConfig())
    recorder = _LineRecorder()
    observer.logger.addHandler(recorder)
    return observer, recorder


@pytest.mark.parametrize("enable_progress_bar", [True, False])
def test_a_successful_build_writes_no_line_with_docker_events_off(
    tmp_path, enable_progress_bar
):
    """With show_docker_events false only the failed build is logged."""
    observer, recorder = _recorded_observer(
        tmp_path, show_docker_events=False, enable_progress_bar=enable_progress_bar
    )

    observer.on_event(_completed_build())
    observer.on_event(_failed_build())

    assert [level for level, _ in recorder.lines] == [logging.ERROR]
    assert "BUILD-REASON" in recorder.lines[0][1]


def test_a_build_that_did_not_succeed_is_logged_with_docker_events_off(tmp_path):
    """A completed event whose build did not succeed is still a failed build."""
    observer, recorder = _recorded_observer(
        tmp_path, show_docker_events=False, enable_progress_bar=True
    )

    observer.on_event(
        DockerBuildCompletedEvent(
            service_id="probe_svc",
            service_name="probe_svc",
            image_name="probe_img",
            success=False,
            error_message="BUILD-REASON",
        )
    )

    assert [level for level, _ in recorder.lines] == [logging.ERROR]


def test_a_successful_build_writes_its_line_by_default(tmp_path):
    """With the default show_docker_events a successful build is logged at INFO."""
    observer, recorder = _recorded_observer(
        tmp_path, show_docker_events=True, enable_progress_bar=True
    )

    observer.on_event(_completed_build())

    assert len(recorder.lines) == 1
    level, message = recorder.lines[0]
    assert level == logging.INFO
    assert "Docker build completed: probe_svc (probe_img)" in message
