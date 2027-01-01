"""Each docker command's log file keeps every call's output, each under its header.

The executor also keeps a timed-out call's partial output, reports a failed
command once, and a log it cannot write leaves the command's result as it is.
The same holds for the two files execute_with_logging writes for compose up,
and every log is written as UTF-8. A finished command's output is read as
UTF-8 whatever the host's encoding: a byte that is not valid UTF-8 is returned
and logged as U+FFFD, and a failed docker command that printed one still fails
as a docker command. The files of ``docker logs`` and ``docker inspect`` show
placeholders for a container's secrets; the result returned keeps them. What
``docker compose`` prints is masked in its files, in the log lines and in the
error raised, since it quotes a value of its file that it cannot read.
"""

import json
import logging
import re
import subprocess
import threading
import time
from datetime import datetime
from unittest.mock import patch

import pytest

from panther.core.exceptions.fast_fail import DockerComposeException
from panther.plugins.environments.network_environment.mixins.subprocess_executor import (  # noqa: E501
    SubprocessExecutorMixin,
    masked_compose_output,
)

MODULE = "panther.plugins.environments.network_environment.mixins.subprocess_executor"
RUN = f"{MODULE}.subprocess.run"
STAMP = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}"


class LoggingExecutor(SubprocessExecutorMixin):
    """An executor that writes its command logs under one output folder."""

    def __init__(self, output_dir):
        """Keep the logger and the output folder the executor reads."""
        self.logger = logging.getLogger("docker-command-logs-test")
        self.output_dir = str(output_dir)


def run_returning(*outputs):
    """Stand in for subprocess.run, answering each call with the next output."""
    answers = iter(outputs)

    def run(command, **kwargs):
        returncode, stdout, stderr = next(answers)
        return subprocess.CompletedProcess(command, returncode, stdout, stderr)

    return run


def header(command, returncode):
    """Match the line written before one call's output."""
    return re.compile(
        rf"===== {STAMP} \$ {re.escape(command)} \(exit {returncode}\) ====="
    )


def test_docker_logs_file_keeps_every_services_output(tmp_path):
    executor = LoggingExecutor(tmp_path)
    with patch(
        RUN,
        side_effect=run_returning(
            (0, "client says hi\n", ""), (0, "server says hi\n", "")
        ),
    ):
        executor.execute_docker_command(["logs", "ivy_client"], check=False)
        executor.execute_docker_command(["logs", "picoquic_server"], check=False)

    lines = (tmp_path / "logs" / "docker_logs.stdout.log").read_text().splitlines()

    assert len(lines) == 4, lines
    assert header("docker logs ivy_client", 0).fullmatch(lines[0]), lines[0]
    assert lines[1] == "client says hi"
    assert header("docker logs picoquic_server", 0).fullmatch(lines[2]), lines[2]
    assert lines[3] == "server says hi"


def test_compose_stderr_file_keeps_kill_and_down(tmp_path):
    executor = LoggingExecutor(tmp_path)
    with patch(
        RUN,
        side_effect=run_returning(
            (1, "", "kill warning\n"), (0, "", "Container x Removed")
        ),
    ):
        executor.execute_docker_command(["compose", "kill"], check=False)
        executor.execute_docker_command(["compose", "down"], check=False)

    logs = tmp_path / "logs"
    text = (logs / "docker_compose.stderr.log").read_text()
    lines = text.splitlines()

    assert len(lines) == 4, lines
    assert header("docker compose kill", 1).fullmatch(lines[0]), lines[0]
    assert lines[1] == "kill warning"
    assert header("docker compose down", 0).fullmatch(lines[2]), lines[2]
    assert lines[3] == "Container x Removed"
    assert text.endswith("\n")
    assert not (logs / "docker_compose.stdout.log").exists()


def test_docker_logs_stderr_file_keeps_every_services_replayed_stderr(tmp_path):
    executor = LoggingExecutor(tmp_path)
    with patch(
        RUN,
        side_effect=run_returning((0, "", "A-err\n"), (0, "", "B-err\n")),
    ):
        executor.execute_docker_command(["logs", "ivy_client"], check=False)
        executor.execute_docker_command(["logs", "picoquic_server"], check=False)

    logs = tmp_path / "logs"
    lines = (logs / "docker_logs.stderr.log").read_text().splitlines()

    assert len(lines) == 4, lines
    assert header("docker logs ivy_client", 0).fullmatch(lines[0]), lines[0]
    assert lines[1] == "A-err"
    assert header("docker logs picoquic_server", 0).fullmatch(lines[2]), lines[2]
    assert lines[3] == "B-err"
    assert not (logs / "docker_logs.stdout.log").exists()


