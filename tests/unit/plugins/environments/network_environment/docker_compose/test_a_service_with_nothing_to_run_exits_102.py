"""A Docker Compose service with nothing to run says so and exits 102.

A service has nothing to run when it has no run command, when the command's
program name is blank, or when its manager renders no run command and
ServiceManagerMixin answers with its echo stand-in. The entrypoint then starts
nothing: it changes no directory and checks no program with ldd. It logs one
ERROR, which names the service and says that no command ran, runs the post-run
commands, names 102 in its closing line and exits 102.

A command that does run keeps its own status, and so does one that is stopped
because an address did not resolve (101) or because ldd refuses its program (1).

The environment renders the entrypoint from the real template and the whole
script runs in the host's bash: /app moves under the test's directory, and
stand-ins replace the commands the host may lack or that would reach the
network. No container starts.
"""

import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.services.service_manager_mixin import ServiceManagerMixin

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="the entrypoint runs in bash")

DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"
SERVICE = "picoquic_client"
# exit keeps the low eight bits of the status: -666 exits as 102.
NOTHING_TO_RUN_EXIT_CODE = 102
SUCCESS_LINE = "All commands executed successfully"
CLOSING_LINE = f"Service '{SERVICE}' entrypoint complete with errors (exit code: %d)."
STAND_IN_ARGS = "No run command implemented"
SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")

STAND_INS = {
    "hostname": "echo 10.0.0.9\n",
    "getent": "exit 2\n",
    "nslookup": "exit 1\n",
    "ping": "exit 1\n",
    "setsid": 'exec "$@"\n',
    # GNU ldd reads a bare name from the working directory, not from PATH, and
    # fails without a file.
    "ldd": (
        'echo "$*" >> "$OUT/ldd"\n'
        '[ $# -gt 0 ] || exit 1\ncase "$1" in */*) ;; *) set -- "./$1" ;; esac\n'
        '[ -f "$1" ]\n'
    ),
    "mark": 'echo "$1" >> "$OUT/$1"\nexit "${2:-0}"\n',
}


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep the user-level state under tmp_path and Docker unreachable."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)


class Service:
    """A service manager with the members the entrypoint render reads."""

    def __init__(self, phases):
        self.service_name = SERVICE
        self.implementation_name = "picoquic"
        self.environments = {}
        self.volumes = []
        self.service_config_to_test = SimpleNamespace(ports=[])
        self.run_cmd = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": [],
            "post_run_cmds": ["mark post-run"],
            **phases,
        }

    def is_tester(self):
        return False


class ManagerWithoutARunCommand(ServiceManagerMixin):
    """A manager that renders no run command and names no binary."""

    def __init__(self, command_override=None):
        self.service_name = SERVICE
        self.service_config_to_test = SimpleNamespace(
            timeout=None, command_override=command_override
        )


