"""A Docker build step's INFO log line carries a progress bar.

``DockerOutputParser.log_docker_output`` reads the build stream that the Docker
SDK yields; each ``Step N/M`` line is logged at INFO with a bar drawn by
``format_progress_bar``.
"""

import logging

import pytest

from panther.core.docker_builder.utils.docker_output_parser import DockerOutputParser


@pytest.fixture
def info_lines():
    """Collect the INFO messages the parser's logger emits.

    Yields:
        The list the messages are appended to, formatted.
    """
    parser = DockerOutputParser()
    lines = []

    class Collect(logging.Handler):
        def emit(self, record):
            if record.levelno == logging.INFO:
                lines.append(record.getMessage())

    handler = Collect()
    previous = parser.logger.level
    parser.logger.addHandler(handler)
    parser.logger.setLevel(logging.DEBUG)
    try:
        yield parser, lines
    finally:
        parser.logger.removeHandler(handler)
        parser.logger.setLevel(previous)


def test_build_step_logs_a_progress_bar(info_lines):
    """Step 1 of 2 logs a half-filled bar at INFO."""
    parser, lines = info_lines

    parser.log_docker_output([{"stream": "Step 1/2 : RUN make\n"}], task_name="build")

    assert "build [==========----------] 50%: Step 1/2: RUN make" in lines


def test_last_build_step_logs_a_full_bar(info_lines):
    """The last step's bar is full."""
    parser, lines = info_lines

    parser.log_docker_output(
        [
            {"stream": "Step 1/2 : FROM ubuntu:22.04\n"},
            {"stream": "Step 2/2 : COPY . /app\n"},
        ],
        task_name="build",
    )

    assert "build [====================] 100%: Step 2/2: Adding files" in lines
    assert "build [==========----------] 50%: Step 1/2: Setting base image" in lines