def test_header_shell_quotes_the_command(tmp_path):
    executor = LoggingExecutor(tmp_path)
    with patch(RUN, side_effect=run_returning((0, "running 0\n", ""))):
        executor.execute_docker_command(
            ["inspect", "-f", "{{.State.Status}} {{.State.ExitCode}}", "svc"],
            check=False,
        )

    log = tmp_path / "logs" / "docker_inspect.stdout.log"
    first = log.read_text().splitlines()[0]

    assert first.endswith(
        "$ docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' svc"
        " (exit 0) ====="
    ), first


def test_one_call_heads_both_of_its_streams_alike(tmp_path):
    executor = LoggingExecutor(tmp_path)
    with patch(RUN, side_effect=run_returning((0, "out\n", "err\n"))):
        executor.execute_docker_command(["logs", "ivy_client"], check=False)

    logs = tmp_path / "logs"
    out = (logs / "docker_logs.stdout.log").read_text().splitlines()
    err = (logs / "docker_logs.stderr.log").read_text().splitlines()

    assert header("docker logs ivy_client", 0).fullmatch(out[0]), out
    assert out == [out[0], "out"]
    assert err == [out[0], "err"]


def test_a_newline_in_the_command_keeps_its_header_on_one_line(tmp_path):
    executor = LoggingExecutor(tmp_path)
    with patch(RUN, side_effect=run_returning((0, "x\n", ""))):
        executor.execute_docker_command(
            ["exec", "svc", "sh", "-c", "echo a\necho b\r"], check=False
        )

    log = tmp_path / "logs" / "docker_exec.stdout.log"
    lines = log.read_text().splitlines()

    assert len(lines) == 2, lines
    assert lines[0].endswith(
        "$ docker exec svc sh -c 'echo a\\necho b\\r' (exit 0) ====="
    ), lines[0]
    assert lines[1] == "x"


def test_an_uncaptured_call_writes_no_command_log(tmp_path):
    executor = LoggingExecutor(tmp_path)
    with patch(RUN, side_effect=run_returning((0, None, None))):
        result = executor.execute_command(
            ["docker", "logs", "ivy_client"],
            capture_output=False,
            check=False,
            log_prefix="docker_logs",
        )

    assert result.returncode == 0
    assert sorted((tmp_path / "logs").glob("docker_logs.*")) == []


class FixedClock:
    """Stand in for the executor's datetime: one local instant, another in UTC."""

    @staticmethod
    def now(tz=None):
        """Return the local instant; asked for a zone, an instant in that zone."""
        if tz is not None:
            return datetime(2000, 1, 1, tzinfo=tz)
        return datetime(2026, 1, 2, 3, 4, 5, 678000)

    @staticmethod
    def utcnow():
        """Return an instant that differs from the local one."""
        return datetime(2000, 1, 1)


def test_header_gives_the_local_time(tmp_path):
    executor = LoggingExecutor(tmp_path)
    with (
        patch(RUN, side_effect=run_returning((0, "hi\n", ""))),
        patch(f"{MODULE}.datetime", FixedClock),
    ):
        executor.execute_docker_command(["logs", "ivy_client"], check=False)

    log = tmp_path / "logs" / "docker_logs.stdout.log"

    assert log.read_text().splitlines()[0] == (
        "===== 2026-01-02T03:04:05.678 $ docker logs ivy_client (exit 0) ====="
    )


class PausingFile:
    """A log file whose every write lands in two halves, with a pause between."""

    def __init__(self, path, mode="r", **options):
        """Open the real file with the options the executor gives."""
        self.real = open(path, mode, **options)

    def __enter__(self):
        """Return the file."""
        return self

    def __exit__(self, *exc):
        """Close the real file."""
        self.real.close()

    def write(self, text):
        """Write the first half, pause, then write the rest."""
        half = len(text) // 2
        self.real.write(text[:half])
        self.real.flush()
        time.sleep(0.1)
        self.real.write(text[half:])
        self.real.flush()


def answer_with_the_service_name(both_ran):
    """Stand in for subprocess.run: two calls return together, each its name."""

    def run(command, **kwargs):
        both_ran.wait(timeout=5)
        return subprocess.CompletedProcess(command, 0, f"{command[-1]} line\n", "")

    return run


