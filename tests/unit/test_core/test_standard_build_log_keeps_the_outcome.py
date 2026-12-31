"""A standard build's log that fails leaves the build's outcome as it was.

The standard (non-Buildx) build is driven through ``DockerBuilder.build_image``
with the Docker client mocked and ``docker buildx`` reported unavailable at
``subprocess.run``. A build log that cannot be opened, written or closed is
logged at WARNING; the build's output still reaches the console, and the
build's own outcome (an image, or ``DockerBuildException``) stands. A failed
build's output also reaches the console when no build log is kept, and the
relay's closing line says the build failed; an output stream that breaks off
during the relay is a WARNING, and ``DockerBuildException`` still follows.
Build output given as a list is read as an iterator over it is, and the list
is left as it was.
"""

import builtins
import errno
import logging
import subprocess
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import docker
import pytest
from docker.errors import BuildError

from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.exceptions.fast_fail import DockerBuildException

SUBPROCESS_RUN = "panther.core.docker_builder.docker_builder.subprocess.run"
DOCKER_MODULE = "panther.core.docker_builder.docker_builder.docker"
# The build log is opened through the module's ``open``.
MODULE_OPEN = "panther.core.docker_builder.docker_builder.open"
REAL_OPEN = builtins.open

BUILD_OUTPUT = [
    {"stream": "Step 1/2 : FROM ubuntu:22.04\n"},
    {"stream": "Step 2/2 : RUN make\n"},
]
FAILED_STEP_LINE = "make: *** [all] Error 2"
BUILD_ERROR = "The command '/bin/sh -c make' returned a non-zero code: 2"
NO_SPACE = OSError(errno.ENOSPC, "No space left on device")


