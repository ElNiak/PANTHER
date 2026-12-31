"""Strace's reports exist although the test ends before the service does.

The service's after-run step writes the summary, and the detailed report when
it is asked for. A tester often ends the test while the service still runs: the
outputs are then collected, and the service's container is killed, before that
step. The real environment gives the service its pre-run lines, its wrapper and
its after-run step; bash runs them in the service's log folder, which stands in
for the container's /app/logs, around a stand-in strace that writes a trace and
goes on running, as a service does.
"""

import errno
import logging
import os
import re
import shutil
import signal
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import psutil
import pytest

from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.events.environment.emitter import EnvironmentEventEmitter
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.analysis.output_analyzer import OutputAnalyzer
from panther.plugins.environments.execution_environment.strace import strace
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)

SERVICE = "server"
LOG = "strace_log_server"
SUMMARY = "strace_summary_server"
DETAILED = "strace_detailed_server"
TRACE = (
    '4242  12:00:00.000001 openat(AT_FDCWD, "/etc/missing", O_RDONLY) = -1 ENOENT '
    "(No such file or directory)\n"
    '4242  12:00:00.000002 sendto(4, "x", 1, 0, NULL, 0) = 1\n'
)
# What the status fallback and the error excerpt look for in the test's log.
STATUS_WORDS = re.compile(
    r"timed out|timeout exceeded|timeout: failed|- error -|- critical -"
    r"|killed by signal|terminated by signal|ERROR|CRITICAL|Exception|Failed|failed"
)
# The pre-run lines ask for the version; only the wrapper passes -o first.
STAND_IN_STRACE = """#!/bin/bash
[ "$1" = -o ] || exit 0
cat "$TRACE_FILE" >> "$2"
[ -z "$GOES_ON" ] || exec sleep 60
"""


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Leave no environment subscribed to the process-wide event manager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


def _wait_until(condition):
    """Wait up to 20 seconds for condition() to hold."""
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, "the awaited state was not reached"
        time.sleep(0.02)


