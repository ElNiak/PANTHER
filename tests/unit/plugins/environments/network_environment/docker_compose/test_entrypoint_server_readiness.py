"""A server's entrypoint signals ready once the server listens, never for a dead one.

Docker Compose renders each service's entrypoint. For a service whose ROLE is
"server" it starts the service command, then checks the service port, PORT
(4443 when PORT is unset): a TCP socket listening on the port, in
``/proc/net/tcp`` or ``/proc/net/tcp6``, or an unconnected UDP socket bound to
it, in ``/proc/net/udp`` or ``/proc/net/udp6``, on an address other than
loopback either way. It writes ``server_ready_<service>`` when either is found,
or when the checks run out while the server still runs. When the checks run out
after the server process has exited, it writes no marker, whatever that process
left running.

Both checks are the rendered ``port_bound`` function, run in bash on fixture
socket tables. The rows are written by hand in the kernel's format on a
little-endian host, where each 32-bit word of an address is byte-swapped:
127.0.0.1 reads ``0100007F``. The readiness step is the rendered lines from the
command's start to its ``wait``, run in bash with stand-ins for ``setsid`` and
``sleep``, and for ``nc``, which records each call, so a test can show the step
makes none; the socket tables and the coordination directory are moved into the
test's directory, since no container starts.

Neither a server's nor a client's rendered entrypoint defines a wait for
another service of its own: the waits between services are the commands the
network environment adds to each service's phases.
"""

import contextlib
import os
import shutil
import subprocess
from types import SimpleNamespace

import psutil
import pytest

from panther.core.command_processor import ShellCommand
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None, reason="the entrypoint's checks run in bash"
)

PORT = 4443  # 115B in the socket tables' hex
OTHER_PORT = 179  # 00B3
HEADER = (
    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when "
    "retrnsmt   uid  timeout inode ref pointer drops\n"
)
V6_ANY = "0" * 32


def row(local, remote="00000000:0000", state="07"):
    """Return a socket-table row with the given local and remote addresses."""
    return (
        f"   1: {local} {remote} {state} 00000000:00000000 00:00000000 "
        "00000000     0        0 31337 2 0000000000000000 0\n"
    )


IPV4_ROW = row("00000000:115B")
IPV6_ROW = row(f"{V6_ANY}:115B", f"{V6_ANY}:0000")
# 10.0.0.11 and 10.0.0.127: an address whose last octet is 127 is no loopback.
SPECIFIC_ROW = row("0B00000A:115B")
LAST_OCTET_127_ROW = row("7F00000A:115B")
MAPPED_ROW = row("0000000000000000FFFF00000B00000A:115B", f"{V6_ANY}:0000")
# Loopback: 127.0.0.1, 127.2.2.3, ::1, ::ffff:127.0.0.1 and ::ffff:127.2.2.3.
LOOPBACK_ROW = row("0100007F:115B")
LOOPBACK_OTHER_ROW = row("0302027F:115B")
IPV6_LOOPBACK_ROW = row("00000000000000000000000001000000:115B", f"{V6_ANY}:0000")
MAPPED_LOOPBACK_ROW = row("0000000000000000FFFF00000100007F:115B", f"{V6_ANY}:0000")
MAPPED_LOOPBACK_OTHER_ROW = row(
    "0000000000000000FFFF00000302027F:115B", f"{V6_ANY}:0000"
)
# 2001:db8::1, and 2001:0:0:1:0:0:0:1 whose longer zero run is the second.
DOCUMENTATION_ROW = row("B80D0120000000000000000001000000:115B", f"{V6_ANY}:0000")
TWO_ZERO_RUNS_ROW = row("00000120010000000000000001000000:115B", f"{V6_ANY}:0000")
# RFC 5952: 2001:db8:0:1:1:1:1:1, whose lone zero group is no run; then
# 2001:db8:0:0:1:0:0:1, whose two equal runs compress the first; then
# 2001:db8:1:0:0:0:0:0, whose zero run ends the address.
LONE_ZERO_ROW = row("B80D0120010000000100010001000100:115B", f"{V6_ANY}:0000")
EQUAL_ZERO_RUNS_ROW = row("B80D0120000000000000010001000000:115B", f"{V6_ANY}:0000")
TRAILING_ZERO_RUN_ROW = row("B80D0120000001000000000000000000:115B", f"{V6_ANY}:0000")
# An address of six hex digits, which no kernel prints: it reads as it is.
SIX_DIGIT_ROW = row("0B000A:115B")
# A connected socket (state 01) of 10.0.0.11 whose local port is the port.
CONNECTED_ROW = row("0B00000A:115B", "0100000A:CDEF", state="01")
# A client socket on local port D431 whose REMOTE port is the server port.
REMOTE_ONLY_ROW = row("0100007F:D431", "0100007F:115B", state="01")
OTHER_PORT_ROW = row("00000000:115C")
PORT_179_ROW = row("00000000:00B3")
# TCP: LISTEN (0A) on 0.0.0.0, ::, 10.0.0.11 and loopback; an ESTABLISHED (01)
# connection of 10.0.0.11 whose local port is the port; LISTEN on port 179.
TCP_LISTEN_ROW = row("00000000:115B", state="0A")
TCP6_LISTEN_ROW = row(f"{V6_ANY}:115B", f"{V6_ANY}:0000", state="0A")
TCP_SPECIFIC_LISTEN_ROW = row("0B00000A:115B", state="0A")
TCP_LOOPBACK_LISTEN_ROW = row("0100007F:115B", state="0A")
TCP_LOOPBACK_OTHER_LISTEN_ROW = row("0302027F:115B", state="0A")
TCP6_LOOPBACK_LISTEN_ROW = row(
    "00000000000000000000000001000000:115B", f"{V6_ANY}:0000", state="0A"
)
TCP6_MAPPED_LOOPBACK_LISTEN_ROW = row(
    "0000000000000000FFFF00000100007F:115B", f"{V6_ANY}:0000", state="0A"
)
TCP_ESTABLISHED_ROW = row("0B00000A:115B", "0100000A:CDEF", state="01")
TCP_PORT_179_LISTEN_ROW = row("00000000:00B3", state="0A")