def test_two_threads_appending_to_one_log_keep_each_block_whole(tmp_path):
    executor = LoggingExecutor(tmp_path)

    def call(name):
        executor.execute_docker_command(["logs", name], check=False)

    with patch(RUN, side_effect=answer_with_the_service_name(threading.Barrier(2))):
        with patch(f"{MODULE}.open", PausingFile, create=True):
            threads = [
                threading.Thread(target=call, args=(name,))
                for name in ("first", "second")
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

    lines = (tmp_path / "logs" / "docker_logs.stdout.log").read_text().splitlines()

    assert len(lines) == 4, lines
    names = []
    for at in (0, 2):
        block = re.fullmatch(
            rf"===== {STAMP} \$ docker logs (\w+) \(exit 0\) =====", lines[at]
        )
        assert block, lines
        assert lines[at + 1] == f"{block.group(1)} line", lines
        names.append(block.group(1))
    assert sorted(names) == ["first", "second"]


class FirstReadingPauses:
    """Stand in for the executor's datetime: the first reading pauses once taken."""

    def __init__(self):
        """Count the readings; flag the first one."""
        self.first_read = threading.Event()
        self.readings = 0
        self.count_lock = threading.Lock()

    def now(self, tz=None):
        """Return one second later per reading; pause after the first."""
        with self.count_lock:
            self.readings += 1
            reading = self.readings
        stamp = datetime(2026, 1, 2, 3, 4, reading)
        if reading == 1:
            self.first_read.set()
            time.sleep(0.3)
        return stamp


def test_block_times_are_read_under_the_append_lock(tmp_path):
    executor = LoggingExecutor(tmp_path)
    clock = FirstReadingPauses()

    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, f"{command[-1]} line\n", "")

    def call(name):
        executor.execute_docker_command(["logs", name], check=False)

    with patch(RUN, side_effect=run), patch(f"{MODULE}.datetime", clock):
        first = threading.Thread(target=call, args=("first",))
        first.start()
        assert clock.first_read.wait(timeout=5)
        second = threading.Thread(target=call, args=("second",))
        second.start()
        first.join(timeout=10)
        second.join(timeout=10)

    lines = (tmp_path / "logs" / "docker_logs.stdout.log").read_text().splitlines()
    stamps = [line.split(" ")[1] for line in lines if line.startswith("=====")]

    assert len(stamps) == 2, lines
    assert stamps == sorted(stamps), lines


def test_output_that_is_not_utf8_is_returned_and_logged_replaced(tmp_path):
    executor = LoggingExecutor(tmp_path)

    result = executor.execute_command(
        ["sh", "-c", r"printf '\377\376ok\n'; printf 'bad \377\n' >&2"],
        check=False,
        log_prefix="raw",
    )

    logs = tmp_path / "logs"
    out = (logs / "raw.stdout.log").read_text(encoding="utf-8").splitlines()
    err = (logs / "raw.stderr.log").read_text(encoding="utf-8").splitlines()
    assert (result.stdout, result.stderr) == ("\ufffd\ufffdok\n", "bad \ufffd\n")
    assert out[1:] == ["\ufffd\ufffdok"]
    assert err[1:] == ["bad \ufffd"]


