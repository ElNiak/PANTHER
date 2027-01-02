"""A ``kill`` or a hang-up of ``panther run`` cleans up as its Ctrl-C does.

A SIGTERM or SIGHUP that reaches the command ends it with ``SystemExit``, so
the running test's containers go, a running image build is killed, the report
is written, and the exit status is 143 or 129. Once a stop has begun, by either
signal or by Ctrl-C, a later SIGTERM or SIGHUP changes nothing, and Ctrl-C ends
the clean-up. A signal that was ignored when the command started stays ignored,
the command takes signals on the main thread only, and it gives each one back.

Each run is a child process that gets real signals. The command, the experiment
manager, the test case and the Docker Compose environment are the real ones; the
phases before the teardown, docker, and the check of the plugins are replaced.
Files order the signals: the child writes one when its test runs and one when
its ``docker compose down`` starts, and that ``down`` ends only once the child
has received every signal the case sends.
"""

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

import panther
from panther.cli.commands.run import run

INT, TERM, HUP = signal.SIGINT, signal.SIGTERM, signal.SIGHUP
#: How many seconds a child may last; it ends itself then
LIMIT = 150
CANCELLED = "⚠️  Operation cancelled by user"
TEARDOWN_LINE = "⚠️  Teardown of test 'first test' (DockerComposeEnvironment) failed: "