STEP_START = 'if [[ "${ROLE:-}" == "server" ]]; then'
STEP_END = 'wait "$CMD_PID"'
FUNCTION_START = "port_bound() {"
REAL_SLEEP = shutil.which("sleep")
# How long the launcher's daemon runs; no other test's server sleeps this long.
DAEMON_SECONDS = "29"
# The caller's bash settings: PS4 and BASH_XTRACEFD shape the trace, BASH_ENV
# names a file bash reads first, SHELLOPTS and BASHOPTS set options, and
# POSIXLY_CORRECT puts bash in POSIX mode.
CALLER_BASH_SETTINGS = (
    "PS4",
    "BASH_XTRACEFD",
    "BASH_ENV",
    "SHELLOPTS",
    "BASHOPTS",
    "POSIXLY_CORRECT",
)


def bash_env():
    """Return this process's environment without the caller's bash settings.

    Every bash the tests run gets it, so that an exported xtrace or option
    cannot write to the stderr a check asserts empty, nor change the trace a
    check reads. PS4 is set to bash's default prefix.

    Returns:
        A copy of ``os.environ`` without ``CALLER_BASH_SETTINGS``, with PS4
        set to ``"+ "``.
    """
    return {
        **{k: v for k, v in os.environ.items() if k not in CALLER_BASH_SETTINGS},
        "PS4": "+ ",
    }


class Service:
    """A service manager with the members the entrypoint render reads.

    By default it is the server named "server"; a client passes its own name,
    its role and the service it targets.
    """

    def __init__(self, name="server", role="server", service_targets=None):
        self.service_name = name
        self.implementation_name = "picoquic"
        self.environments = {"ROLE": role}
        self.service_targets = service_targets
        self.volumes = []
        self.service_config_to_test = SimpleNamespace(ports=[])
        self.run_cmd = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": [ShellCommand("echo 'pre-run'", is_critical=True)],
            "post_run_cmds": [],
            "run_cmd": {
                "working_dir": "/app",
                "command_binary": "picoquicdemo",
                "command_args": "-p 4443",
                "timeout": 60,
                "command_env": {},
            },
        }

    def is_tester(self):
        return False


def render_entrypoint(tmp_path, service):
    """Render ``service``'s entrypoint the way the compose environment does.

    Args:
        tmp_path: The directory the render is written under.
        service: The service manager whose entrypoint is rendered.

    Returns:
        The rendered entrypoint's text.
    """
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
    env.services_managers = [service]
    env.initialize(None, render, events, None)
    script = render / f"entrypoint_{service.service_name}.sh"
    env.generate_entrypoint_with_structured_args(
        service,
        {"output_dir": str(render), "log_dir": str(render / "logs")},
        "run_timestamp",
        script,
        render / "entrypoint_template.sh",
    )
    return script.read_text()


@pytest.fixture
def rendered(tmp_path):
    """Render a server's entrypoint the way the compose environment does."""
    return render_entrypoint(tmp_path, Service())


@pytest.fixture
def rendered_client(tmp_path):
    """Render the entrypoint of a client that targets the server."""
    return render_entrypoint(
        tmp_path, Service(name="client", role="client", service_targets="server")
    )


def port_function(script_text):
    """Cut the rendered ``port_bound`` definition, up to its closing brace."""
    lines = script_text.splitlines()
    start = lines.index(FUNCTION_START)
    end = lines.index("}", start)
    return "\n".join(lines[start : end + 1])


def readiness_step(script_text):
    """Cut the rendered lines from the server's READY_FILE to the command's wait."""
    lines = script_text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == STEP_START)
    end = next(i for i, line in enumerate(lines) if line.strip() == STEP_END)
    return "\n".join(lines[start:end])