def test_a_failed_docker_command_that_prints_a_bad_byte_fails_as_one(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\nprintf 'no space \\377\\n' >&2\nexit 3\n")
    docker.chmod(0o755)
    err = tmp_path / "up.stderr.log"

    with pytest.raises(DockerComposeException) as caught:
        LoggingExecutor(tmp_path).execute_with_logging(
            [str(docker), "compose", "up"], str(tmp_path / "up.stdout.log"), str(err)
        )

    assert "return code 3" in str(caught.value)
    assert err.read_text(encoding="utf-8") == "no space \ufffd\n"


def test_output_is_read_as_utf8_on_a_host_with_another_encoding(tmp_path):
    # subprocess reads text in the host's encoding when it is given none; the
    # stand-in makes that encoding Latin-1, in which every byte is a character
    real_run = subprocess.run

    def run_on_a_latin1_host(command, **options):
        return real_run(command, **{"encoding": "latin-1", **options})

    with patch(RUN, side_effect=run_on_a_latin1_host):
        result = LoggingExecutor(tmp_path).execute_command(
            ["sh", "-c", r"printf '\303\251'"]
        )

    assert result.stdout == "\u00e9"


def test_a_timed_out_calls_partial_output_is_logged(tmp_path):
    executor = LoggingExecutor(tmp_path)

    def run(command, **kwargs):
        raise subprocess.TimeoutExpired(
            command, 10, output=b"partial \xff\n", stderr=b"slow"
        )

    with (
        patch(RUN, side_effect=run),
        pytest.raises(subprocess.TimeoutExpired) as caught,
    ):
        executor.execute_docker_command(["logs", "ivy_client"], timeout=10)

    # The error raised is subprocess's own, with the partial output it carries
    assert (caught.value.stdout, caught.value.stderr) == (b"partial \xff\n", b"slow")
    logs = tmp_path / "logs"
    out = (logs / "docker_logs.stdout.log").read_text(encoding="utf-8").splitlines()
    err = (logs / "docker_logs.stderr.log").read_text(encoding="utf-8").splitlines()

    assert re.fullmatch(
        rf"===== {STAMP} \$ docker logs ivy_client \(timed out after 10 s\) =====",
        out[0],
    ), out
    assert out[1:] == ["partial �"]
    assert err == [out[0], "slow"]


CONSOLE = "+ export API_TOKEN=pa55-hidden\nPORT=4443\n+ srv --password pa55-hidden\n"
MASKED_CONSOLE = "+ export API_TOKEN=<TOKEN>\nPORT=4443\n+ srv --password=<MASKED>\n"


def logged_text(output_dir, name):
    """Return what a log file holds after its header line."""
    return (output_dir / "logs" / name).read_text("utf-8").split("\n", 1)[1]


@pytest.mark.parametrize("program", ["docker", "/usr/local/bin/docker"])
def test_the_docker_logs_files_mask_secrets_and_the_result_does_not(tmp_path, program):
    executor = LoggingExecutor(tmp_path)
    errors = CONSOLE.replace("4443", "4444")
    with patch(RUN, side_effect=run_returning((0, CONSOLE, errors))):
        result = executor.execute_command(
            [program, "logs", "ivy_client"], log_prefix="docker_logs"
        )

    assert (result.stdout, result.stderr) == (CONSOLE, errors)
    assert logged_text(tmp_path, "docker_logs.stdout.log") == MASKED_CONSOLE
    assert logged_text(tmp_path, "docker_logs.stderr.log") == MASKED_CONSOLE.replace(
        "4443", "4444"
    )


def test_the_docker_inspect_file_masks_secrets_and_stays_json(tmp_path):
    # A value with a quote and spaces, and a word the patterns would take with the
    # quote after it: a mask for logs would cut the JSON
    value = 'pa55 "hidden" one'
    entry = {"Env": [f"API_TOKEN={value}", "PORT=4443"], "Cmd": ["log a key update"]}
    inspected = [{"Config": entry}]
    printed = json.dumps(inspected, indent=4) + "\n"
    executor = LoggingExecutor(tmp_path)
    with patch(RUN, side_effect=run_returning((0, printed, ""))):
        result = executor.execute_docker_command(["inspect", "svc"], check=False)

    assert result.stdout == printed
    assert json.loads(logged_text(tmp_path, "docker_inspect.stdout.log")) == [
        {"Config": {**entry, "Env": ["API_TOKEN=<TOKEN>", "PORT=4443"]}}
    ]


def test_the_docker_files_hide_what_takes_in_a_secret_and_an_address(tmp_path):
    executor = LoggingExecutor(tmp_path)
    executor.secret_bearing = {"DSN"}
    console = "+ export DSN=pa55-hidden/x\n+ srv pg://admin:pa55-hidden@db/x\n"
    inspected = [{"Env": ["DSN=pa55-hidden/x", "URL=pg://admin:pa55-hidden@db/x"]}]
    answers = run_returning((0, console, ""), (0, json.dumps(inspected), ""))
    with patch(RUN, side_effect=answers):
        logs = executor.execute_docker_command(["logs", "svc"], check=False)
        executor.execute_docker_command(["inspect", "svc"], check=False)

    assert logs.stdout == console
    assert logged_text(tmp_path, "docker_logs.stdout.log") == (
        "+ export DSN=<REDACTED>\n+ srv pg://<REDACTED>@db/x\n"
    )
    assert json.loads(logged_text(tmp_path, "docker_inspect.stdout.log")) == [
        {"Env": ["DSN=<REDACTED>", "URL=pg://<REDACTED>@db/x"]}
    ]


def test_a_timed_out_docker_logs_call_masks_its_partial_output(tmp_path):
    def run(command, **kwargs):
        raise subprocess.TimeoutExpired(
            command, 10, output=CONSOLE.encode(), stderr=None
        )

    with (
        patch(RUN, side_effect=run),
        pytest.raises(subprocess.TimeoutExpired) as caught,
    ):
        LoggingExecutor(tmp_path).execute_docker_command(["logs", "svc"], timeout=10)

    assert caught.value.stdout == CONSOLE.encode()
    assert logged_text(tmp_path, "docker_logs.stdout.log") == MASKED_CONSOLE


@pytest.mark.parametrize(
    "command",
    [["docker", "ps", "logs"], ["docker", "exec", "s", "env"], ["sh", "logs"]],
)
def test_the_file_of_any_other_command_keeps_what_it_printed(tmp_path, command):
    with patch(RUN, side_effect=run_returning((0, CONSOLE, ""))):
        LoggingExecutor(tmp_path).execute_command(command, log_prefix="other")

    assert logged_text(tmp_path, "other.stdout.log") == CONSOLE


class Records(logging.Handler):
    """Keep every record a logger hands it."""

    def __init__(self):
        """Start with no record."""
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        """Keep the record."""
        self.records.append(record)


def recording_executor(output_dir):
    """An executor whose own logger keeps its records in a Records handler."""
    executor = LoggingExecutor(output_dir)
    executor.logger = logging.Logger("docker-command-records")
    records = Records()
    executor.logger.addHandler(records)
    return executor, records


def test_a_failed_command_logs_its_error_once(tmp_path):
    executor, records = recording_executor(tmp_path)
    with (
        patch(RUN, side_effect=run_returning((3, "", "boom\n"))),
        pytest.raises(DockerComposeException),
    ):
        executor.execute_docker_command(["compose", "down"], check=True)

    errors = [
        record.getMessage()
        for record in records.records
        if record.levelno >= logging.ERROR
    ]

    assert errors == [
        "Command failed with return code 3: docker compose down",
        "Error output: boom\n",
    ]


def test_a_command_log_that_cannot_be_written_leaves_the_result(tmp_path):
    not_a_folder = tmp_path / "not-a-folder"
    not_a_folder.write_text("")
    executor, records = recording_executor(not_a_folder)
    with patch(RUN, side_effect=run_returning((0, "hi\n", ""))):
        result = executor.execute_docker_command(["logs", "ivy_client"], check=False)

    warnings = [
        record.getMessage()
        for record in records.records
        if record.levelno == logging.WARNING
    ]

    assert (result.returncode, result.stdout) == (0, "hi\n")
    assert len(warnings) == 1, warnings
    assert warnings[0].startswith("Could not write the command log docker_logs")


def test_a_command_log_file_that_cannot_be_opened_leaves_the_result(tmp_path):
    # The logs folder exists, but the stdout log's path is a folder, so the
    # open fails, as it does for a full disk or a log file the user cannot write
    (tmp_path / "logs" / "docker_logs.stdout.log").mkdir(parents=True)
    executor, records = recording_executor(tmp_path)
    with patch(RUN, side_effect=run_returning((0, "hi\n", ""))):
        result = executor.execute_docker_command(["logs", "ivy_client"], check=False)

    warnings = [
        record.getMessage()
        for record in records.records
        if record.levelno == logging.WARNING
    ]

    assert (result.returncode, result.stdout) == (0, "hi\n")
    assert len(warnings) == 1, warnings
    assert warnings[0].startswith("Could not write the command log docker_logs")


def test_command_logs_are_opened_as_utf8(tmp_path):
    # The host's own encoding would serve on a UTF-8 host, so the options the
    # executor opens each log with are read
    opened = []

    def recording_open(path, mode="r", **options):
        opened.append((mode, options.get("encoding")))
        return open(path, mode, **options)

    executor = LoggingExecutor(tmp_path)
    with (
        patch(RUN, side_effect=run_returning(*[(0, "out é\n", "err é\n")] * 2)),
        patch(f"{MODULE}.open", recording_open, create=True),
    ):
        executor.execute_docker_command(["logs", "ivy_client"], check=False)
        executor.execute_with_logging(
            ["docker", "compose", "up"],
            str(tmp_path / "up.stdout.log"),
            str(tmp_path / "up.stderr.log"),
        )

    assert opened == [("a", "utf-8"), ("a", "utf-8"), ("w", "utf-8"), ("w", "utf-8")]


def test_a_command_the_utf8_log_cannot_hold_keeps_its_own_outcome(tmp_path):
    # os.fsdecode gives an undecodable byte of a file name as a lone surrogate,
    # which subprocess passes on but UTF-8 cannot encode
    name = b"svc-\xff".decode("utf-8", errors="surrogateescape")
    executor = LoggingExecutor(tmp_path)

    def time_out(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 1, output=b"part", stderr=b"")

    with patch(RUN, side_effect=run_returning((0, "done\n", ""))):
        result = executor.execute_command(["sh", name], check=False, log_prefix="fin")
    with patch(RUN, side_effect=time_out), pytest.raises(subprocess.TimeoutExpired):
        executor.execute_command(["sh", name], timeout=1, log_prefix="to")

    assert result.returncode == 0
    for prefix, outcome in (("fin", "exit 0"), ("to", "timed out after 1 s")):
        first = (tmp_path / "logs" / f"{prefix}.stdout.log").read_text("utf-8")
        assert first.splitlines()[0].endswith(f"$ sh 'svc-\\udcff' ({outcome}) =====")


def test_compose_ups_own_files_keep_a_timed_out_calls_partial_output(tmp_path):
    executor = LoggingExecutor(tmp_path)

    def run(command, **kwargs):
        raise subprocess.TimeoutExpired(
            command, 10, output=b"pulling \xff\n", stderr=b"slow"
        )

    out, err = tmp_path / "up" / "up.stdout.log", tmp_path / "up" / "up.stderr.log"
    with (
        patch(RUN, side_effect=run),
        pytest.raises(subprocess.TimeoutExpired) as caught,
    ):
        executor.execute_with_logging(["docker", "compose", "up"], str(out), str(err))

    assert out.read_text(encoding="utf-8") == "pulling �\n"
    assert err.read_text(encoding="utf-8") == "slow"
    # The timeout raised is subprocess's own, with the output it carried
    assert (caught.value.stdout, caught.value.stderr) == (b"pulling \xff\n", b"slow")


def test_a_timed_out_compose_up_with_no_error_output_leaves_an_empty_file(tmp_path):
    # A real timeout with nothing read from stderr gives stderr=None
    executor = LoggingExecutor(tmp_path)

    def run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 10, output=b"partial", stderr=None)

    out, err = tmp_path / "up.stdout.log", tmp_path / "up.stderr.log"
    with patch(RUN, side_effect=run), pytest.raises(subprocess.TimeoutExpired):
        executor.execute_with_logging(["docker", "compose", "up"], str(out), str(err))

    assert out.read_text(encoding="utf-8") == "partial"
    assert err.read_text(encoding="utf-8") == ""