def run_entrypoint(tmp_path, phases):
    """Render the entrypoint of a service with these phases and run it whole.

    Args:
        tmp_path: The directory the render and the run are written under.
        phases: The service's phases that differ from the default ones, which
            are all empty but the post-run phase.

    Returns:
        The exit code, the lines the script logged and the names of the files
        the stand-ins wrote.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in STAND_INS.items():
        stand_in = bin_dir / name
        stand_in.write_text("#!/bin/bash\n" + body)
        stand_in.chmod(0o755)
    out = tmp_path / "written"
    out.mkdir()
    app = tmp_path / "container"
    (app / "logs").mkdir(parents=True)

    render = tmp_path / "render"
    render.mkdir()
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(render),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    service = Service(phases)
    env.services_managers = [service]
    env.initialize(None, render, events, None)
    rendered = render / f"entrypoint_{SERVICE}.sh"
    env.generate_entrypoint_with_structured_args(
        service,
        {"output_dir": str(render), "log_dir": str(render / "logs")},
        "run_timestamp",
        rendered,
        render / "entrypoint_template.sh",
    )
    script = tmp_path / "entrypoint.sh"
    script.write_text(rendered.read_text().replace("/app", str(app)))
    result = subprocess.run(
        [BASH, str(script)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            "PATH": os.pathsep.join([str(bin_dir), *SYSTEM_PATH]),
            "HOME": str(tmp_path),
            "OUT": str(out),
        },
        timeout=60,
        check=False,
    )
    logged = (app / "logs" / f"{SERVICE}_entrypoint.log").read_text().splitlines()
    return result.returncode, logged, {path.name for path in out.iterdir()}


def run_command(binary, args="", working_dir=""):
    """Return a run command in the shape a service manager gives."""
    return {
        "working_dir": working_dir,
        "command_binary": binary,
        "command_args": args,
        "timeout": None,
        "environment": {},
    }


def errors_of(logged):
    """Return the lines logged as an ERROR."""
    return [line for line in logged if "ERROR" in line]


@pytest.mark.parametrize(
    "phases",
    [
        pytest.param({}, id="no-run-command-key"),
        pytest.param({"run_cmd": None}, id="none"),
        pytest.param({"run_cmd": {}}, id="empty-run-command"),
        pytest.param({"run_cmd": run_command("")}, id="empty-program-name"),
        pytest.param({"run_cmd": run_command(" \n")}, id="blank-program-name"),
        pytest.param({"run_cmd": run_command("", "-p 4443")}, id="arguments-only"),
        pytest.param(
            {"run_cmd": run_command("", working_dir="/no/such/folder")},
            id="missing-working-directory",
        ),
        pytest.param(
            {"run_cmd": run_command("echo", STAND_IN_ARGS, "/no/such/folder")},
            id="stand-in-in-a-missing-working-directory",
        ),
        pytest.param(
            {"run_cmd": ManagerWithoutARunCommand().generate_run_command()},
            id="stand-in-of-the-service-manager-mixin",
        ),
    ],
)
def test_a_service_with_nothing_to_run_logs_one_error_and_exits_102(tmp_path, phases):
    returncode, logged, written = run_entrypoint(tmp_path, phases)

    errors = errors_of(logged)
    assert len(errors) == 1, logged
    assert f"'{SERVICE}'" in errors[0]
    assert "no command ran" in errors[0]
    assert logged[-1].endswith(CLOSING_LINE % NOTHING_TO_RUN_EXIT_CODE)
    assert not [line for line in logged if SUCCESS_LINE in line]
    # The post-run command ran, and ldd did not.
    assert written == {"post-run"}
    assert returncode == NOTHING_TO_RUN_EXIT_CODE


@pytest.mark.parametrize(
    "run_cmd",
    [
        pytest.param(
            ManagerWithoutARunCommand("echo hi").apply_command_override(
                ManagerWithoutARunCommand("echo hi").generate_run_command()
            ),
            id="command-override",
        ),
        pytest.param(run_command("echo", STAND_IN_ARGS + " yet"), id="longer-text"),
        pytest.param(run_command("echo"), id="no-arguments"),
    ],
)
def test_an_echo_of_another_text_is_a_command(tmp_path, run_cmd):
    # It reaches the ldd check, as any command does.
    returncode, logged, written = run_entrypoint(
        tmp_path, {"run_cmd": {**run_cmd, "working_dir": ""}}
    )

    assert "ldd" in written
    assert not [line for line in logged if "no command ran" in line]
    assert returncode != NOTHING_TO_RUN_EXIT_CODE


@pytest.mark.parametrize("status", [0, 3, 255])
def test_a_command_that_runs_keeps_its_status(tmp_path, status):
    returncode, logged, written = run_entrypoint(
        tmp_path, {"run_cmd": run_command(str(tmp_path / "bin/mark"), f"main {status}")}
    )

    assert written == {"ldd", "main", "post-run"}
    assert returncode == status
    assert bool(errors_of(logged)) is (status != 0)
    assert bool([line for line in logged if SUCCESS_LINE in line]) is (status == 0)
    assert logged[-1].endswith(CLOSING_LINE % status) is (status != 0)
    assert not [line for line in logged if "no command ran" in line]


def test_an_unresolved_address_still_exits_101(tmp_path):
    returncode, logged, written = run_entrypoint(
        tmp_path,
        {
            "run_cmd": run_command(
                str(tmp_path / "bin/mark"), "$(resolve_hostname ghost_server decimal)"
            )
        },
    )

    assert written == {"ldd", "post-run"}
    assert [line for line in errors_of(logged) if "did not resolve" in line]
    assert not [line for line in logged if "no command ran" in line]
    assert logged[-1].endswith(CLOSING_LINE % 101)
    assert returncode == 101