# The child: its folder and its case, as JSON, are its arguments
CHILD = '''
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

work, case = Path(sys.argv[1]), json.loads(sys.argv[2])
# Nothing outlives the case's time limit, whatever becomes of its parent
signal.alarm(case["limit"])
# A terminal's standard output is written line by line
sys.stdout.reconfigure(line_buffering=True)
if case["refused"] or case["closed"]:
    # The progress bar draws, and ends its line, on a terminal only
    sys.stdout.isatty = lambda: True

# What the parent's own caller ignores, its children would ignore too
ORIGINAL = {
    "SIGINT": signal.default_int_handler,
    "SIGTERM": signal.SIG_DFL,
    "SIGHUP": signal.SIG_DFL,
}
ORIGINAL.update(dict.fromkeys(case["ignored"], signal.SIG_IGN))
if case["own_handler"]:
    ORIGINAL["SIGTERM"] = lambda signum, frame: mark("called")
for name, handler in ORIGINAL.items():
    signal.signal(getattr(signal, name), handler)

# One byte arrives here for each signal that a Python handler gets
wake_up, written = os.pipe()
for end in (wake_up, written):
    os.set_blocking(end, False)
signal.set_wakeup_fd(written)

import panther
from panther.cli.core import main as cli_main
from panther.core.docker_builder.docker_builder import _StreamedBuildCommand
from panther.core.experiment_manager import ExperimentManager
from panther.core.test_cases.test_case_impl import TestCase
from panther.core.utils.log_statistics_collector import LogStatisticsCollector
from panther.core.utils.log_statistics_display import display_manager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.utils import (
    NetworkEnvironmentUtils,
    RemovedResourceCounts,
)
from panther.plugins.plugin_manager import PluginManager


def mark(name, text=""):
    """Write a file whole, so that a reader never meets half of it."""
    (work / (name + ".part")).write_text(text)
    (work / (name + ".part")).rename(work / name)


def untouched():
    """Return which signals have the handler they had before the command."""
    return {
        name: signal.getsignal(getattr(signal, name)) == handler
        for name, handler in ORIGINAL.items()
    }


def wait_for(condition):
    while not condition():
        time.sleep(0.02)


def the_test_runs(self):
    if case["display"]:
        holder = getattr(signal.getsignal(signal.SIGTERM), "__self__", None)
        assert holder is display_manager.get_display("experiment")
    if case["refused"]:
        # As a terminal that is gone: nothing more can be written
        gone = os.open(os.devnull, os.O_RDONLY)
        os.dup2(gone, 1)
        os.dup2(gone, 2)
    if case["closed"]:
        sys.stdout.close()
    try:
        # In the block, since the parent's signal may follow it at once
        mark("running")
        if case["exits_with"] is not None:
            raise SystemExit(case["exits_with"])
        wait_for((work / "go").exists)
    except SystemExit:
        if case["hung_up_again"]:
            os.kill(os.getpid(), signal.SIGHUP)
        raise


def an_image_is_built(self):
    if case["build"]:
        # The shell's own child holds the output too, as a docker plugin may;
        # both hold the parent's pipe
        script = "exec 9>build-is-there; sleep %d & echo $$; wait" % case["limit"]
        build = _StreamedBuildCommand(["sh", "-c", script], str(work), 600)
        for line in build.lines():
            mark("running", line)


class Docker:
    received = 0

    def execute_docker_command(self, docker_args, **_kwargs):
        if "down" in docker_args:
            mark("down-started")
            wait_for(self.every_signal_arrived)
            mark("down-finished")
        return subprocess.CompletedProcess(docker_args, 0, "", "")

    def every_signal_arrived(self):
        try:
            self.received += len(os.read(wake_up, 100))
        except BlockingIOError:
            pass
        return self.received >= case["signals"]


def an_environment_is_up(self):
    environment = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(self.test_experiment_dir),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=self.event_manager,
    )
    environment.services_managers = [
        SimpleNamespace(service_name="server", environments={})
    ]
    environment.initialize(None, self.test_experiment_dir, self.event_manager, None)
    environment.lifecycle_manager.docker_executor = Docker()
    environment.lifecycle_manager.port_manager = None
    environment.output_manager.docker_executor = Docker()
    Path(environment.lifecycle_manager.config_file_path).write_text(
        "services:\\n  server:\\n    image: picoquic:latest\\n"
    )
    self.environment_plugin_manager.append(environment)


def a_display_starts(self):
    display = display_manager.create_display(
        "experiment", LogStatisticsCollector(), interval=60
    )
    assert display.start_display()


def the_plugins_are_right(self, _experiment_config):
    mark("untouched", json.dumps(untouched()))
    return True, []


phases = {
    "setup_services": lambda self: None,
    "prepare_services": an_image_is_built,
    "setup_environment": an_environment_is_up,
    "deploy_services": lambda self: None,
    "execute_steps": the_test_runs,
    "validate_assertions": lambda self: None,
    "_run_tester_analysis": lambda self: True,
}
for name, stand_in in phases.items():
    setattr(TestCase, name, stand_in)
NetworkEnvironmentUtils.cleanup_docker_resources = staticmethod(
    lambda **_kwargs: RemovedResourceCounts()
)
PluginManager.validate_experiment_plugins = the_plugins_are_right
if case["display"]:
    ExperimentManager._setup_log_statistics = a_display_starts
if case["killed_at_the_end"]:
    echo = cli_main.click.echo

    def killed_while_it_cancels(message=None, *args, **kwargs):
        if "Operation cancelled" in str(message):
            os.kill(os.getpid(), signal.SIGTERM)
        echo(message, *args, **kwargs)

    cli_main.click.echo = killed_while_it_cancels
if case["late"]:
    late, calls_before = case["late"]
    set_handler = signal.signal

    def set_while_a_signal_arrives(signum, handler):
        global calls_before
        if handler == ORIGINAL[signal.Signals(signum).name]:
            calls_before -= 1
            if calls_before == -1:
                for name in late:
                    os.kill(os.getpid(), getattr(signal, name))
        return set_handler(signum, handler)

    signal.signal = set_while_a_signal_arrives

sys.argv = ["panther", "run", "--config", str(work / "one_test.yaml")]
sys.argv += ["--output-dir", str(work / "out"), *case["options"]]
returned = []
if case["thread"]:
    command = threading.Thread(target=lambda: returned.append(cli_main.main()))
    command.start()
    command.join()
else:
    returned.append(cli_main.main())
mark(
    "result",
    json.dumps(
        {
            "panther": panther.__file__,
            "returned": returned[0],
            "untouched": untouched(),
        }
    ),
)
sys.exit(returned[0])
'''