# Docker Compose's words for a value it cannot read and for a name it does not know
REFUSED = (
    "invalid interpolation format for services.client.environment.{}.\n"
    "You may need to escape any $ with another $.\n{}\n"
)
# The same of Compose with a compose-go older than 1.3: the value as Go quotes it,
# and from its version 1.2 on no full stop at the end
OLD_REFUSED = (
    'invalid interpolation format for services.client.environment.{}: "{}". '
    "You may need to escape any $ with another ${}\n"
)
UNSET = (
    'time="2026-01-01T00:00:00Z" level=warning msg="The \\"{}\\" variable is not '
    'set. Defaulting to a blank string."\n'
)


def compose_errors(value):
    """Return what Compose prints for a password, a plain value and two names."""
    return (
        UNSET.format("er2Zq")
        + UNSET.format("PLAIN_NAME")
        + REFUSED.format("DB_PASSWORD", f"{value}${{Zq")
        + REFUSED.format("MODE", "fast${x")
        + "error while interpolating services.client.environment.DB_PASS: "
        + f"required variable a is missing a value: {value}\n"
    )


SHOWN_ERRORS = (
    UNSET.format("<REDACTED>")
    + UNSET.format("PLAIN_NAME")
    + REFUSED.format("DB_PASSWORD", "<REDACTED>")
    + REFUSED.format("MODE", "fast${x")
    + "error while interpolating services.client.environment.DB_PASS: <REDACTED>"
)