class _Records(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        """Start with no records."""
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        """Keep one record."""
        self.records.append(record)


class _FailingLog:
    """A build log whose writes or close fail as on a full disk."""

    def __init__(self, path, fails):
        """Open the real file at ``path``.

        Args:
            path: The build log's path.
            fails: ``"write"`` or ``"close"``, the call that fails.
        """
        self._file = REAL_OPEN(path, "w")
        self._fails = fails

    def write(self, text):
        """Write ``text``, or fail when writes fail."""
        if self._fails == "write":
            raise NO_SPACE
        return self._file.write(text)

    def close(self):
        """Close the file, then fail when the close fails."""
        self._file.close()
        if self._fails == "close":
            raise NO_SPACE


def _log_open(fault):
    """Return an ``open`` that applies ``fault`` to a build log only.

    Args:
        fault: None for the real file; ``"unopenable"`` to refuse the open;
            ``"write"`` or ``"close"`` for a log whose call of that name fails;
            ``"ascii"`` for the real file in an encoding that holds ASCII only.

    Returns:
        A function with ``open``'s signature; a file that is not a ``.log``
        is opened as usual.
    """

    def fake_open(path, mode="r", *args, **kwargs):
        if not str(path).endswith(".log") or fault is None:
            return REAL_OPEN(path, mode, *args, **kwargs)
        if fault == "ascii":
            return REAL_OPEN(path, mode, *args, **{**kwargs, "encoding": "ascii"})
        if fault == "unopenable":
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return _FailingLog(path, fault)

    return fake_open


def _no_buildx(cmd, *args, **kwargs):
    """Answer a ``docker`` command, with ``docker buildx`` unavailable."""
    if list(cmd[:2]) == ["docker", "buildx"]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no buildx")
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


@pytest.fixture
def build(mock_docker_client, home, tmp_path, monkeypatch):
    """Run one standard build with a mocked client and keep its log records.

    The working directory is ``tmp_path``, where a build log lands when no
    experiment folder is given. ``build.records()`` returns the records of the
    builder's logger and its build output parser's logger, as (level,
    message) pairs; both loggers are set to DEBUG for the build.
    """
    monkeypatch.chdir(tmp_path)
    handler = _Records()
    levels = {}

    def run(fault=None, build_log_file=True, experiment_context=None):
        DockerBuilder.reset_singleton()
        with patch(DOCKER_MODULE) as docker_module:
            docker_module.from_env.return_value = mock_docker_client
            docker_module.errors = docker.errors
            builder = DockerBuilder(
                build_log_file=build_log_file,
                experiment_context=experiment_context,
            )
        for logger in (builder.logger, builder.docker_logger.logger):
            if logger not in levels:
                levels[logger] = logger.level
                logger.addHandler(handler)
            logger.setLevel(logging.DEBUG)
        builder.client.images.get.side_effect = None
        builder.client.images.get.return_value = MagicMock(id="sha256:built")
        dockerfile = tmp_path / "Dockerfile"
        dockerfile.write_text("FROM ubuntu:22.04\nRUN make\n")
        with (
            patch(SUBPROCESS_RUN, side_effect=_no_buildx),
            patch(MODULE_OPEN, side_effect=_log_open(fault), create=True),
        ):
            return builder.build_image(
                impl_name="picoquic",
                version="rfc9000",
                dockerfile_path=dockerfile,
                context_path=tmp_path,
                config={"build_mode": "", "runtime_mode": "minimal"},
            )

    def records():
        return [(record.levelno, record.getMessage()) for record in handler.records]

    run.records = records
    yield run
    for logger, level in levels.items():
        logger.removeHandler(handler)
        logger.setLevel(level)
    DockerBuilder.reset_singleton()


def _messages(build, level):
    """Return the messages ``build`` logged at ``level``."""
    return [message for found, message in build.records() if found == level]


def _fail_the_build(mock_docker_client):
    """Make ``images.build`` fail as the Docker SDK does after a failed RUN step.

    The SDK's ``BuildError`` carries the whole build output, the error chunk
    included, as an iterator.
    """
    mock_docker_client.images.build.side_effect = BuildError(
        BUILD_ERROR,
        iter(
            BUILD_OUTPUT
            + [
                {"stream": FAILED_STEP_LINE + "\n"},
                {"error": BUILD_ERROR, "errorDetail": {"message": BUILD_ERROR}},
            ]
        ),
    )


def test_an_unopenable_build_log_still_builds(build, mock_docker_client):
    """A log that cannot be opened is a WARNING; the build runs and is kept."""
    mock_docker_client.images.build.return_value = (
        MagicMock(id="sha256:built"),
        list(BUILD_OUTPUT),
    )

    tag = build(fault="unopenable")

    assert tag
    mock_docker_client.images.build.assert_called_once()
    assert any(
        message.startswith("Could not open the build log")
        for message in _messages(build, logging.WARNING)
    )
    assert any(" complete." in message for message in _messages(build, logging.INFO))


def test_an_experiment_folder_that_is_a_file_still_builds(
    build, mock_docker_client, tmp_path
):
    """A build log folder that cannot be made is a WARNING; the build is kept."""
    mock_docker_client.images.build.return_value = (
        MagicMock(id="sha256:built"),
        list(BUILD_OUTPUT),
    )
    not_a_folder = tmp_path / "experiment"
    not_a_folder.write_text("")

    tag = build(experiment_context=SimpleNamespace(experiment_dir=not_a_folder))

    assert tag
    mock_docker_client.images.build.assert_called_once()
    assert any(
        message.startswith("Could not open the build log")
        for message in _messages(build, logging.WARNING)
    )


@pytest.mark.parametrize("fault", ["write", "close"])
def test_a_build_log_that_cannot_be_written_keeps_the_build(
    build, mock_docker_client, fault
):
    """A failed write or close is a WARNING; the console keeps every line."""
    mock_docker_client.images.build.return_value = (
        MagicMock(id="sha256:built"),
        list(BUILD_OUTPUT),
    )

    tag = build(fault=fault)

    assert tag
    # The first failed write ends the writes, so one WARNING in all
    assert [
        message
        for message in _messages(build, logging.WARNING)
        if message.startswith("Could not write the build log")
    ] == [ANY]
    info = _messages(build, logging.INFO)
    assert any("Step 2/2" in message for message in info)
    assert any(" complete." in message for message in info)


def test_a_line_the_build_logs_encoding_cannot_hold_is_kept_with_a_mark(
    build, mock_docker_client, tmp_path
):
    """A character the log's encoding cannot hold is written as ``?``."""
    mock_docker_client.images.build.return_value = (
        MagicMock(id="sha256:built"),
        [
            {"stream": "Step 1/2 : FROM ubuntu:22.04\n"},
            {"stream": "Step 2/2 : RUN echo café\n"},
        ],
    )

    assert build(fault="ascii")

    [log] = tmp_path.glob("*.log")
    text = log.read_text(encoding="ascii")
    assert "RUN echo caf?" in text
    assert " complete." in "\n".join(_messages(build, logging.INFO))
    assert not any(
        message.startswith("Error parsing output")
        for message in _messages(build, logging.ERROR)
    )


def test_a_failed_build_keeps_its_output_in_its_log(
    build, mock_docker_client, tmp_path
):
    """A failed build raises DockerBuildException; its log holds its output."""
    _fail_the_build(mock_docker_client)

    with pytest.raises(DockerBuildException) as caught:
        build()

    assert isinstance(caught.value.__cause__, BuildError)
    logs = list(tmp_path.glob("*.log"))
    assert len(logs) == 1
    text = logs[0].read_text()
    assert FAILED_STEP_LINE in text
    assert f"ERROR: {BUILD_ERROR}" in text
    assert not any(
        message.startswith("Error parsing output")
        for message in _messages(build, logging.ERROR)
    )


@pytest.mark.parametrize("fault", ["write", "close"])
def test_a_failed_build_with_an_unwritable_log_raises_its_build_error(
    build, mock_docker_client, fault
):
    """A failed write or close of a failed build's log is a WARNING."""
    _fail_the_build(mock_docker_client)

    with pytest.raises(DockerBuildException):
        build(fault=fault)

    assert any(
        message.startswith("Could not write the build log")
        for message in _messages(build, logging.WARNING)
    )


def test_a_failed_build_with_no_log_relays_its_output(build, mock_docker_client):
    """With the build log off, a failed build's output reaches the console."""
    _fail_the_build(mock_docker_client)

    with pytest.raises(DockerBuildException):
        build(build_log_file=False)

    assert any(
        message.startswith("Error from Building Docker image")
        and BUILD_ERROR in message
        for message in _messages(build, logging.ERROR)
    )
    info = _messages(build, logging.INFO)
    assert any("Step 2/2" in message for message in info)
    # The relay's closing line says the build failed
    assert any(" failed. " in message for message in info)
    assert not any(" complete." in message for message in info)


@pytest.mark.parametrize("build_log_file", [False, True])
def test_a_failed_build_whose_output_breaks_off_raises_its_build_error(
    build, mock_docker_client, build_log_file
):
    """A stream that breaks during the relay is a WARNING; the build error stands."""

    def output_that_breaks_off():
        yield BUILD_OUTPUT[0]
        raise ConnectionError("daemon connection dropped mid-stream")

    mock_docker_client.images.build.side_effect = BuildError(
        BUILD_ERROR, output_that_breaks_off()
    )

    with pytest.raises(DockerBuildException) as caught:
        build(build_log_file=build_log_file)

    assert BUILD_ERROR in str(caught.value)
    assert isinstance(caught.value.__cause__, BuildError)
    relay_warnings = [
        message
        for message in _messages(build, logging.WARNING)
        if message.startswith("Could not relay the output of the failed build")
    ]
    assert relay_warnings == [ANY]
    assert "daemon connection dropped mid-stream" in relay_warnings[0]


@pytest.mark.parametrize("given_as", [list, iter])
def test_build_output_holding_none_is_read_whole_and_left_unchanged(
    build, mock_docker_client, tmp_path, given_as
):
    """A None in the output ends nothing, in a list as in an iterator."""
    output = [BUILD_OUTPUT[0], None, BUILD_OUTPUT[1]]
    # A list is handed over itself, not a copy
    build_logs = output if given_as is list else given_as(output)
    mock_docker_client.images.build.return_value = (
        MagicMock(id="sha256:built"),
        build_logs,
    )

    tag = build()

    assert output == [BUILD_OUTPUT[0], None, BUILD_OUTPUT[1]]
    task = f"Building Docker image '{tag}'"
    [log] = tmp_path.glob("*.log")
    assert log.read_text().splitlines() == [
        f"{task}:Step 1/2 : FROM ubuntu:22.04",
        f"{task}:None",
        f"{task}:Step 2/2 : RUN make",
    ]
    info = _messages(build, logging.INFO)
    assert any("Step 2/2" in message for message in info)
    assert any(f"{task} complete." in message for message in info)