# A signal just before the command notes that the handlers go back, and a second
# one from the first call that puts one back. The two signals are its arguments
AT_THE_END = """
import signal
import sys
import types
from pathlib import Path

import panther

first, second = (getattr(signal, name) for name in sys.argv[1:])
path = Path(panther.__file__).parent / "cli" / "commands" / "run.py"
source = path.read_text(encoding="utf-8")
note = "            going_back = True\\n"
assert source.count(note) == 1
source = source.replace(note, "            at_the_end()\\n" + note)
command = types.ModuleType("run_with_a_signal_at_the_end")
command.at_the_end = lambda: signal.raise_signal(first)
exec(compile(source, str(path), "exec"), vars(command))

ORIGINAL = {
    signal.SIGINT: signal.default_int_handler,
    signal.SIGTERM: signal.SIG_DFL,
    signal.SIGHUP: signal.SIG_DFL,
}
for signum, handler in ORIGINAL.items():
    signal.signal(signum, handler)
set_handler = signal.signal
still_to_come = []


def set_while_a_signal_arrives(signum, handler):
    if still_to_come and handler == ORIGINAL[signum]:
        signal.raise_signal(still_to_come.pop())
    return set_handler(signum, handler)


signal.signal = set_while_a_signal_arrives
try:
    with command._signals_stop_the_run():
        still_to_come.append(second)
except (KeyboardInterrupt, SystemExit):
    pass
left = [n.name for n, h in ORIGINAL.items() if signal.getsignal(n) != h]
print("sent:", not still_to_come, "left behind:", left)
"""


class Run:
    """One ``panther run`` in a child process, and what it left behind."""

    def __init__(self, work, child):
        self.work = work
        self.child = child

    def ended(self):
        """Return whether the child has ended."""
        return self.child.poll() is not None

    def reached(self, name):
        """Wait for a file of the child; fail when the child ends without it."""
        while not (self.work / name).exists():
            assert not self.ended() or (self.work / name).exists(), (
                f"the run ended with {self.child.returncode} before '{name}':\n"
                + self.console()
            )
            time.sleep(0.02)
        return (self.work / name).read_text()

    def status(self):
        """Wait for the child's end and return its exit status."""
        return self.child.wait(timeout=2 * LIMIT)

    def console(self):
        """Return what the child wrote to its standard output and error."""
        return (self.work / "console").read_text(encoding="utf-8")

    def last_lines(self, count):
        """Return the console's last lines that hold something."""
        return [line for line in self.console().splitlines() if line.strip()][-count:]

    def result(self):
        """Return what the child told of the command once it had returned."""
        result = json.loads((self.work / "result").read_text())
        assert result["panther"] == panther.__file__
        return result

    def down(self):
        """Return how far the test's ``docker compose down`` came."""
        if (self.work / "down-finished").exists():
            return "finished"
        return "cut" if (self.work / "down-started").exists() else "not started"

    def of_the_experiment(self, name):
        """Return the text of a file of the experiment's folder."""
        (path,) = (self.work / "out").glob(f"*/{name}")
        return path.read_text(encoding="utf-8")

    def interrupted_by(self):
        """Return what the experiment's log names, on each line about a stop."""
        log = self.of_the_experiment("experiment.log")
        return re.findall(r"Experiment execution interrupted by (\w+)", log)