def compose_executor(output_dir):
    """An executor that knows the name in a password, and its records."""
    executor, records = recording_executor(output_dir)
    executor.cut_from_secrets = {"er2Zq"}
    return executor, records


def assert_hidden(raised, records):
    """Check that neither the error raised nor any record holds the password."""
    assert raised.context["stderr"] == SHOWN_ERRORS[-500:]
    messages = [record.getMessage() for record in records.records]
    assert [text for text in messages if "hunter2" in text or "er2Zq" in text] == []
    assert any(SHOWN_ERRORS in text for text in messages), messages


@pytest.mark.parametrize(
    "command", [["docker", "compose"], ["/opt/bin/docker-compose"]]
)
def test_what_compose_quotes_of_a_secret_is_hidden_everywhere(tmp_path, command):
    executor, records = compose_executor(tmp_path)
    printed = compose_errors("hunter2")
    with (
        patch(RUN, side_effect=run_returning((15, "", printed))),
        pytest.raises(DockerComposeException) as caught,
    ):
        executor.execute_command([*command, "down"], log_prefix="docker_compose")

    assert logged_text(tmp_path, "docker_compose.stderr.log") == SHOWN_ERRORS + "\n"
    assert_hidden(caught.value, records)


def test_what_compose_up_quotes_of_a_secret_is_hidden_everywhere(tmp_path):
    executor, records = compose_executor(tmp_path)
    err = tmp_path / "up.stderr.log"
    # The first try writes the file; in the second its place is a folder, so that
    # the whole of it is logged at DEBUG
    folder = tmp_path / "a-folder"
    folder.mkdir()
    for place in (err, folder):
        printed = compose_errors("hunter2")
        with (
            patch(RUN, side_effect=run_returning((15, printed, printed))),
            pytest.raises(DockerComposeException) as caught,
        ):
            executor.execute_with_logging(
                ["docker", "compose", "up"], str(tmp_path / "up.stdout.log"), str(place)
            )
        assert_hidden(caught.value, records)
        records.records.clear()

    assert err.read_text("utf-8") == SHOWN_ERRORS
    assert (tmp_path / "up.stdout.log").read_text("utf-8") == SHOWN_ERRORS