class Traced:
    """One service under a real strace environment, with the test's own steps."""

    def __init__(self, folder, output_name="out", service=SERVICE):
        self.folder = folder
        self.output = folder / output_name
        self.name = service
        self.logs = self.output / "logs" / service
        self.logs.mkdir(parents=True, exist_ok=True)
        self.container = None
        self.records = []
        self.service = SimpleNamespace(
            service_name=service,
            role=ProtocolRole.SERVER,
            run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
            environments={},
            service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
            get_output_patterns=lambda: [],
        )
        self.env = strace.StraceEnvironment(
            StraceConfig(strace_binary="strace", generate_detailed_analysis=True),
            str(self.output),
            "execution_environment",
            "strace",
            EventManager(),
        )
        self.env.setup_environment(
            services_managers=[self.service],
            test_config=MagicMock(spec=TestConfig),
            global_config=GlobalConfig(),
            timestamp="ts1",
            plugin_manager=MagicMock(),
        )
        self.log = self._file("strace_log", "log")
        self.summary = self._file("strace_summary", "txt")
        self.detailed = self._file("strace_detailed", "detailed.txt")
        self.handler = logging.Handler(logging.WARNING)
        self.handler.emit = self.records.append
        self.env.logger.addHandler(self.handler)

    def _file(self, kind, extension):
        return self.logs / f"{self.name}_{kind}_ts1.{extension}"

    def run_container(self, goes_on, stand_ins=()):
        """Start the pre-run lines, the wrapped command and the after-run step.

        Args:
            goes_on: Whether the traced service runs on after its first calls.
            stand_ins: (name, script) of further programs the container finds
                first.
        """
        tools = self.folder / "tools"
        tools.mkdir()
        for name, text in (("strace", STAND_IN_STRACE), *stand_ins):
            (tools / name).write_text(text)
            (tools / name).chmod(0o755)
        trace_file = self.folder / "trace.txt"
        trace_file.write_text(TRACE)
        wrapper_file = f"{self.name}_exec_env_wrappers.txt"
        script = "\n".join(
            [
                *map(str, self.service.run_cmd["pre_run_cmds"]),
                f"wrapper=$(cat {wrapper_file})",
                'bash -c "${wrapper//\\"\\$@\\"/the-service}"',
                *map(str, self.service.run_cmd["post_run_cmds"]),
            ]
        )
        self.container = subprocess.Popen(
            # The log folder is the working folder: a relative path holds no
            # space even when the output folder does.
            ["bash", "-c", script.replace("/app/logs", ".")],
            cwd=self.logs,
            env={
                "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
                "TRACE_FILE": str(trace_file),
                "GOES_ON": "yes" if goes_on else "",
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def run_until_traced(self):
        """Start the container and wait until its service has made its calls."""
        self.run_container(goes_on=True)
        _wait_until(lambda: self.log.exists() and self.log.read_text() == TRACE)

    def kill_container(self):
        """Kill the container's processes, as ``docker compose down`` does."""
        if self.container is not None:
            try:
                os.killpg(self.container.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            self.container.wait()

    def collect(self):
        """Collect the outputs as a run does, by output key."""
        emitter = EnvironmentEventEmitter(EventManager())
        outputs = OutputAnalyzer(
            SimpleNamespace(
                logger=logging.getLogger("test_case"),
                test_name="t1",
                test_experiment_dir=self.output,
                emitter_registry=SimpleNamespace(environment_emitter=emitter),
                environment_plugin_manager=[self.env],
            )
        ).collect_outputs()
        return {key: paths["StraceEnvironment"] for key, paths in outputs.items()}

    def warnings(self):
        """Return the environment's warnings about a report it did not build."""
        return [
            record.getMessage()
            for record in self.records
            if "was not built" in record.getMessage()
        ]

    def left_over(self):
        """Return what the output folder holds beside the logs."""
        return sorted(path.name for path in self.output.iterdir())


@pytest.fixture
def traced(tmp_path):
    """Build traced services; each one's container and log handler end here."""
    built = []

    def build(*args, folder=tmp_path, **kwargs):
        built.append(Traced(folder, *args, **kwargs))
        return built[-1]

    yield build
    for each in built:
        each.kill_container()
        each.env.logger.removeHandler(each.handler)


def _count_after(text, label):
    lines = text.splitlines()
    return int(lines[lines.index(label) + 1])


def _undated(text):
    return re.sub(r"(?m)^Generated at: .+$", "Generated at: a date", text)


def _put_first_on_path(monkeypatch, folder, name, text):
    """Make a script the first program of its name that the host finds."""
    tools = folder / "host-tools"
    tools.mkdir()
    (tools / name).write_text(text)
    (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("output_name", ["out", "out put"])
def test_a_running_services_reports_are_collected(traced, output_name):
    run = traced(output_name)
    before = run.left_over()
    run.run_until_traced()

    outputs = run.collect()

    assert run.container.poll() is None
    assert outputs[LOG] == str(run.log)
    assert outputs.get(SUMMARY) == str(run.summary)
    assert outputs.get(DETAILED) == str(run.detailed)
    summary = run.summary.read_text()
    assert "Strace output file: /app/logs/server_strace_log_ts1.log" in summary
    assert _count_after(summary, "Network system calls:") == 1
    assert _count_after(summary, "File I/O operations:") == 1
    assert summary.splitlines()[-1] == "Analysis complete"
    assert "sendto(4," in run.detailed.read_text()
    assert run.left_over() == before
    assert run.warnings() == []


def test_a_test_that_raised_leaves_the_reports(traced):
    run = traced()
    run.run_until_traced()
    run.kill_container()

    run.env.teardown_environment()

    assert run.summary.exists()
    assert "Analysis complete" in run.summary.read_text()
    assert "=== Network Operations ===" in run.detailed.read_text()


@pytest.mark.parametrize(
    "tool, first_argument",
    [
        # Only the summary's error analysis calls cut.
        ("cut", "-d "),
        # Only the detailed report calls sort with -u.
        ("sort", "-u"),
    ],
)
def test_a_step_killed_half_way_leaves_no_partial_report(traced, tool, first_argument):
    run = traced()
    run.run_container(
        goes_on=False,
        stand_ins=[
            (
                tool,
                f'#!/bin/bash\n[ "$1" = "{first_argument}" ] || '
                f'exec {shutil.which(tool)} "$@"\n: > half-way\nexec sleep 60\n',
            )
        ],
    )
    _wait_until((run.logs / "half-way").exists)
    run.kill_container()

    run.env.teardown_environment()

    assert run.summary.read_text().splitlines()[-1] == "Analysis complete"
    assert "=== Network Operations ===" in run.detailed.read_text()


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes to a file of mode 444")
def test_a_step_whose_last_write_fails_says_so_and_leaves_no_report(traced):
    run = traced()
    # The summary counts four times with wc; after the last, only its closing
    # line is left to write.
    run.run_container(
        goes_on=False,
        stand_ins=[
            (
                "wc",
                "#!/bin/bash\necho call >> wc-calls\n"
                "[ $(grep -c call wc-calls) -lt 4 ] || chmod 444 *_summary_*\n"
                f'exec {shutil.which("wc")} "$@"\n',
            )
        ],
    )
    run.container.wait(timeout=30)

    setup_log = (run.logs / "server_exec_env_setup.log").read_text()
    assert "Failed to generate strace analysis and summary generation" in setup_log
    assert not run.summary.exists()
    assert SUMMARY in run.collect()
    assert run.summary.read_text().splitlines()[-1] == "Analysis complete"


def test_the_host_writes_what_the_after_run_step_writes(traced, tmp_path):
    ended, stopped = tmp_path / "ended", tmp_path / "stopped"
    ended.mkdir()
    stopped.mkdir()
    in_container = traced(folder=ended)
    in_container.run_container(goes_on=False)
    assert in_container.container.wait(timeout=30) == 0
    on_host = traced(folder=stopped)
    on_host.run_until_traced()
    on_host.collect()

    # The stand-in container's /app/logs is its working folder.
    summary = in_container.summary.read_text().replace(" ./server", " /app/logs/server")
    assert _undated(on_host.summary.read_text()) == _undated(summary)
    assert on_host.detailed.read_text() == in_container.detailed.read_text()
    assert list(in_container.logs.glob("*.tmp")) == []


def test_a_report_that_is_there_is_kept(traced):
    run = traced()
    run.log.write_text(TRACE)
    run.summary.write_text("the after-run step's\n")

    outputs = run.collect()
    run.env.teardown_environment()

    assert outputs[SUMMARY] == str(run.summary)
    assert run.summary.read_text() == "the after-run step's\n"


def test_a_report_the_step_finishes_meanwhile_is_kept(traced, tmp_path, monkeypatch):
    run = traced()
    run.log.write_text(TRACE)
    _put_first_on_path(
        monkeypatch,
        tmp_path,
        "bash",
        "#!/bin/sh\n"
        '[ "$TMPDIR" -ef . ] && echo "host $LC_ALL" > report\n'
        f"[ -e '{run.summary}' ] || echo step > '{run.summary}'\n",
    )
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")

    run.collect()

    assert run.summary.read_text() == "step\n"
    # The host's bash runs in the containers' locale, not in the user's, and
    # its programs' temporary files go with the report's folder.
    assert run.detailed.read_text() == "host C\n"


def test_a_link_to_nowhere_in_a_reports_place_is_replaced(traced, tmp_path):
    run = traced()
    run.log.write_text(TRACE)
    run.summary.symlink_to(tmp_path / "nowhere")

    assert SUMMARY in run.collect()

    assert not run.summary.is_symlink()
    assert run.summary.read_text().splitlines()[-1] == "Analysis complete"
    assert not (tmp_path / "nowhere").exists()


def test_the_users_shell_settings_do_not_change_the_reports(
    traced, tmp_path, monkeypatch
):
    plain, set_up = tmp_path / "plain", tmp_path / "set-up"
    plain.mkdir()
    set_up.mkdir()
    expected = traced(folder=plain)
    expected.log.write_text(TRACE)
    expected.collect()
    (tmp_path / "start-up").write_text("sort() { cat; echo sorted; }\n")
    monkeypatch.setenv("BASH_ENV", str(tmp_path / "start-up"))
    monkeypatch.setenv("BASH_FUNC_grep%%", "() { echo found; }")
    monkeypatch.setenv("GREP_OPTIONS", "-n")
    run = traced(folder=set_up)
    run.log.write_text(TRACE)

    run.collect()

    assert _undated(run.summary.read_text()) == _undated(expected.summary.read_text())
    assert run.detailed.read_text() == expected.detailed.read_text()


def test_the_date_line_follows_the_users_time_zone(traced, monkeypatch):
    run = traced()
    run.log.write_text(TRACE)
    monkeypatch.setenv("TZ", "XYZ-3")

    run.collect()

    assert re.search(r"(?m)^Generated at: .+ XYZ ", run.summary.read_text())


def test_the_host_works_in_a_folder_of_the_output_folder(traced, tmp_path, monkeypatch):
    run = traced()
    run.log.write_text(TRACE)
    where = tmp_path / "where.txt"
    _put_first_on_path(
        monkeypatch,
        tmp_path,
        "bash",
        f'#!/bin/sh\ndirname "$(pwd -P)" >> "{where}"\necho built > report\n',
    )

    run.collect()

    # os.replace cannot move a report in from another file system.
    assert where.read_text().splitlines() == [str(run.output.resolve())] * 2
    assert run.summary.read_text() == "built\n"


@pytest.mark.parametrize("kind", ["trace", "empty", "folder", "fifo"])
def test_the_opened_log_is_closed_again(traced, monkeypatch, kind):
    run = traced()
    if kind == "folder":
        run.log.mkdir()
    elif kind == "fifo":
        os.mkfifo(run.log)
    else:
        run.log.write_text(TRACE if kind == "trace" else "")
    opened, still_open = [], []
    open_file, close_file = os.open, os.close

    def open_noted(path, *args, **kwargs):
        descriptor = open_file(path, *args, **kwargs)
        if str(path) == str(run.log):
            opened.append(descriptor)
            still_open.append(descriptor)
        return descriptor

    def close_noted(descriptor):
        if descriptor in still_open:
            still_open.remove(descriptor)
        close_file(descriptor)

    monkeypatch.setattr(os, "open", open_noted)
    monkeypatch.setattr(os, "close", close_noted)

    run.collect()

    assert len(opened) == 2, "one opening for each of the two reports"
    assert still_open == []


@pytest.mark.parametrize("kind", ["fifo", "link"])
def test_what_takes_the_logs_place_after_its_opening_is_not_read(
    traced, tmp_path, monkeypatch, kind
):
    run = traced()
    run.log.write_text(TRACE)
    (tmp_path / "elsewhere").write_text('1  12:00:00 open("a host file")\n' * 5)
    open_file = os.open

    def open_then_swap(path, *args, **kwargs):
        descriptor = open_file(path, *args, **kwargs)
        if str(path) == str(run.log):
            newcomer = tmp_path / "newcomer"
            if kind == "fifo":
                os.mkfifo(newcomer)
            else:
                newcomer.symlink_to(tmp_path / "elsewhere")
            newcomer.replace(run.log)
        return descriptor

    monkeypatch.setattr(os, "open", open_then_swap)

    outputs = run.collect()

    assert run.log.is_symlink() if kind == "link" else run.log.is_fifo()
    assert outputs[SUMMARY] == str(run.summary)
    summary = run.summary.read_text()
    assert _count_after(summary, "File I/O operations:") == 1
    assert _count_after(summary, "Network system calls:") == 1
    # The second report finds the newcomer at its own opening.
    assert not run.detailed.exists()


def test_a_growing_log_is_read_up_to_its_size_at_the_opening(traced, monkeypatch):
    run = traced()
    run.log.write_text(TRACE)
    read_status = os.fstat

    def read_status_then_grow(descriptor):
        status = read_status(descriptor)
        with run.log.open("a") as log:
            log.write(TRACE)
        return status

    monkeypatch.setattr(os, "fstat", read_status_then_grow)

    run.collect()

    assert len(run.log.read_text()) > len(TRACE)
    assert _count_after(run.summary.read_text(), "File I/O operations:") == 1


def test_a_log_cut_after_its_opening_is_read_to_its_new_end(traced, monkeypatch):
    run = traced()
    run.log.write_text(TRACE)
    first_line = TRACE.index("\n") + 1
    read_status = os.fstat

    def read_status_then_cut(descriptor):
        status = read_status(descriptor)
        os.truncate(run.log, first_line)
        return status

    monkeypatch.setattr(os, "fstat", read_status_then_cut)

    run.collect()

    summary = run.summary.read_text()
    assert _count_after(summary, "File I/O operations:") == 1
    assert _count_after(summary, "Network system calls:") == 0
    assert run.warnings() == []


@pytest.mark.parametrize("kind", ["missing", "empty", "link", "folder", "fifo"])
def test_a_log_without_a_trace_gives_no_report(traced, tmp_path, kind):
    run = traced()
    if kind == "empty":
        run.log.write_text("")
    elif kind == "link":
        (tmp_path / "elsewhere").write_text(TRACE)
        run.log.symlink_to(tmp_path / "elsewhere")
    elif kind == "folder":
        run.log.mkdir()
    elif kind == "fifo":
        os.mkfifo(run.log)

    outputs = run.collect()
    run.env.teardown_environment()

    assert SUMMARY not in outputs
    assert not run.summary.exists()
    assert any(
        "Missing registered strace_summary" in record.getMessage()
        for record in run.records
    )
    assert run.warnings() == []


@pytest.mark.parametrize(
    "service",
    [
        "a$(touch${IFS}ran)",
        "a;touch ran",
        "-a",
        "a\n",
        "a/../b",
        "..",
        ".hidden",
    ],
)
def test_a_service_name_that_is_not_plain_gives_no_report(traced, service):
    run = traced(service=service)
    run.log.parent.mkdir(parents=True, exist_ok=True)
    run.log.write_text(TRACE)

    run.collect()
    run.env.teardown_environment()

    assert not run.summary.exists()
    assert list(run.folder.rglob("ran")) == []


def _assert_each_report_is_warned_about_once(run, kind):
    """Collect, tear down, and read one warning for each of the two reports.

    Args:
        run: The traced service.
        kind: The type of the error that each warning names.
    """
    before = run.left_over()

    outputs = run.collect()
    run.env.teardown_environment()

    assert outputs[LOG] == str(run.log)
    assert SUMMARY not in outputs
    assert not run.summary.exists()
    assert run.left_over() == before
    warnings = run.warnings()
    assert len(warnings) == 2
    assert str(run.summary) in warnings[0]
    assert str(run.detailed) in warnings[1]
    assert all(str(run.log) in warning for warning in warnings)
    assert all(warning.endswith(f"({kind})") for warning in warnings)
    assert [w for w in warnings if STATUS_WORDS.search(w)] == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file of mode 000")
def test_an_unreadable_log_is_warned_about(traced):
    run = traced()
    run.log.write_text(TRACE)
    run.log.chmod(0)

    _assert_each_report_is_warned_about_once(run, "PermissionError")


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes in a closed folder")
def test_a_closed_output_folder_is_warned_about(traced):
    run = traced()
    run.log.write_text(TRACE)
    run.output.chmod(0o500)
    try:
        _assert_each_report_is_warned_about_once(run, "PermissionError")
    finally:
        run.output.chmod(0o700)


def test_a_report_that_cannot_be_moved_into_place_is_warned_about(traced, monkeypatch):
    run = traced()
    run.log.write_text(TRACE)

    def refuse(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", refuse)

    _assert_each_report_is_warned_about_once(run, "OSError")


@pytest.mark.parametrize(
    "bash, kind", [("failing", "CalledProcessError"), ("missing", "FileNotFoundError")]
)
def test_a_bash_that_does_not_build_a_report_is_warned_about(
    traced, tmp_path, monkeypatch, bash, kind
):
    run = traced()
    run.log.write_text(TRACE)
    tools = tmp_path / "host-tools"
    tools.mkdir()
    if bash == "failing":
        (tools / "bash").write_text("#!/bin/sh\necho partial > report\nexit 3\n")
        (tools / "bash").chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))

    _assert_each_report_is_warned_about_once(run, kind)

    assert run.log.read_text() == TRACE


def _is_running(process_id):
    try:
        # Where process 1 waits for no child, a killed one stays as a zombie.
        return psutil.Process(process_id).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _put_slow_bash_first(monkeypatch, folder):
    """Make the host's bash one that never ends; return where it notes its ids."""
    started = folder / "started.txt"
    _put_first_on_path(
        monkeypatch,
        folder,
        "bash",
        f'#!/bin/sh\nsleep 60 &\necho "$$ $!" >> "{started}"\nwait\n',
    )
    return started


def _assert_none_is_running(started, calls):
    """Check that each noted bash, and the program it started, has ended.

    On a busy machine a bash can be killed before it notes its ids.
    """
    lines = started.read_text().splitlines()
    assert 1 <= len(lines) <= calls
    process_ids = [int(number) for line in lines for number in line.split()]
    _wait_until(lambda: not any(map(_is_running, process_ids)))


def test_a_report_gets_ten_seconds():
    assert strace.REPORT_TIMEOUT_SECONDS == 10


def test_a_slow_report_is_given_up_with_all_its_processes(
    traced, tmp_path, monkeypatch
):
    run = traced()
    run.log.write_text(TRACE)
    started = _put_slow_bash_first(monkeypatch, tmp_path)
    monkeypatch.setattr(strace, "REPORT_TIMEOUT_SECONDS", 2)

    begun = time.monotonic()
    _assert_each_report_is_warned_about_once(run, "TimeoutExpired")

    assert time.monotonic() - begun < 20
    _assert_none_is_running(started, calls=2)


def _slow_reads_of(monkeypatch, run, seconds, at_most=None):
    """Make each read of the service's log take this long on time.monotonic().

    Args:
        monkeypatch: pytest's fixture.
        run: The traced service.
        seconds: How far each read moves the clock.
        at_most: The most bytes that one read returns, or None for no limit.

    Returns:
        List[int]: Grows by one entry for each read of the log.
    """
    reads = []
    read, clock = os.read, time.monotonic
    log = os.stat(run.log)

    def slow_read(descriptor, size):
        if not os.path.samestat(os.fstat(descriptor), log):
            return read(descriptor, size)
        reads.append(size)
        return read(descriptor, size if at_most is None else at_most)

    monkeypatch.setattr(os, "read", slow_read)
    monkeypatch.setattr(time, "monotonic", lambda: clock() + seconds * len(reads))
    return reads


def test_a_log_that_could_fill_the_disk_is_not_copied(traced, monkeypatch):
    run = traced()
    run.log.write_text(TRACE)
    free = 2 * len(TRACE) - 1
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=free))
    reads = _slow_reads_of(monkeypatch, run, seconds=0)

    _assert_each_report_is_warned_about_once(run, "OSError")

    assert reads == []


def test_a_log_of_half_the_free_disk_is_copied(traced, monkeypatch):
    run = traced()
    run.log.write_text(TRACE)
    free = 2 * len(TRACE)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=free))

    assert SUMMARY in run.collect()

    assert run.warnings() == []