@pytest.fixture
def panther_run(tmp_path):
    """Start ``panther run`` in a child of its own session, ended after the test."""
    test = {
        "name": "first test",
        "network_environment": {"type": "docker_compose"},
        "services": {
            "server": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "role": "server"},
            }
        },
    }
    (tmp_path / "one_test.yaml").write_text(yaml.safe_dump({"tests": [test]}))
    (tmp_path / "child.py").write_text(CHILD, encoding="utf-8")
    # No docker command of the run gets further than this
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text("#!/bin/sh\nexit 1\n")
    docker.chmod(0o755)
    environment = {
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PATH": f"{docker.parent}:/usr/bin:/bin",
        "PYTHONPATH": str(Path(panther.__file__).parents[1]),
        "PYTHONIOENCODING": "utf-8",
        "DOCKER_HOST": "unix:///no-docker.sock",
    }
    children = []

    def start(**case):
        case = {
            "limit": LIMIT,
            "signals": 0,
            "build": False,
            "display": False,
            "refused": False,
            "closed": False,
            "thread": False,
            "ignored": [],
            "own_handler": False,
            "hung_up_again": False,
            "killed_at_the_end": False,
            "late": None,
            "exits_with": None,
            "options": [],
            **case,
        }
        with open(tmp_path / "console", "wb") as console:
            child = subprocess.Popen(
                [sys.executable, str(tmp_path / "child.py")]
                + [str(tmp_path), json.dumps(case)],
                cwd=tmp_path,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=console,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        children.append(child)
        return Run(tmp_path, child)

    yield start
    for child in children:
        # Not yet waited for, so its process id is still its own
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()


def send(run_of_panther, signals):
    """Send the first signal while the test runs, a second during its teardown."""
    for signum, moment in zip(signals, ["running", "down-started"]):
        run_of_panther.reached(moment)
        run_of_panther.child.send_signal(signum)


def is_held(pipe):
    """Return whether a living process holds the write end of an empty pipe."""
    try:
        return os.read(pipe, 1) != b""
    except BlockingIOError:
        return True


@pytest.mark.parametrize(
    "signals, status, by, display",
    [
        pytest.param([INT], 130, "user", False, id="INT"),
        pytest.param([TERM], 143, "SIGTERM", False, id="TERM"),
        pytest.param([HUP], 129, "SIGHUP", False, id="HUP"),
        pytest.param([TERM, TERM], 143, "SIGTERM", False, id="TERM-TERM"),
        pytest.param([HUP, HUP], 129, "SIGHUP", False, id="HUP-HUP"),
        pytest.param([TERM, HUP], 143, "SIGTERM", False, id="TERM-HUP"),
        pytest.param([HUP, TERM], 129, "SIGHUP", False, id="HUP-TERM"),
        pytest.param([INT, TERM], 130, "user", False, id="INT-TERM"),
        pytest.param([INT, HUP], 130, "user", False, id="INT-HUP"),
        pytest.param([TERM], 143, "SIGTERM", True, id="TERM-display"),
        pytest.param([HUP], 129, "SIGHUP", True, id="HUP-display"),
        pytest.param([HUP, TERM], 129, "SIGHUP", True, id="HUP-TERM-display"),
        pytest.param([INT, TERM], 130, "user", True, id="INT-TERM-display"),
    ],
)
def test_the_first_signal_cleans_up_and_a_later_kill_changes_nothing(
    panther_run, signals, status, by, display
):
    """The teardown is whole, and the exit status is the first signal's."""
    stopped = panther_run(signals=len(signals), display=display)
    send(stopped, signals)

    assert stopped.status() == status
    assert stopped.down() == "finished"
    assert stopped.of_the_experiment("EXPERIMENT_REPORT.md")
    assert stopped.interrupted_by() == [by]
    assert set(stopped.result()["untouched"].values()) == {True}
    assert "Teardown of test" not in stopped.console()
    assert (stopped.last_lines(1) == [CANCELLED]) is (status == 130)


@pytest.mark.parametrize(
    "first, status, by",
    [(INT, 130, "user"), (TERM, 143, "SIGTERM"), (HUP, 129, "SIGHUP")],
    ids=["INT", "TERM", "HUP"],
)
def test_ctrl_c_ends_the_clean_up_that_a_signal_began(panther_run, first, status, by):
    """What is left is told last, and the exit status stays the first signal's."""
    stopped = panther_run(signals=2)
    send(stopped, [first, INT])

    assert stopped.status() == status
    assert stopped.down() == "cut"
    assert stopped.of_the_experiment("EXPERIMENT_REPORT.md")
    assert stopped.interrupted_by() == [by]
    assert set(stopped.result()["untouched"].values()) == {True}
    # After a Ctrl-C the command's own cancel line follows
    told, *cancelled = stopped.last_lines(2 if first == INT else 1)
    assert told.startswith(TEARDOWN_LINE + "it was stopped by Ctrl-C. Remove what ")
    assert cancelled == ([CANCELLED] if first == INT else [])


def test_a_kill_during_the_commands_last_line_changes_nothing(panther_run):
    """The stop that Ctrl-C began lasts until the command returns."""
    stopped = panther_run(signals=1, killed_at_the_end=True)
    send(stopped, [INT])

    assert stopped.status() == 130
    assert stopped.last_lines(1) == [CANCELLED]


@pytest.mark.parametrize(
    "signum, status", [(INT, 130), (TERM, 143), (HUP, 129)], ids=["INT", "TERM", "HUP"]
)
def test_a_signal_during_an_image_build_kills_the_build(
    panther_run, tmp_path, signum, status
):
    """Its command and the process that one started are both gone."""
    os.mkfifo(tmp_path / "build-is-there")
    pipe = os.open(tmp_path / "build-is-there", os.O_RDONLY | os.O_NONBLOCK)
    group = None
    try:
        stopped = panther_run(signals=1, build=True)
        group = int(stopped.reached("running"))
        assert is_held(pipe)
        stopped.child.send_signal(signum)

        assert stopped.status() == status
        assert stopped.of_the_experiment("EXPERIMENT_REPORT.md")
        assert stopped.down() == "not started"
        # A process ends a moment after it was killed
        deadline = time.monotonic() + LIMIT / 5
        while is_held(pipe) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not is_held(pipe)
    finally:
        # The build has a process group of its own, named by its command
        if group is not None and is_held(pipe):
            os.killpg(group, signal.SIGKILL)
        os.close(pipe)


@pytest.mark.parametrize(
    "signum, returned, by",
    # After a Ctrl-C the cancel line is refused too, which ends main() itself
    [(INT, None, "user"), (TERM, 143, "SIGTERM"), (HUP, 129, "SIGHUP")],
    ids=["INT", "TERM", "HUP"],
)
def test_a_signal_whose_terminal_is_gone_still_cleans_up(
    panther_run, signum, returned, by
):
    """The bar cannot end its line; Python's own last flush then gives 120."""
    stopped = panther_run(signals=1, refused=True)
    send(stopped, [signum])

    assert stopped.status() == 120
    assert stopped.down() == "finished"
    assert stopped.of_the_experiment("EXPERIMENT_REPORT.md")
    assert stopped.interrupted_by() == [by]
    if returned is not None:
        assert stopped.result()["returned"] == returned


def test_a_kill_whose_output_was_closed_still_cleans_up(panther_run):
    """A closed stream refuses the bar's last write with another error."""
    stopped = panther_run(signals=1, closed=True)
    send(stopped, [TERM])

    assert stopped.status() == 143
    assert stopped.down() == "finished"
    assert stopped.interrupted_by() == ["SIGTERM"]


def test_a_whole_run_whose_terminal_is_gone_still_fails(panther_run):
    """With nothing else on its way out, the bar's own error is told."""
    ended = panther_run(refused=True)
    ended.reached("running")
    (ended.work / "go").touch()

    ended.status()
    assert ended.result()["returned"] == 1
    assert ended.down() == "finished"
    log = ended.of_the_experiment("experiment.log")
    assert "Failed during test execution: [Errno " in log


def test_two_hang_ups_at_once_do_what_one_does(panther_run):
    """A shell can hand on the hang-up its terminal sent to the job too."""
    stopped = panther_run(signals=2, hung_up_again=True)
    send(stopped, [HUP])

    assert stopped.status() == 129
    assert stopped.down() == "finished"
    assert stopped.of_the_experiment("EXPERIMENT_REPORT.md")
    assert stopped.interrupted_by() == ["SIGHUP"]
    assert set(stopped.result()["untouched"].values()) == {True}


@pytest.mark.parametrize(
    "late, calls_before, status",
    # Click itself ends a command with 1 on a Ctrl-C that comes this late
    [
        pytest.param([INT], 0, 1, id="INT"),
        pytest.param([INT], 1, 1, id="INT-after-one"),
        pytest.param([TERM], 0, 143, id="TERM"),
        pytest.param([HUP], 0, 129, id="HUP"),
        pytest.param([TERM, INT], 0, 143, id="TERM-INT"),
    ],
)
def test_a_signal_while_the_handlers_go_back_leaves_none_behind(
    panther_run, late, calls_before, status
):
    """The first one still ends the command, once every handler is back."""
    names = [signum.name for signum in late]
    checked = panther_run(late=[names, calls_before], options=["--dry-run"])

    assert checked.status() == status
    assert set(checked.result()["untouched"].values()) == {True}


@pytest.mark.parametrize("first", [INT, TERM, HUP], ids=["INT", "TERM", "HUP"])
def test_a_ctrl_c_after_a_signal_at_the_end_leaves_no_handler(tmp_path, first):
    """The first arrives before it is noted that the handlers go back."""
    ended = subprocess.run(
        [sys.executable, "-c", AT_THE_END, first.name, "SIGINT"],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(Path(panther.__file__).parents[1]),
        },
        capture_output=True,
        text=True,
        timeout=LIMIT,
    )

    assert ended.stdout.endswith("sent: True left behind: []\n"), ended.stderr