def test_a_timed_out_compose_up_hides_a_secret_in_its_files(tmp_path):
    def run(command, **kwargs):
        raise subprocess.TimeoutExpired(
            command, 10, output=None, stderr=compose_errors("hunter2").encode()
        )

    err = tmp_path / "up.stderr.log"
    executor, _ = compose_executor(tmp_path)
    with patch(RUN, side_effect=run), pytest.raises(subprocess.TimeoutExpired):
        executor.execute_with_logging(
            ["docker", "compose", "up"], str(tmp_path / "up.stdout.log"), str(err)
        )

    assert err.read_text("utf-8") == SHOWN_ERRORS


@pytest.mark.parametrize(
    ("printed", "shown"),
    [
        # A value of several lines, up to the next message
        (
            REFUSED.format("DB_PASSWORD", "a\nhunter2${") + UNSET.format("X"),
            REFUSED.format("DB_PASSWORD", "<REDACTED>") + UNSET.format("X"),
        ),
        # A variable that takes in a secret, and one whose value shows one
        (REFUSED.format("DSN", "hunter2${"), REFUSED.format("DSN", "<REDACTED>")),
        (
            REFUSED.format("OPTS", "--passwd hunter2${ -v"),
            REFUSED.format("OPTS", "--passwd=<MASKED> -v"),
        ),
        # An older Compose puts the value before the advice; the message after it
        # and a value that is no secret stay
        *(
            (
                OLD_REFUSED.format("DB_PASSWORD", value, stop)
                + OLD_REFUSED.format("MODE", "fast${x", stop)
                + UNSET.format("X"),
                OLD_REFUSED.format("DB_PASSWORD", "-", stop).replace(
                    '"-"', "<REDACTED>"
                )
                + OLD_REFUSED.format("MODE", "fast${x", stop)
                + UNSET.format("X"),
            )
            for stop in ("", ".")
            for value in ("hunter2${Zq", 'a \\"hunter2\\" ${\\nhunter2')
        ),
        # For a list of variables the place has no name, but the value has it; the
        # ${ that does not close takes the rest of the line with it
        (
            OLD_REFUSED.format("[]", "DB_PASSWORD=hunter2 ${Zq", "") + "next",
            "invalid interpolation format for services.client.environment.[]: "
            '"DB_PASSWORD=<REDACTED>\nnext',
        ),
        (" Container client  Removed\n", " Container client  Removed\n"),
        ("", ""),
    ],
)
def test_the_text_shown_for_what_compose_prints(printed, shown):
    text = masked_compose_output(printed, {"DSN"}, frozenset())

    assert text.strip() == shown.strip()


@pytest.mark.parametrize(
    "opening",
    ["invalid interpolation format for a", "error while interpolating a"],
)
def test_a_message_that_opens_over_and_over_is_read_in_a_short_time(opening):
    start = time.process_time()
    masked_compose_output(opening * 10_000)

    assert time.process_time() - start < 10


def debug_lines(records):
    """Return the messages of the DEBUG records."""
    return [
        record.getMessage()
        for record in records.records
        if record.levelno == logging.DEBUG
    ]