def test_a_copy_that_takes_too_long_is_given_up(traced, monkeypatch):
    run = traced()
    run.log.write_text(TRACE)
    reads = _slow_reads_of(monkeypatch, run, seconds=11, at_most=1)

    _assert_each_report_is_warned_about_once(run, "TimeoutExpired")

    assert len(reads) == 2, "one read for each of the two reports"


def test_the_copy_and_the_lines_share_the_ten_seconds(traced, tmp_path, monkeypatch):
    run = traced()
    run.log.write_text(TRACE)
    started = _put_slow_bash_first(monkeypatch, tmp_path)
    reads = _slow_reads_of(monkeypatch, run, seconds=8)

    begun = time.perf_counter()
    _assert_each_report_is_warned_about_once(run, "TimeoutExpired")

    assert len(reads) == 2
    assert time.perf_counter() - begun < 15
    _assert_none_is_running(started, calls=2)


def test_an_interrupted_build_ends_all_its_processes(traced, tmp_path, monkeypatch):
    run = traced()
    run.log.write_text(TRACE)
    before = run.left_over()
    started = _put_slow_bash_first(monkeypatch, tmp_path)
    wait = subprocess.Popen.wait
    interrupted = []

    def wait_until_interrupted(process, *args, **kwargs):
        if not interrupted:
            _wait_until(lambda: started.exists() and started.read_text())
            interrupted.append(process)
            raise KeyboardInterrupt
        return wait(process, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "wait", wait_until_interrupted)

    with pytest.raises(KeyboardInterrupt):
        run.env.teardown_environment()

    assert run.left_over() == before
    _assert_none_is_running(started, calls=1)