@pytest.mark.parametrize("signum", [INT, TERM, HUP], ids=["INT", "TERM", "HUP"])
def test_a_signal_that_was_ignored_at_the_start_stays_ignored(panther_run, signum):
    """As ``nohup`` starts a command, for the hang-up: the run goes on."""
    survivor = panther_run(ignored=[signum.name])
    send(survivor, [signum])
    (survivor.work / "go").touch()

    assert survivor.status() == 0
    assert survivor.down() == "finished"
    assert set(survivor.result()["untouched"].values()) == {True}


def test_a_callers_own_handler_is_left_alone(panther_run):
    """It is called, the run goes on, and it is still there at the end."""
    survivor = panther_run(own_handler=True)
    send(survivor, [TERM])
    survivor.reached("called")
    (survivor.work / "go").touch()

    assert survivor.status() == 0
    assert survivor.down() == "finished"
    assert set(survivor.result()["untouched"].values()) == {True}


def test_a_command_on_another_thread_takes_no_signal(panther_run):
    """Python sets handlers on the main thread only; there the command works."""
    checked = panther_run(thread=True, options=["--dry-run"])

    assert checked.status() == 0
    assert "Experiment ready to execute" in checked.console()
    during = json.loads((checked.work / "untouched").read_text())
    assert set(during.values()) == {True}
    assert set(checked.result()["untouched"].values()) == {True}


def test_an_exit_that_is_no_signals_is_logged_as_the_users(panther_run):
    """Any object can be an exit request's code, a list too."""
    stopped = panther_run(exits_with=[143])

    assert stopped.status() == 1
    assert stopped.result()["returned"] == [143]
    assert stopped.interrupted_by() == ["user"]


def test_the_help_says_how_a_run_is_stopped():
    """Each of its lines is printed as it is written."""
    shown = CliRunner().invoke(run, ["--help"]).output

    paragraph = shown.partition("  Stopping a run:\n")[2].partition("\n\n")[0]
    assert [line.strip() for line in paragraph.splitlines()] == [
        "While a test runs, Ctrl-C, a kill (SIGTERM) or a closed terminal",
        "(SIGHUP) ends the run: the test's logs are saved, its containers,",
        "volumes and network are removed, and the report is written. That",
        "can take longer than the time limit of the program that sent the",
        "signal. During that clean-up, SIGKILL or a Ctrl-C (a second one,",
        "if Ctrl-C began it) ends it and leaves what was not yet removed;",
        "another kill (SIGTERM or SIGHUP) of PANTHER changes nothing;",
        "closing the terminal then can still cut the docker command of",
        "that moment.",
    ]