def test_a_compose_up_file_that_cannot_be_written_leaves_the_result(tmp_path):
    out = tmp_path / "up.stdout.log"
    out.mkdir()
    executor, records = recording_executor(tmp_path)
    with patch(RUN, side_effect=run_returning((0, "started\n", "created\n"))):
        result = executor.execute_with_logging(
            ["docker", "compose", "up"], str(out), str(tmp_path / "up.stderr.log")
        )

    warnings = [
        record.getMessage()
        for record in records.records
        if record.levelno == logging.WARNING
    ]

    assert (result.returncode, result.stdout) == (0, "started\n")
    assert len(warnings) == 1, warnings
    assert warnings[0].startswith(f"Could not write the command output {out}")
    assert (tmp_path / "up.stderr.log").read_text(encoding="utf-8") == "created\n"
    # Only the file written is said to be written
    assert [
        line for line in debug_lines(records) if "Command output written to" in line
    ] == [f"Command output written to: {tmp_path / 'up.stderr.log'}"]


def test_a_compose_up_folder_that_cannot_be_made_leaves_the_result(tmp_path):
    # The stdout file's folder would be made inside a regular file
    blocker = tmp_path / "a-file"
    blocker.write_text("", encoding="utf-8")
    out = blocker / "up.stdout.log"
    executor, records = recording_executor(tmp_path)
    with patch(RUN, side_effect=run_returning((0, "started\n", "created\n"))):
        result = executor.execute_with_logging(
            ["docker", "compose", "up"], str(out), str(tmp_path / "up.stderr.log")
        )

    warnings = [
        record.getMessage()
        for record in records.records
        if record.levelno == logging.WARNING
    ]

    assert (result.returncode, result.stdout) == (0, "started\n")
    assert len(warnings) == 1, warnings
    assert warnings[0].startswith(f"Could not write the command output {out}")
    assert (tmp_path / "up.stderr.log").read_text(encoding="utf-8") == "created\n"


def test_compose_up_files_named_without_a_folder_are_written_in_the_working_folder(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    executor = LoggingExecutor(tmp_path)
    with patch(RUN, side_effect=run_returning((0, "started\n", "created\n"))):
        executor.execute_with_logging(
            ["docker", "compose", "up"], "up.stdout.log", "up.stderr.log"
        )

    assert (tmp_path / "up.stdout.log").read_text(encoding="utf-8") == "started\n"
    assert (tmp_path / "up.stderr.log").read_text(encoding="utf-8") == "created\n"


def test_a_failed_compose_up_whose_stderr_file_cannot_be_written_says_so(
    tmp_path,
):
    # The record keeps its last lines and says the whole is logged at DEBUG
    err = tmp_path / "up.stderr.log"
    err.mkdir()
    stderr = "".join(f"step {number}\n" for number in range(1, 16))
    executor, records = recording_executor(tmp_path)
    with (
        patch(RUN, side_effect=run_returning((1, "", stderr))),
        pytest.raises(DockerComposeException),
    ):
        executor.execute_with_logging(
            ["docker", "compose", "up"], str(tmp_path / "up.stdout.log"), str(err)
        )

    errors = [
        record.getMessage()
        for record in records.records
        if record.levelno == logging.ERROR
    ]

    debugs = [
        record.getMessage()
        for record in records.records
        if record.levelno == logging.DEBUG and "all of it:" in record.getMessage()
    ]

    assert len(errors) == 1, errors
    assert f"({err} could not be written; all of it is logged at DEBUG)" in errors[0]
    assert "all of it in" not in errors[0]
    assert errors[0].endswith("\n".join(f"step {n}" for n in range(6, 16)))
    assert "step 5\n" not in errors[0]
    assert len(debugs) == 1, debugs
    assert debugs[0].endswith(stderr.rstrip())


@pytest.mark.parametrize(
    "program, raised",
    [
        ("/opt/docker-tools/bin/helper", subprocess.CalledProcessError),
        ("docker-credential-helper", subprocess.CalledProcessError),
        ("/usr/local/bin/docker", DockerComposeException),
        ("docker-compose", DockerComposeException),
    ],
)
def test_only_docker_itself_fails_as_a_docker_command(tmp_path, program, raised):
    executor = LoggingExecutor(tmp_path)
    with patch(RUN, side_effect=run_returning((1, "", ""))), pytest.raises(raised):
        executor.execute_command([program, "x"], check=True)


@pytest.mark.parametrize(
    "program, raised",
    [
        ("/opt/docker-tools/bin/helper", subprocess.CalledProcessError),
        ("/usr/local/bin/docker", DockerComposeException),
    ],
)
def test_only_docker_itself_fails_as_a_docker_command_with_log_files(
    tmp_path, program, raised
):
    executor = LoggingExecutor(tmp_path)
    with patch(RUN, side_effect=run_returning((1, "", ""))), pytest.raises(raised):
        executor.execute_with_logging(
            [program, "x"],
            str(tmp_path / "out" / "x.stdout.log"),
            str(tmp_path / "out" / "x.stderr.log"),
        )