def write_tables(directory, proto, rows=None, rows6=None):
    """Write a protocol's fixture socket tables.

    Args:
        directory: The directory that stands for ``/proc/net``.
        proto: ``"udp"`` or ``"tcp"``, which names the tables.
        rows: Rows for the IPv4 table, or None to leave it missing.
        rows6: Rows for the IPv6 table, or None to leave it missing.

    Returns:
        The paths of the IPv4 and the IPv6 table, written or not.
    """
    directory.mkdir(parents=True, exist_ok=True)
    for name, table_rows in ((proto, rows), (f"{proto}6", rows6)):
        if table_rows is not None:
            (directory / name).write_text(HEADER + "".join(table_rows))
    return directory / proto, directory / f"{proto}6"


def port_bound(tmp_path, script_text, proto, port, *tables):
    """Run the rendered function in bash; return its exit status."""
    script = tmp_path / "port_check.sh"
    script.write_text(port_function(script_text) + '\nport_bound "$@"\n')
    result = subprocess.run(
        ["bash", str(script), proto, str(port), *map(str, tables)],
        capture_output=True,
        text=True,
        env=bash_env(),
        check=False,
    )
    assert result.stderr == "", result.stderr
    return result.returncode


def port_check_trace(tmp_path, script_text, rows, rows6=None, prelude="", proto="udp"):
    """Run the rendered function under ``bash -x`` on a table of ``rows``.

    Args:
        tmp_path: A directory for the tables and the script.
        script_text: The rendered entrypoint.
        rows: Rows for the fixture IPv4 table (``/proc/net/udp`` or
            ``/proc/net/tcp``).
        rows6: Rows for the fixture IPv6 table, or None for a missing table.
        prelude: Bash lines the script runs before it defines the function.
        proto: The protocol the function checks, ``"udp"`` or ``"tcp"``.

    Returns:
        The function's exit status, and the trace lines from the call on.
    """
    table, table6 = write_tables(tmp_path / f"traced_{len(rows)}", proto, rows, rows6)
    script = tmp_path / "port_check_traced.sh"
    script.write_text(
        prelude
        + port_function(script_text)
        + f'\nport_bound {proto} {PORT} "{table}" "{table6}"\nstatus=$?\n'
        + 'echo "checked $status" >/dev/null\nexit "$status"\n'
    )
    result = subprocess.run(
        ["bash", "-x", str(script)],
        capture_output=True,
        text=True,
        env=bash_env(),
        check=False,
    )
    lines = result.stderr.splitlines()
    call = f"port_bound {proto} {PORT}"
    start = next(i for i, line in enumerate(lines) if call in line)
    return result.returncode, lines[start:]


def trace_after_the_call(summary, status, proto="udp"):
    """Return the whole trace a traced check gives after its call line.

    Args:
        summary: What the check's summary line says after the port.
        status: The check's exit status.
        proto: The protocol the check read, ``"udp"`` or ``"tcp"``.

    Returns:
        The summary line, the function's return, and the script's lines after
        it, as ``port_check_trace`` reads them: nothing of the scan or of the
        address decode.
    """
    return [
        f"+ : 'port_bound {proto}: port {PORT} {summary}'",
        f"+ return {status}",
        f"+ status={status}",
        f"+ echo 'checked {status}'",
        f"+ exit {status}",
    ]


