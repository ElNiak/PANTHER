"""What ``panther ivy`` writes to stdout beside its JSON: nothing.

With ``--target auto``, and in ``ivy build``, the command asks Docker for the
tester's image first, and the Docker builder logs what it finds. Those lines go to
stderr, so that the JSON parses. ``--output raw`` is text for a person, whose log
lines stay on stdout.

Each case runs ``python -m panther`` against a stand-in for Docker: a server on this
computer that has every image, and a ``docker`` program that runs nothing and prints
one line on each stream. Docker is off (nothing answers at its address), slow (the
server and the program take their time), or has no Buildx. An error that no command
handles is told on stderr too, with its traceback under ``--debug``.
"""

import json
import os
import platform
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import panther
from panther.cli.core import main as cli_main

ROOT = Path(panther.__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    not (
        ROOT / "panther/plugins/services/testers/panther_ivy/config_schema.py"
    ).is_file(),
    reason="the panther_ivy submodule is not checked out",
)

#: What the ``docker`` stand-in does: it waits, then answers as Buildx, as a
#: container whose command ended well, or as a program that knows no other command.
DOCKER = """#!/bin/sh
sleep {delay}
case "$1" in
  buildx) echo "{buildx}"; exit {buildx_status} ;;
  run) echo "line of the container"; echo "error line of the container" >&2 ;;
  *) exit 1 ;;
esac
"""

#: The seconds that the slow Docker takes for each answer.
DELAY = 0.5

COMMANDS = ("compile", "run-test", "test", "build")


class DockerServer(BaseHTTPRequestHandler):
    """Answer each request as a Docker server that has every image."""

    delay = 0.0

    def do_GET(self):
        """Send one JSON object that serves every request of the image check."""
        time.sleep(self.delay)
        body = json.dumps(
            {
                "ApiVersion": "1.44",
                "Architecture": "x86_64",
                "Arch": "amd64",
                "Id": "sha256:0",
                "Os": "linux",
                "OSType": "linux",
                "RepoTags": ["panther_ivy:latest"],
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)

    do_HEAD = do_GET

    def log_message(self, format, *args):
        """Write no request line."""


@pytest.fixture
def run_ivy(tmp_path):
    """Return a function that runs one ``panther ivy`` command with one Docker."""
    servers = []

    def run(docker, command, *flags, output="json"):
        slow = docker == "slow"
        programs = tmp_path / "bin"
        programs.mkdir()
        program = programs / "docker"
        program.write_text(
            DOCKER.format(
                delay=DELAY if slow else 0,
                buildx="" if docker == "no buildx" else "buildx v0.20.0",
                buildx_status=1 if docker == "no buildx" else 0,
            )
        )
        program.chmod(0o755)
        address = "unix:///nonexistent-panther-test.sock"
        if docker != "off":
            handler = type(
                "Handler", (DockerServer,), {"delay": DELAY if slow else 0.0}
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            servers.append(server)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            address = f"tcp://127.0.0.1:{server.server_port}"
        model = tmp_path / "protocol-testing" / "quic" / "quic_tests" / "server_tests"
        model.mkdir(parents=True)
        ivy_file = model / "quic_server_test_probe.ivy"
        ivy_file.write_text("#lang ivy1.7\n")
        home = tmp_path / "home"
        home.mkdir()
        env = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith("DOCKER_")
        }
        # No ivyc on this PATH, so that nothing is compiled on this computer
        env.update(
            DOCKER_HOST=address, HOME=str(home), PATH=f"{programs}:/usr/bin:/bin"
        )
        arguments = [] if command == "build" else [str(ivy_file), "--protocol", "quic"]
        return subprocess.run(
            [sys.executable, "-m", "panther", *flags, "ivy", command]
            + [*arguments, "--output", output],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )

    yield run
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "docker, flags",
    [("slow", ["-v"]), ("no buildx", []), ("no buildx", ["--debug"])],
    ids=["slow-verbose", "no-buildx-plain", "no-buildx-debug"],
)
@pytest.mark.parametrize("command", COMMANDS)
def test_the_json_is_alone_on_stdout(run_ivy, command, docker, flags):
    """The JSON parses, and the Docker builder's lines are on stderr.

    Without a flag it warns of a missing Buildx on an ARM machine alone.
    """
    proc = run_ivy(docker, command, *flags)

    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result.get("target", "docker") == "docker"
    if flags or platform.machine().lower() in ("arm64", "aarch64"):
        assert "docker_builder" in proc.stderr


@pytest.mark.parametrize("flags", [(), ("--debug",)], ids=["plain", "debug"])
@pytest.mark.parametrize("command", COMMANDS)
def test_with_docker_off_stdout_is_empty(run_ivy, command, flags):
    """With nothing to run in, the reason and the builder's lines are on stderr."""
    proc = run_ivy("off", command, *flags)

    assert proc.returncode == 1, proc.stderr
    assert proc.stdout == ""
    assert "Failed to connect to Docker daemon" in proc.stderr
    assert "Fatal error: " in proc.stderr
    assert ("Traceback (most recent call last)" in proc.stderr) == bool(flags)


def test_raw_output_keeps_the_log_lines_on_stdout(run_ivy):
    """Under --output raw, stdout holds the log lines and the container's output."""
    proc = run_ivy("no buildx", "compile", "--debug", output="raw")

    assert proc.returncode == 0, proc.stderr
    assert "docker_builder" in proc.stdout
    assert "\nline of the container\n" in proc.stdout
    assert "\nerror line of the container\n" in proc.stdout


@pytest.mark.parametrize("command", ["list-tests", "completion"])
def test_an_unhandled_error_under_debug_is_told_on_stderr(command, tmp_path):
    """The traceback of an error that no command handles is not on stdout."""
    owner, member, arguments = {
        "list-tests": ("panther.cli.commands.ivy", "list_tests", ["ivy", "list-tests"]),
        "completion": ("click", "echo", ["completion", "bash"]),
    }[command]
    program = f"""
import importlib, sys
from {cli_main.__name__} import main

def fail(*args, **kwargs):
    raise RuntimeError("the planted failure")

setattr(importlib.import_module({owner!r}), {member!r}, fail)
sys.argv = ["panther", "--debug", *{arguments!r}]
sys.exit(main())
"""
    proc = subprocess.run(
        [sys.executable, "-c", program],
        cwd=ROOT,
        env=dict(os.environ, HOME=str(tmp_path)),
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert proc.returncode == 1, proc.stderr
    assert proc.stdout == ""
    assert "RuntimeError: the planted failure" in proc.stderr
