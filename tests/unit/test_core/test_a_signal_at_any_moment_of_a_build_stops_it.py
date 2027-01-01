"""A signal stops a Buildx build at whatever moment of its wait it arrives.

Python runs a signal's handler on the main thread, between two steps or when
the signal interrupts a wait. A signal that arrives just before a wait begins
does not interrupt it, and a handler that raises just after a lock was taken
can leave it held. Chance seldom places a signal so, hence a child process
places one just before the C functions that the build's code calls on the main
thread, one build per place: the handler then runs only after that function.

The builder, the build's process and the handlers of ``panther run`` are the
real ones; ``docker`` is a shell script.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import panther

# The child: what the command does, when the signal comes, and the signal
CHILD = '''
import ctypes
import faulthandler
import functools
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import docker.errors

from panther.cli.commands.run import _signals_stop_the_run
from panther.core.docker_builder import docker_builder
from panther.core.docker_builder.utils.docker_output_parser import DockerOutputParser

again, signum = sys.argv[1] == "again", getattr(signal, sys.argv[2])
# How many seconds one build may take; the stacks are written then
LIMIT = 20
CODE = {module.__file__ for module in (docker_builder, queue, subprocess, threading)}


class RaisesTheSignalAsItDies:
    """No step of Python runs between the signal and what follows its death."""

    # Static: a newer Python makes a method of a bare partial
    __del__ = staticmethod(
        functools.partial(getattr(ctypes.CDLL(None), "raise"), signum)
    )


class Placing:
    """Places the signal before the first call that had none in another build.

    Once the build has waited for over a second, its wait has gone through its
    calls twice, and an ordinary signal interrupts it. With ``again``, that signal
    comes sooner, and a second one is then placed in the same way in what follows.
    """

    def __init__(self, had_one):
        self.had_one = had_one
        self.reading = self.interrupted = False
        self.place = None
        # Not as one of the build's own waits of half a second ends
        self.timer = threading.Timer(0.25 if again else 1.25, self.interrupt)
        self.timer.daemon = True

    def interrupt(self):
        if self.place is None:
            self.interrupted = True
            os.kill(os.getpid(), signum)

    def before_a_call(self, frame, event, called):
        if event != "c_call" or not self.reading or self.interrupted != again:
            return
        place = (frame.f_code, frame.f_lasti)
        if frame.f_code.co_filename not in CODE or place in self.had_one:
            return
        self.had_one.add(place)
        self.place = f"{frame.f_code.co_name}: {called.__name__}"
        sys.setprofile(None)
        dying = RaisesTheSignalAsItDies()


log_docker_output = DockerOutputParser.log_docker_output


def log_and_tell(self, output, *args, **kwargs):
    def told():
        for record in output:
            placing.timer.start()
            placing.reading = True
            yield record

    return log_docker_output(self, told(), *args, **kwargs)


def is_held(pipe):
    """Return whether a living process holds the write end of an empty pipe."""
    try:
        return os.read(pipe, 1) != b""
    except BlockingIOError:
        return True


DockerOutputParser.log_docker_output = log_and_tell
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGHUP, signal.SIG_DFL)
with patch.object(docker_builder, "docker") as docker_module:
    docker_module.from_env.return_value = MagicMock()
    docker_module.errors = docker.errors
    builder = docker_builder.DockerBuilder(build_log_file=False)
pipe = os.open("build-is-there", os.O_RDONLY | os.O_NONBLOCK)
had_one = set()
while True:
    faulthandler.dump_traceback_later(LIMIT, exit=True)
    placing = Placing(had_one)
    try:
        with _signals_stop_the_run():
            sys.setprofile(placing.before_a_call)
            try:
                builder.build_image(
                    impl_name="picoquic",
                    version="rfc9000",
                    dockerfile_path=Path("Dockerfile").resolve(),
                    context_path=Path.cwd(),
                    config={"build_mode": "", "dependencies": {}},
                )
            finally:
                sys.setprofile(None)
                placing.timer.cancel()
        ended = "normally"
    except (KeyboardInterrupt, SystemExit) as stop:
        ended = repr(stop)
    except BaseException as error:
        ended = f"wrongly: {error!r}"
    # A process ends a moment after it was killed
    deadline = time.monotonic() + LIMIT / 2
    while is_held(pipe) and time.monotonic() < deadline:
        time.sleep(0.01)
    print(json.dumps([placing.place, ended, is_held(pipe)]), flush=True)
    if placing.place is None:
        break
'''

DOCKER = """#!/bin/sh
case "$1 $2" in
"buildx version") echo "github.com/docker/buildx v0.17.0 6ae7e64" ;;
"context show") echo default ;;
"buildx build")
    # The build's own child holds the pipe too, as a docker plugin may
    exec 9>build-is-there
    if [ "$CLOSES_ITS_OUTPUT" ]; then
        sleep 30 >&- 2>&- &
        echo "#1 the first line"
        exec >&- 2>&-
    else
        sleep 30 &
        echo "#1 the first line"
    fi
    wait
    ;;
esac
"""


@pytest.mark.parametrize(
    "moment, signum, closes_its_output, ended",
    [
        pytest.param("wait", "SIGHUP", "", "SystemExit(129)", id="next-line"),
        pytest.param("wait", "SIGHUP", "yes", "SystemExit(129)", id="end"),
        pytest.param("again", "SIGINT", "", "KeyboardInterrupt()", id="second-ctrl-c"),
    ],
)
def test_a_signal_just_before_any_call_stops_the_build(
    tmp_path, moment, signum, closes_its_output, ended
):
    """Each build ends with the signal's own exception, and its processes are gone.

    The signal comes while the build waits for its next line, while it waits
    for the end of a command that closed its output, or, as a second Ctrl-C,
    while the first one's clean-up kills the build.
    """
    (tmp_path / "Dockerfile").write_text(
        "FROM ubuntu:22.04\nRUN --mount=type=cache,target=/var/cache/apt true\n"
    )
    (tmp_path / "child.py").write_text(CHILD, encoding="utf-8")
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text(DOCKER)
    docker.chmod(0o755)
    os.mkfifo(tmp_path / "build-is-there")

    swept = subprocess.run(
        [sys.executable, str(tmp_path / "child.py"), moment, signum],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "PATH": f"{docker.parent}:/usr/bin:/bin",
            "PYTHONPATH": str(Path(panther.__file__).parents[1]),
            "DOCKER_HOST": "unix:///no-docker.sock",
            "CLOSES_ITS_OUTPUT": closes_its_output,
        },
        capture_output=True,
        text=True,
    )

    assert swept.returncode == 0, swept.stdout + swept.stderr
    told = [json.loads(line) for line in swept.stdout.splitlines() if line[:1] == "["]
    places = [place for place, _, _ in told]
    # The last build's signal came in the wait itself, or had no second one
    assert places[-1] is None and len(places) > 1
    assert told == [[place, ended, False] for place in places]