def run_readiness(
    tmp_path,
    script_text,
    server_command,
    udp=None,
    tcp=None,
    tcp_listens_after=None,
    nc_connects=False,
    port=PORT,
):
    """Run the readiness step with stand-ins; return its output and the markers.

    Args:
        tmp_path: A directory for the stand-ins, the tables and the markers.
        script_text: The rendered entrypoint.
        server_command: The command the step starts as the server process.
        udp: Rows for the fixture ``/proc/net/udp``; ``/proc/net/udp6`` is
            missing.
        tcp: Rows for the fixture ``/proc/net/tcp``; ``/proc/net/tcp6`` is
            missing.
        tcp_listens_after: How many of the step's pauses pass before a TCP
            socket listening on the step's port, on 0.0.0.0, is added to
            ``/proc/net/tcp``, or None for none.
        nc_connects: Whether an ``nc`` call, should the step make one, finds
            the port open.
        port: The PORT the step runs with, or None to leave PORT unset.

    Returns:
        The bash result, the names of the files in the coordination
        directory, and the arguments of each ``nc`` call, one line per call.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tables = tmp_path / "proc_net"
    nc_calls = tmp_path / "nc_calls"
    sleep = ""
    if tcp_listens_after is not None:
        tcp = [] if tcp is None else tcp
        listen_row = tmp_path / "listen_row"
        listen_row.write_text(
            row(f"00000000:{PORT if port is None else port:04X}", state="0A")
        )
        pauses = tmp_path / "pauses"
        sleep = (
            f'n=$(($(cat "{pauses}" 2>/dev/null || echo 0) + 1))\n'
            f'echo "$n" > "{pauses}"\n'
            f'[ "$n" -ne {tcp_listens_after} ] || '
            f'cat "{listen_row}" >> "{tables}/tcp"\n'
        )
    stand_ins = {
        "setsid": 'exec "$@"\n',
        "nc": f'echo "$*" >> "{nc_calls}"\nexit {0 if nc_connects else 1}\n',
        "sleep": sleep + f'exec "{REAL_SLEEP}" 0.01\n',
    }
    for name, body in stand_ins.items():
        stand_in = bin_dir / name
        stand_in.write_text("#!/bin/bash\n" + body)
        stand_in.chmod(0o755)
    write_tables(tables, "udp", udp)
    write_tables(tables, "tcp", tcp)
    coordination = tmp_path / "coordination"
    coordination.mkdir()
    defines_it = FUNCTION_START in script_text.splitlines()
    functions = port_function(script_text) if defines_it else ""
    step = (
        readiness_step(script_text)
        .replace("/proc/net/", f"{tables}/")
        .replace("/app/coordination/", f"{coordination}/")
    )
    script = tmp_path / "readiness.sh"
    script.write_text(
        'log() { echo "$*"; }\n'
        + functions
        + "\n"
        + f'STDOUT_FILE="{tmp_path}/stdout.log"\n'
        + f'STDERR_FILE="{tmp_path}/stderr.log"\n'
        + step
        # Stop a server that still runs once the step is done.
        + '\nkill "$CMD_PID" 2>/dev/null\nexit 0\n'
    )
    env = {
        **bash_env(),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "ROLE": "server",
        "WRAPPED_CMD": server_command,
    }
    env.pop("PORT", None)
    if port is not None:
        env["PORT"] = str(port)
    result = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        check=False,
    )
    calls = nc_calls.read_text().splitlines() if nc_calls.exists() else []
    return result, sorted(path.name for path in coordination.iterdir()), calls


def test_the_rendered_entrypoint_is_valid_bash(tmp_path, rendered):
    script = tmp_path / "entrypoint.sh"
    script.write_text(rendered)

    syntax = subprocess.run(
        ["bash", "-n", str(script)],
        capture_output=True,
        text=True,
        env=bash_env(),
        check=False,
    )

    assert syntax.returncode == 0, syntax.stderr


@pytest.mark.parametrize(
    ("fixture", "role"), [("rendered", "server"), ("rendered_client", "client")]
)
def test_the_rendered_entrypoint_defines_no_unused_dependency_wait(
    request, fixture, role
):
    script_text = request.getfixturevalue(fixture)

    # The render is a whole entrypoint of the role it claims, so the absence
    # below is read from a full script.
    assert FUNCTION_START in script_text.splitlines()
    assert "Service coordination handled by service manager" in script_text
    assert f'export ROLE="{role}"' in script_text
    assert "wait_for_dependency" not in script_text


def test_an_ipv4_udp_socket_on_the_port_counts_without_a_udp6_table(tmp_path, rendered):
    udp, udp6 = write_tables(tmp_path / "tables", "udp", [IPV4_ROW])

    assert not udp6.exists()
    assert port_bound(tmp_path, rendered, "udp", PORT, udp, udp6) == 0


def test_an_ipv6_udp_socket_on_the_port_counts(tmp_path, rendered):
    udp, udp6 = write_tables(tmp_path / "tables", "udp", [OTHER_PORT_ROW], [IPV6_ROW])

    assert port_bound(tmp_path, rendered, "udp", PORT, udp, udp6) == 0


@pytest.mark.parametrize(
    ("udp_rows", "udp6_rows"),
    [
        pytest.param([SPECIFIC_ROW], [], id="10.0.0.11"),
        pytest.param([LAST_OCTET_127_ROW], [], id="10.0.0.127"),
        pytest.param([], [MAPPED_ROW], id="mapped-10.0.0.11"),
        pytest.param([LOOPBACK_ROW, CONNECTED_ROW, IPV4_ROW], [], id="after-loopback"),
    ],
)
def test_a_socket_bound_on_a_reachable_address_counts(
    tmp_path, rendered, udp_rows, udp6_rows
):
    udp, udp6 = write_tables(tmp_path / "tables", "udp", udp_rows, udp6_rows)

    assert port_bound(tmp_path, rendered, "udp", PORT, udp, udp6) == 0


@pytest.mark.parametrize(
    ("udp_rows", "udp6_rows"),
    [
        pytest.param([LOOPBACK_ROW], [], id="127.0.0.1"),
        pytest.param([LOOPBACK_OTHER_ROW], [], id="127.2.2.3"),
        pytest.param([], [IPV6_LOOPBACK_ROW], id="::1"),
        pytest.param([], [MAPPED_LOOPBACK_ROW], id="::ffff:127.0.0.1"),
        pytest.param([], [MAPPED_LOOPBACK_OTHER_ROW], id="::ffff:127.2.2.3"),
        pytest.param([CONNECTED_ROW], [], id="connected"),
        pytest.param(
            [LOOPBACK_ROW, LOOPBACK_OTHER_ROW, CONNECTED_ROW],
            [IPV6_LOOPBACK_ROW, MAPPED_LOOPBACK_ROW],
            id="all-of-them",
        ),
    ],
)
def test_a_loopback_or_connected_socket_does_not_count(
    tmp_path, rendered, udp_rows, udp6_rows
):
    udp, udp6 = write_tables(tmp_path / "tables", "udp", udp_rows, udp6_rows)

    assert port_bound(tmp_path, rendered, "udp", PORT, udp, udp6) == 1


def test_a_socket_whose_remote_port_is_the_port_does_not_count(tmp_path, rendered):
    udp, udp6 = write_tables(
        tmp_path / "tables", "udp", [REMOTE_ONLY_ROW, OTHER_PORT_ROW], []
    )

    assert port_bound(tmp_path, rendered, "udp", PORT, udp, udp6) == 1


def test_no_table_means_no_udp_socket(tmp_path, rendered):
    udp, udp6 = write_tables(tmp_path / "tables", "udp")

    assert port_bound(tmp_path, rendered, "udp", PORT, udp, udp6) == 1


def test_a_port_that_is_not_a_number_never_counts(tmp_path, rendered):
    udp, udp6 = write_tables(tmp_path / "tables", "udp", [IPV4_ROW], [IPV6_ROW])

    assert port_bound(tmp_path, rendered, "udp", "not-a-port", udp, udp6) == 1


@pytest.mark.parametrize(
    ("last_row", "expected", "summary"),
    [
        pytest.param(IPV4_ROW, 0, "bound at 0.0.0.0:4443", id="found"),
        pytest.param(OTHER_PORT_ROW, 1, "not bound", id="not"),
    ],
)
def test_the_udp_check_does_not_trace_each_table_row(
    tmp_path, rendered, last_row, expected, summary
):
    # The entrypoint runs under bash -x, and the readiness wait may call the
    # check 120 times: its trace must not grow with the socket table, and
    # each call traces one summary line.
    one_status, one_row = port_check_trace(tmp_path, rendered, [last_row])
    many_status, many_rows = port_check_trace(
        tmp_path, rendered, [OTHER_PORT_ROW] * 49 + [last_row]
    )

    assert one_status == many_status == expected
    assert len(many_rows) == len(one_row)
    assert not any("115C" in line for line in many_rows), many_rows
    summaries = [line for line in many_rows if "port_bound udp:" in line]
    assert summaries == [f"+ : 'port_bound udp: port {PORT} {summary}'"], many_rows
    # The trace goes on after the check returns.
    assert many_rows[-2:] == [f"+ echo 'checked {expected}'", f"+ exit {expected}"]


@pytest.mark.parametrize(
    ("udp_rows", "udp6_rows", "expected", "summary"),
    [
        pytest.param([SPECIFIC_ROW], None, 0, "bound at 10.0.0.11:4443", id="ipv4"),
        pytest.param([], [IPV6_ROW], 0, "bound at [::]:4443", id="ipv6-any"),
        pytest.param(
            [], [MAPPED_ROW], 0, "bound at [::ffff:10.0.0.11]:4443", id="mapped"
        ),
        pytest.param(
            [], [DOCUMENTATION_ROW], 0, "bound at [2001:db8::1]:4443", id="ipv6"
        ),
        pytest.param(
            [],
            [TWO_ZERO_RUNS_ROW],
            0,
            "bound at [2001:0:0:1::1]:4443",
            id="longest-zero-run",
        ),
        pytest.param(
            [],
            [LONE_ZERO_ROW],
            0,
            "bound at [2001:db8:0:1:1:1:1:1]:4443",
            id="lone-zero-group",
        ),
        pytest.param(
            [],
            [EQUAL_ZERO_RUNS_ROW],
            0,
            "bound at [2001:db8::1:0:0:1]:4443",
            id="equal-zero-runs",
        ),
        pytest.param(
            [],
            [TRAILING_ZERO_RUN_ROW],
            0,
            "bound at [2001:db8:1::]:4443",
            id="trailing-zero-run",
        ),
        pytest.param(
            [SIX_DIGIT_ROW], None, 0, "bound at 0B000A:4443", id="six-hex-digits"
        ),
        pytest.param(
            [LOOPBACK_ROW, CONNECTED_ROW, IPV4_ROW],
            None,
            0,
            "bound at 0.0.0.0:4443",
            id="after-loopback",
        ),
        pytest.param(
            [LOOPBACK_OTHER_ROW],
            None,
            1,
            "bound on loopback at 127.2.2.3:4443, not counted",
            id="loopback",
        ),
        pytest.param(
            [],
            [IPV6_LOOPBACK_ROW],
            1,
            "bound on loopback at [::1]:4443, not counted",
            id="ipv6-loopback",
        ),
        pytest.param(
            [],
            [MAPPED_LOOPBACK_OTHER_ROW],
            1,
            "bound on loopback at [::ffff:127.2.2.3]:4443, not counted",
            id="mapped-loopback",
        ),
        pytest.param(
            [CONNECTED_ROW],
            None,
            1,
            "held by a connected socket at 10.0.0.11:4443, not counted",
            id="connected",
        ),
        # Of several sockets that do not count, the first the scan meets.
        pytest.param(
            [CONNECTED_ROW, LOOPBACK_ROW],
            None,
            1,
            "held by a connected socket at 10.0.0.11:4443, not counted",
            id="connected-then-loopback",
        ),
        pytest.param(
            [REMOTE_ONLY_ROW, OTHER_PORT_ROW], [], 1, "not bound", id="not-bound"
        ),
    ],
)
def test_the_udp_summary_says_what_the_check_saw(
    tmp_path, rendered, udp_rows, udp6_rows, expected, summary
):
    # The summary is what a reader of the container log has to tell why the
    # wait goes on: a socket the check does not count is named, and the
    # address prints as text, not as the socket table's hex. The address is
    # decoded with xtrace off, so the trace holds the summary and no decode.
    status, trace = port_check_trace(tmp_path, rendered, udp_rows, rows6=udp6_rows)

    assert status == expected
    assert trace[1:] == trace_after_the_call(summary, expected), trace


def test_the_udp_decode_forks_no_subshell(tmp_path, rendered):
    # The readiness wait may call the check 120 times: each printf prints into
    # a variable in the check's own shell, so the decode forks no subshell.
    levels = tmp_path / "printf_levels"
    spy = f'printf() {{ echo "$BASH_SUBSHELL" >> "{levels}"; builtin printf "$@"; }}\n'

    status, trace = port_check_trace(
        tmp_path, rendered, [], rows6=[DOCUMENTATION_ROW], prelude=spy
    )

    assert status == 0
    assert trace[1:] == trace_after_the_call("bound at [2001:db8::1]:4443", 0), trace
    # One printf writes the port in hex, then one per 32-bit word of the address.
    assert levels.read_text().split() == ["0"] * 5


@pytest.mark.parametrize("setting", ["SHELLOPTS", "BASH_ENV"])
def test_the_udp_checks_ignore_the_callers_bash_settings(
    tmp_path, rendered, monkeypatch, setting
):
    # A caller that exports xtrace, through SHELLOPTS or through a BASH_ENV
    # file that runs set -x, would trace the check into the stderr the
    # check's helper asserts empty.
    startup = tmp_path / "bash_env.sh"
    startup.write_text("set -x\n")
    monkeypatch.setenv(
        setting, {"SHELLOPTS": "xtrace", "BASH_ENV": str(startup)}[setting]
    )
    udp, udp6 = write_tables(tmp_path / "tables", "udp", [SPECIFIC_ROW])

    assert port_bound(tmp_path, rendered, "udp", PORT, udp, udp6) == 0
    status, trace = port_check_trace(tmp_path, rendered, [SPECIFIC_ROW])
    assert status == 0
    assert trace[1:] == trace_after_the_call("bound at 10.0.0.11:4443", 0), trace


def test_a_server_bound_on_udp_signals_ready_at_once(tmp_path, rendered):
    result, markers, _ = run_readiness(
        tmp_path, rendered, f"{REAL_SLEEP} 30", udp=[IPV4_ROW]
    )

    assert result.returncode == 0, result.stderr
    assert markers == ["server_ready_server"]
    assert f"Server UDP port {PORT} is bound" in result.stdout
    assert "timed out" not in result.stdout


def test_a_server_bound_on_udp_loopback_is_not_ready(tmp_path, rendered):
    # A client in another container cannot reach 127.0.0.1: the checks run out
    # while the server still runs, and the marker comes only then.
    result, markers, _ = run_readiness(
        tmp_path,
        rendered,
        f"{REAL_SLEEP} 30",
        udp=[LOOPBACK_ROW],
    )

    assert result.returncode == 0, result.stderr
    assert markers == ["server_ready_server"]
    assert "is bound" not in result.stdout
    assert "timed out after 60s, signaling ready anyway" in result.stdout


def test_both_checks_read_the_port_from_port(tmp_path, rendered):
    # A TCP listener on 4443 would end the wait first if the TCP check read
    # 4443; it reads PORT, so the UDP socket on PORT is what counts.
    result, markers, nc_calls = run_readiness(
        tmp_path,
        rendered,
        f"{REAL_SLEEP} 30",
        udp=[PORT_179_ROW],
        tcp=[TCP_LISTEN_ROW],
        port=OTHER_PORT,
    )

    assert result.returncode == 0, result.stderr
    assert markers == ["server_ready_server"]
    assert nc_calls == []
    assert "is listening" not in result.stdout
    assert f"Server UDP port {OTHER_PORT} is bound" in result.stdout


def test_a_socket_on_4443_does_not_count_when_port_is_another_port(tmp_path, rendered):
    result, markers, nc_calls = run_readiness(
        tmp_path,
        rendered,
        "exit 3",
        udp=[IPV4_ROW],
        tcp=[TCP_LISTEN_ROW],
        port=OTHER_PORT,
    )

    assert result.returncode == 0, result.stderr
    assert markers == []
    assert nc_calls == []
    assert "is bound" not in result.stdout
    assert "is listening" not in result.stdout
    assert f"has exited and port {OTHER_PORT} never became ready" in result.stdout


def test_without_port_both_checks_read_4443(tmp_path, rendered):
    result, markers, nc_calls = run_readiness(
        tmp_path,
        rendered,
        f"{REAL_SLEEP} 30",
        udp=[PORT_179_ROW, IPV4_ROW],
        tcp=[TCP_PORT_179_LISTEN_ROW],
        port=None,
    )

    assert result.returncode == 0, result.stderr
    assert markers == ["server_ready_server"]
    assert nc_calls == []
    assert "is listening" not in result.stdout
    assert f"Server UDP port {PORT} is bound" in result.stdout


def test_a_server_that_exits_without_listening_gets_no_ready_signal(tmp_path, rendered):
    # The checks run out (the sleep stand-in shortens each pause) after the
    # server process has exited.
    result, markers, _ = run_readiness(tmp_path, rendered, "exit 3")

    assert result.returncode == 0, result.stderr
    assert markers == []
    assert "ERROR: Server process" in result.stdout
    assert f"has exited and port {PORT} never became ready" in result.stdout
    assert "Server ready signal written" not in result.stdout


def running_daemon(pid_file):
    """Return the launcher's daemon recorded in ``pid_file`` if it still runs.

    Once the daemon has exited its PID may name another process, so a process
    counts only when it runs the daemon's command line.

    Args:
        pid_file: The file the launcher wrote the daemon's PID to.

    Returns:
        A ``psutil.Process`` for the daemon, whose signals psutil refuses to
        send once that PID names a newer process, or None when the daemon is
        not running.

    Raises:
        psutil.AccessDenied: psutil may not read the process's command line,
            as on a host that hides other users' processes, so whether the
            daemon still runs is unknown.
    """
    try:
        process = psutil.Process(int(pid_file.read_text()))
        if (
            process.cmdline() == [REAL_SLEEP, DAEMON_SECONDS]
            and process.status() != psutil.STATUS_ZOMBIE
        ):
            return process
    except (OSError, ValueError, psutil.NoSuchProcess):
        # No PID file, no PID in it, or no such process: no daemon runs.
        return None
    return None


def test_a_daemon_whose_command_line_cannot_be_read_names_the_cause(
    tmp_path, monkeypatch
):
    # Where psutil may not read the command line, the daemon test fails on
    # that refusal, not on a daemon it calls gone, which was not killed.
    pid_file = tmp_path / "daemon.pid"
    pid_file.write_text(str(os.getpid()))

    def refuse(process):
        raise psutil.AccessDenied(process.pid)

    monkeypatch.setattr(psutil.Process, "cmdline", refuse)

    with pytest.raises(psutil.AccessDenied):
        running_daemon(pid_file)


def test_a_launcher_whose_daemon_listens_on_another_port_gets_no_ready_signal(
    tmp_path, rendered
):
    # The launcher starts a daemon and exits at once, and the port the daemon
    # binds is not PORT: once the checks run out, no marker is written,
    # although the daemon still runs.
    pid_file = tmp_path / "daemon.pid"
    launcher = (
        f"{REAL_SLEEP} {DAEMON_SECONDS} </dev/null >/dev/null 2>&1 & "
        f'echo $! > "{pid_file}"; exit 0'
    )
    try:
        result, markers, _ = run_readiness(
            tmp_path, rendered, launcher, udp=[OTHER_PORT_ROW]
        )
    finally:
        daemon = running_daemon(pid_file)
        if daemon is not None:
            # The daemon may exit between the check and the signal.
            with contextlib.suppress(psutil.NoSuchProcess):
                daemon.kill()

    # A step that did not run, such as a rendered syntax error, wrote no PID
    # file; its own error says so before the daemon's absence would.
    assert result.returncode == 0, result.stderr
    assert pid_file.exists(), (
        f"the launcher wrote no PID file at {pid_file}, so it never ran: "
        f"{result.stdout}"
    )
    # The daemon outlived the checks, so the test took the daemon's path.
    assert daemon is not None, (
        f"the launcher's daemon ({REAL_SLEEP} {DAEMON_SECONDS}) exited before "
        "the checks ran out, so this run did not test a daemon that outlives "
        "its launcher"
    )
    assert markers == []
    assert f"has exited and port {PORT} never became ready" in result.stdout


def test_an_open_tcp_port_signals_ready(tmp_path, rendered):
    result, markers, nc_calls = run_readiness(
        tmp_path, rendered, f"{REAL_SLEEP} 30", tcp=[TCP_LISTEN_ROW]
    )

    assert result.returncode == 0, result.stderr
    assert markers == ["server_ready_server"]
    assert f"Server TCP port {PORT} is listening" in result.stdout
    # The check reads the socket table: it makes no connection to the server.
    assert nc_calls == []


def test_a_tcp_port_that_opens_after_its_launcher_exited_signals_ready(
    tmp_path, rendered
):
    # A launcher that starts a daemon and exits before the daemon listens:
    # the checks go on after the launcher exits and find the port once it
    # opens, after the third pause.
    result, markers, _ = run_readiness(
        tmp_path, rendered, "exit 0", tcp_listens_after=3
    )

    assert result.returncode == 0, result.stderr
    assert markers == ["server_ready_server"]
    assert f"Server TCP port {PORT} is listening" in result.stdout


def test_a_running_server_that_never_listens_is_signalled_after_the_checks(
    tmp_path, rendered
):
    # The checks run out (the sleep stand-in shortens each pause) while the
    # server still runs: the marker is written anyway.
    result, markers, _ = run_readiness(tmp_path, rendered, f"{REAL_SLEEP} 30")

    assert result.returncode == 0, result.stderr
    assert markers == ["server_ready_server"]
    assert "timed out after 60s, signaling ready anyway" in result.stdout


def test_a_tcp_listener_on_loopback_only_does_not_signal_ready(tmp_path, rendered):
    # A client in another container cannot reach 127.0.0.1, so a launcher
    # whose server listens only there, and exits, gets no ready signal, even
    # where a probe from inside the container would connect.
    result, markers, nc_calls = run_readiness(
        tmp_path,
        rendered,
        "exit 0",
        tcp=[TCP_LOOPBACK_LISTEN_ROW],
        nc_connects=True,
    )

    assert result.returncode == 0, result.stderr
    assert markers == []
    assert nc_calls == []
    assert "is listening" not in result.stdout
    assert f"has exited and port {PORT} never became ready" in result.stdout


def test_a_tcp_listener_on_the_container_address_only_signals_ready(tmp_path, rendered):
    # A server that listens only on the container's own address refuses a
    # connection to localhost, yet a client in another container reaches it:
    # it gets the signal at once, even after its launcher has exited.
    result, markers, _ = run_readiness(
        tmp_path, rendered, "exit 0", tcp=[TCP_SPECIFIC_LISTEN_ROW]
    )

    assert result.returncode == 0, result.stderr
    assert markers == ["server_ready_server"]
    assert f"Server TCP port {PORT} is listening" in result.stdout
    assert "timed out" not in result.stdout


@pytest.mark.parametrize(
    ("tcp_rows", "tcp6_rows", "summary"),
    [
        pytest.param(
            [TCP_LOOPBACK_LISTEN_ROW],
            None,
            "listening on loopback at 127.0.0.1:4443, not counted",
            id="127.0.0.1",
        ),
        pytest.param(
            [TCP_LOOPBACK_OTHER_LISTEN_ROW],
            None,
            "listening on loopback at 127.2.2.3:4443, not counted",
            id="127.2.2.3",
        ),
        pytest.param(
            [],
            [TCP6_LOOPBACK_LISTEN_ROW],
            "listening on loopback at [::1]:4443, not counted",
            id="::1",
        ),
        pytest.param(
            [],
            [TCP6_MAPPED_LOOPBACK_LISTEN_ROW],
            "listening on loopback at [::ffff:127.0.0.1]:4443, not counted",
            id="::ffff:127.0.0.1",
        ),
    ],
)
def test_a_tcp_listener_on_loopback_does_not_count(
    tmp_path, rendered, tcp_rows, tcp6_rows, summary
):
    status, trace = port_check_trace(
        tmp_path, rendered, tcp_rows, rows6=tcp6_rows, proto="tcp"
    )

    assert status == 1
    assert trace[1:] == trace_after_the_call(summary, 1, proto="tcp"), trace


@pytest.mark.parametrize(
    ("tcp_rows", "tcp6_rows", "expected", "summary"),
    [
        pytest.param(
            [TCP_LISTEN_ROW], None, 0, "listening at 0.0.0.0:4443", id="0.0.0.0"
        ),
        pytest.param([], [TCP6_LISTEN_ROW], 0, "listening at [::]:4443", id="::"),
        pytest.param(
            [TCP_SPECIFIC_LISTEN_ROW],
            None,
            0,
            "listening at 10.0.0.11:4443",
            id="10.0.0.11",
        ),
        pytest.param(
            [TCP_LOOPBACK_LISTEN_ROW, TCP_SPECIFIC_LISTEN_ROW],
            None,
            0,
            "listening at 10.0.0.11:4443",
            id="after-loopback",
        ),
        pytest.param(
            [TCP_ESTABLISHED_ROW],
            None,
            1,
            "held by a connection at 10.0.0.11:4443, not counted",
            id="established",
        ),
        pytest.param([OTHER_PORT_ROW], [], 1, "not listening", id="not-listening"),
    ],
)
def test_the_tcp_summary_says_what_the_check_saw(
    tmp_path, rendered, tcp_rows, tcp6_rows, expected, summary
):
    status, trace = port_check_trace(
        tmp_path, rendered, tcp_rows, rows6=tcp6_rows, proto="tcp"
    )

    assert status == expected
    assert trace[1:] == trace_after_the_call(summary, expected, proto="tcp"), trace


def test_a_protocol_other_than_tcp_or_udp_never_counts(tmp_path, rendered):
    udp, udp6 = write_tables(tmp_path / "tables", "udp", [IPV4_ROW], [IPV6_ROW])

    assert port_bound(tmp_path, rendered, "sctp", PORT, udp, udp6) == 1
