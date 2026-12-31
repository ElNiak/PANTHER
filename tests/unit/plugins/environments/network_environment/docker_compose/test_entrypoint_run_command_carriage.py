"""The Docker Compose entrypoint carries each command's shell quoting as written.

The entrypoint assigns the run command to FULL_CMD inside a double-quoted
string, rewrites the experiment's service names that stand as a host to their
IPv4 addresses, and runs the result with ``bash -c``. The assignment escapes a
backslash, a double quote and a backtick and keeps ``$`` live, so a
``$(resolve_hostname ...)`` placeholder still expands there, even inside a
manager's single quotes, and ``bash -c`` alone splits the command into words:
an argument a manager quoted reaches the service as one argument.

A newline in a list argument or in the binary is a word break: the
entrypoint folds it into a space, so the command stays one command (inside
quotes it becomes a space within the word). The command processor deletes a
newline in a string argument before the entrypoint sees it. A carriage return
or a form feed is no line break for bash and stays inside its word.

The host rewrite reads the experiment's own services whose names end in
``_server``, ``_client``, ``_tester`` or ``_iut``, and replaces such a name only
where it stands as a host: after the start, whitespace, ``=``, ``@``, a quote
or ``://``, and before the end, whitespace, ``:``, ``/`` or a quote. A binary
given by an absolute or ``./`` path or named unlike any service is left alone,
and so is a name inside an absolute path, after a ``/``; a relative path whose
first part is a service name is rewritten, a binary's included. A name that does
not resolve is kept while the others are still rewritten.

A decimal or hex address that resolve_hostname cannot read, in the run
command or in its environment, would leave the service name in its place,
which a tester reads as address 0: the entrypoint then logs an ERROR, runs
nothing, still runs the post-run phase and exits non-zero.

The phase commands (pre-run, post-run) reach the bash that runs them as they
are written, and their log lines print the command text without running any
of it.

Docker Compose renders the entrypoint; the rendered lines run in the host's
bash with stand-ins for the service, setsid and the lookups, since no
container starts and no lookup may reach the network. The rendered file and
the stand-ins' output files are read as bytes and cut at each newline only,
as bash reads them.
"""

import os
import shlex
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from panther.core.command_processor import CommandProcessor
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(
    BASH is None, reason="the entrypoint's lines run in bash"
)

SERVICE = "picoquic_client"
PEER_IPV4 = "10.0.0.5"
# 10.0.0.5 as one number in network byte order.
PEER_DECIMAL = "167772165"
# The entrypoint's helper functions sit between these two lines.
HELPERS_AFTER = "export -f log"
HELPERS_END = "export -f resolve_hostname"
# The run command's environment: from the line that notes the run's
# directory up to the dynamic linker check, which needs the image's ldd.
RUN_ENV_START = 'pwd > "$RUNTIME_DIR/current_dir_during_exec.log"'
RUN_ENV_END = "# Check dynamic linker and runtime availability"
# The run step: from the command's assignment through the branch that runs it.
RUN_STEP_START = "# Prepare command and execute it"
RUN_BRANCH_START = "# Execute the command if available"
# The entrypoint's command runner and the function it reports with.
RUNNER_FUNCTIONS = ("report_exit", "execute_with_error_tracking")
# The status block, which the post-run phase and the exit follow.
STATUS_BLOCK_START = "if [[ $RUN_STATUS -ne 0 ]]; then"
ENTRYPOINT_EXIT = "exit $RUN_STATUS"
# The first line after each phase the tests run.
PRE_RUN_END = (
    "# Execution environment wrapper file (created by execution environments if "
    "needed)"
)
POST_RUN_END = "if [[ $RUN_STATUS -eq 0 ]]; then"
NO_COMMAND_STATUS = "-666"
UNRESOLVED_STATUS = "-667"
# exit keeps the low eight bits of the status: -667 exits as 101.
UNRESOLVED_EXIT_CODE = 101
# The directories the lines find their system commands in, after the stand-ins
# and before the host's own PATH.
SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")

# The service stand-in: each argument on its own line, in brackets.
ARGDUMP = 'for arg in "$@"; do printf "[%s]\\n" "$arg"; done > "$ARGS_OUT"\n'
STAND_INS = {
    "setsid": 'exec "$@"\n',
    "getent": "exit 2\n",
    "nslookup": "exit 1\n",
    "ping": "exit 1\n",
    # A "$@" wrapper: it drops its own option and runs the command it wraps.
    "fakewrap": 'shift\nexec "$@"\n',
    # A command that a logged text must not run.
    "marker": 'echo ran >> "$MARKER"\n',
}


def lines_of(text):
    """Return ``text`` cut at each newline only, as bash reads lines.

    ``str.splitlines`` also cuts at a carriage return, a form feed and other
    line breaks, which bash keeps inside a line.
    """
    if not text:
        return []
    return text.removesuffix("\n").split("\n")


def host_path():
    """Return the host's PATH entries, less the empty ones."""
    return [entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]


class Service:
    """A service manager with the members the entrypoint render reads."""

    def __init__(self, binary, args, pre_run=None, post_run=None, environment=None):
        self.service_name = SERVICE
        self.implementation_name = "picoquic"
        self.environments = {}
        self.volumes = []
        self.service_config_to_test = SimpleNamespace(ports=[])
        # No working directory: the lines run in the test's directory.
        run_cmd = {
            "command_binary": binary,
            "command_args": args,
            "timeout": None,
            "environment": environment or {},
        }
        self.run_cmd = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": pre_run or [],
            "post_run_cmds": post_run or [],
            "run_cmd": run_cmd,
        }

    def is_tester(self):
        return False


def render(
    tmp_path, binary, args, peers=(), pre_run=None, post_run=None, environment=None
):
    """Render the service's entrypoint the way the compose environment does.

    Args:
        tmp_path: A directory for the render.
        binary: The run command's binary.
        args: The run command's arguments, as text or a list.
        peers: The names of the experiment's other services.
        pre_run: The service's pre-run commands.
        post_run: The service's post-run commands.
        environment: The run command's environment variables.

    Returns:
        The rendered entrypoint's text.
    """
    out = tmp_path / "render"
    out.mkdir()
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(out),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    service = Service(
        binary, args, pre_run=pre_run, post_run=post_run, environment=environment
    )
    env.services_managers = [service] + [
        SimpleNamespace(service_name=name) for name in peers
    ]
    env.initialize(None, out, events, None)
    script = out / "entrypoint.sh"
    env.generate_entrypoint_with_structured_args(
        service,
        {"output_dir": str(out), "log_dir": str(out / "logs")},
        "run_timestamp",
        script,
        out / "entrypoint_template.sh",
    )
    return script.read_bytes().decode()


def bash_syntax(tmp_path, text):
    """Return bash's syntax check (bash -n) of a script's text."""
    script = tmp_path / "syntax.sh"
    script.write_text(text)
    return subprocess.run(
        ["bash", "-n", str(script)], capture_output=True, text=True, check=False
    )


def write_stand_ins(bin_dir):
    """Write the stand-ins, and argdump and http_client as service stand-ins."""
    bin_dir.mkdir()
    for name, body in {**STAND_INS, "argdump": ARGDUMP, "http_client": ARGDUMP}.items():
        stand_in = bin_dir / name
        stand_in.write_text("#!/bin/bash\n" + body)
        stand_in.chmod(0o755)


def run_lines(
    tmp_path, lines, resolved=None, wrapper=None, unresolved=None, addresses=None
):
    """Run rendered lines after the helper functions, with stand-ins on PATH.

    /app/logs and /app/coordination move under tmp_path. resolve_hostname
    reads a peer's address from its coordination file; getent, nslookup and
    ping fail for every other name. The child bash of the entrypoint's command
    runner inherits the environment and sources ~/.bashrc, so the lines run
    with only the variables they read, and a home without a .bashrc.

    Args:
        tmp_path: A directory for the stand-ins, the logs and the script.
        lines: The rendered lines to run, the helper functions first.
        resolved: The peers that resolve, each to PEER_IPV4.
        wrapper: The execution wrapper file's text, or None for none.
        unresolved: The unresolved-address file's text before the run, or None.
        addresses: Each peer's coordination file text, for peers whose file
            holds something other than PEER_IPV4.

    Returns:
        The bash result, the service's arguments (None when it did not run)
        and the lines the marker stand-in wrote.
    """
    bin_dir = tmp_path / "bin"
    write_stand_ins(bin_dir)
    logs = tmp_path / "logs"
    logs.mkdir()
    coordination = tmp_path / "coordination"
    coordination.mkdir()
    for peer in resolved or ():
        (coordination / f"{peer}_ip.txt").write_text(PEER_IPV4 + "\n")
    for peer, address in (addresses or {}).items():
        (coordination / f"{peer}_ip.txt").write_text(address)
    if wrapper is not None:
        (logs / f"{SERVICE}_exec_env_wrappers.txt").write_text(wrapper)
    if unresolved is not None:
        (logs / f"{SERVICE}_unresolved_addresses.txt").write_text(unresolved)
    args_out = tmp_path / "args.txt"
    marker = tmp_path / "marker.txt"
    script = tmp_path / "run.sh"
    script.write_text(
        (
            'log() { echo "$*"; }\nexport -f log\n'
            + f'RUNTIME_DIR="{logs}/runtime"\nmkdir -p "$RUNTIME_DIR"\n'
            + "\n".join(lines)
            + '\necho "RUN_STATUS=$RUN_STATUS"\n'
        )
        .replace("/app/logs/", f"{logs}/")
        .replace("/app/coordination", str(coordination))
    )
    result = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            "PATH": os.pathsep.join(
                [str(bin_dir), os.path.dirname(BASH), *SYSTEM_PATH, *host_path()]
            ),
            "HOME": str(tmp_path),
            "ARGS_OUT": str(args_out),
            "MARKER": str(marker),
        },
        timeout=60,
        check=False,
    )
    args = lines_of(args_out.read_bytes().decode()) if args_out.exists() else None
    marks = lines_of(marker.read_bytes().decode()) if marker.exists() else []
    return result, args, marks


def helper_functions(lines):
    """Return the rendered helper functions, up to resolve_hostname's export."""
    return lines[lines.index(HELPERS_AFTER) + 1 : lines.index(HELPERS_END) + 1]


def run_step(lines):
    """Return the run step: the command's environment, then its run.

    The environment part holds the run command's environment exports and
    whatever the entrypoint sets up beside them; the dynamic linker and
    architecture checks after it are left out, since they need the image's
    ldd. The run part goes from the command's assignment through the first
    unindented ``fi`` after the run branch's comment, which closes the branch
    that runs the command.
    """
    env_start = lines.index(RUN_ENV_START)
    environment = lines[env_start : lines.index(RUN_ENV_END, env_start)]
    start = lines.index(RUN_STEP_START)
    branch = lines.index(RUN_BRANCH_START, start)
    return environment + lines[start : lines.index("fi", branch) + 1]


def runner_functions(lines):
    """Return the rendered command runner and the function it reports with.

    Each function runs from its ``name() {`` line to the first unindented
    ``}`` after it.
    """
    functions = []
    for name in RUNNER_FUNCTIONS:
        start = lines.index(f"{name}() {{")
        functions += lines[start : lines.index("}", start) + 1]
    return functions


def run_command(
    tmp_path, binary, args, peers=(), resolved=None, environment=None, **kwargs
):
    """Render the entrypoint, check its syntax and run its run step.

    Returns:
        The bash result, the service's arguments (None when it did not run)
        and the lines the marker stand-in wrote.
    """
    text = render(tmp_path, binary, args, peers=peers, environment=environment)
    syntax = bash_syntax(tmp_path, text)
    assert syntax.returncode == 0, syntax.stderr
    lines = lines_of(text)
    return run_lines(
        tmp_path,
        helper_functions(lines) + run_step(lines),
        resolved=resolved,
        **kwargs,
    )


def status(result):
    """Return the run status the step's last line printed."""
    return result.stdout.splitlines()[-1].removeprefix("RUN_STATUS=")


def argdump(tmp_path):
    """Return the path of the argument-dumping service stand-in."""
    return str(tmp_path / "bin" / "argdump")


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        pytest.param(
            "-r '/srv/my docs' -p /index.html",
            ["[-r]", "[/srv/my docs]", "[-p]", "[/index.html]"],
            id="quoted-space",
        ),
        pytest.param(
            "-r " + shlex.quote("/it's"),
            ["[-r]", "[/it's]"],
            id="quoted-single-quote",
        ),
        pytest.param(
            "-r " + shlex.quote("/srv/*.html {a,b} ~ #x a;b|c&d<e>f"),
            ["[-r]", "[/srv/*.html {a,b} ~ #x a;b|c&d<e>f]"],
            id="quoted-shell-characters",
        ),
        pytest.param(
            '-c "echo hi; echo there"',
            ["[-c]", "[echo hi; echo there]"],
            id="double-quoted-argument",
        ),
        pytest.param("a\\ b", ["[a b]"], id="backslash"),
        pytest.param("-p 4443", ["[-p]", "[4443]"], id="plain"),
        pytest.param(["-p", "4443"], ["[-p]", "[4443]"], id="plain-list"),
    ],
)
def test_the_service_receives_its_arguments_as_quoted(tmp_path, args, expected):
    result, received, _ = run_command(tmp_path, argdump(tmp_path), args)

    assert received == expected, result.stdout + result.stderr
    assert status(result) == "0"


def test_a_newline_in_a_list_argument_is_a_word_break(tmp_path):
    # The command processor joins a list argument's words with spaces and keeps
    # a newline inside one: the second line is another word, not a command.
    result, received, marks = run_command(
        tmp_path, argdump(tmp_path), ["-a", "x\nmarker"]
    )

    assert received == ["[-a]", "[x]", "[marker]"], result.stdout + result.stderr
    assert marks == []
    assert status(result) == "0"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        pytest.param(
            ["-a", "x\nmarker"], ["[-a]", "[x]", "[marker]"], id="list-branch"
        ),
        pytest.param(None, ["[marker]"], id="binary-only-branch"),
    ],
)
def test_the_template_folds_a_newline_on_each_branch(
    tmp_path, monkeypatch, args, expected
):
    """With the command processor bypassed, each branch folds a newline itself.

    The processor joins a list argument into text, so only the string branch
    sees a newline in production; here a list reaches the list branch, and a
    binary holding a newline with no arguments the binary-only branch.
    """
    monkeypatch.setattr(
        CommandProcessor, "process_commands", lambda self, commands, **_: commands
    )
    binary = argdump(tmp_path) + ("\nmarker" if args is None else "")

    result, received, marks = run_command(tmp_path, binary, args)

    assert received == expected, result.stdout + result.stderr
    assert marks == []
    assert status(result) == "0"


@pytest.mark.parametrize(
    "line_break",
    [pytest.param("\r", id="carriage-return"), pytest.param("\f", id="form-feed")],
)
def test_a_carriage_return_or_form_feed_stays_inside_its_word(tmp_path, line_break):
    # Neither is a line break or a word break for bash.
    result, received, marks = run_command(
        tmp_path, argdump(tmp_path), ["-a", f"x{line_break}marker"]
    )

    assert received == ["[-a]", f"[x{line_break}marker]"], result.stdout + result.stderr
    assert marks == []
    assert status(result) == "0"


def test_a_trailing_backslash_reaches_bash_c_as_written(tmp_path):
    # The entrypoint stays valid bash, and the command runs as bash -c reads it.
    service = argdump(tmp_path)
    result, received, _ = run_command(tmp_path, service, "a\\")
    direct = subprocess.run(
        ["bash", "-c", f"{service} a\\"],
        capture_output=True,
        text=True,
        env={**os.environ, "ARGS_OUT": str(tmp_path / "direct.txt")},
        check=False,
    )

    assert direct.returncode == 0, direct.stderr
    assert received == lines_of((tmp_path / "direct.txt").read_bytes().decode()), (
        result.stdout + result.stderr
    )


def test_a_backtick_runs_in_the_services_shell(tmp_path):
    # The assignment keeps the backtick: bash -c runs it, not the entrypoint.
    result, received, _ = run_command(tmp_path, argdump(tmp_path), "`printf hi`")

    assert received == ["[hi]"], result.stdout + result.stderr
    running = [
        line for line in result.stdout.splitlines() if line.startswith("Running")
    ]
    assert running == [f"Running command: {argdump(tmp_path)} `printf hi`"]


@pytest.mark.parametrize(
    "args",
    [pytest.param("'a", id="single-quote"), pytest.param('"a', id="double-quote")],
)
def test_an_unmatched_quote_fails_in_bash_c(tmp_path, args):
    # The entrypoint itself stays valid bash; bash -c refuses the command.
    result, received, _ = run_command(tmp_path, argdump(tmp_path), args)

    assert received is None, result.stdout
    assert status(result) == "2"


def test_a_placeholder_in_single_quotes_still_expands(tmp_path):
    # A manager shell-quotes each part after its placeholders were turned into
    # $(resolve_hostname ...): the assignment expands them all the same.
    result, received, _ = run_command(
        tmp_path,
        argdump(tmp_path),
        "-s '$(resolve_hostname picoquic_server ip):4443' "
        "'server_addr=$(resolve_hostname picoquic_server decimal)'",
        peers=["picoquic_server"],
        resolved=["picoquic_server"],
    )

    assert received == [
        "[-s]",
        f"[{PEER_IPV4}:4443]",
        f"[server_addr={PEER_DECIMAL}]",
    ], (
        result.stdout + result.stderr
    )


def test_a_backslash_does_not_keep_a_dollar_from_expanding(tmp_path):
    # Every $ is expanded when the command is assigned, the backslash before it
    # kept; bash -c then reads that backslash as a shell does. The lines run
    # with HOME set to tmp_path.
    result, received, _ = run_command(tmp_path, argdump(tmp_path), "'\\$HOME' \\$HOME")

    assert received == [f"[\\{tmp_path}]", f"[{tmp_path}]"], (
        result.stdout + result.stderr
    )


def test_a_wrapper_receives_the_quoted_command(tmp_path):
    result, received, _ = run_command(
        tmp_path,
        argdump(tmp_path),
        "-r '/srv/my docs'",
        wrapper='fakewrap --opt "$@"',
    )

    assert received == ["[-r]", "[/srv/my docs]"], result.stdout + result.stderr


def test_a_command_that_expands_to_nothing_runs_nothing(tmp_path):
    # The text is not blank, but the variable it names is unset. In a whole run
    # the dynamic linker check, left out here, stops the entrypoint before this.
    result, received, _ = run_command(tmp_path, "$UNSET_PROGRAM", "")

    assert received is None
    assert "WARNING: No command to run, skipping execution" in result.stdout
    assert status(result) == NO_COMMAND_STATUS


def test_a_peer_named_as_a_host_is_rewritten_and_an_absolute_path_is_kept(
    tmp_path,
):
    result, received, _ = run_command(
        tmp_path,
        argdump(tmp_path),
        "-r /data/picoquic_server_files -d /srv/picoquic_server/x "
        "-s picoquic_server --url=https://picoquic_server:4443/a "
        "-u user@picoquic_server 'picoquic_server' picoquic_server",
        peers=["picoquic_server"],
        resolved=["picoquic_server"],
    )

    assert received == [
        "[-r]",
        "[/data/picoquic_server_files]",
        "[-d]",
        "[/srv/picoquic_server/x]",
        "[-s]",
        f"[{PEER_IPV4}]",
        f"[--url=https://{PEER_IPV4}:4443/a]",
        "[-u]",
        f"[user@{PEER_IPV4}]",
        f"[{PEER_IPV4}]",
        f"[{PEER_IPV4}]",
    ], (
        result.stdout + result.stderr
    )


def test_a_binary_named_like_a_service_is_kept_and_the_target_rewritten(tmp_path):
    # lsquic's client binary is http_client; the target is lsquic's server.
    result, received, _ = run_command(
        tmp_path,
        str(tmp_path / "bin" / "http_client"),
        "-s lsquic_server:4443 -p /",
        peers=["lsquic_server"],
        resolved=["lsquic_server"],
    )

    assert received == ["[-s]", f"[{PEER_IPV4}:4443]", "[-p]", "[/]"], (
        result.stdout + result.stderr
    )
    assert "http_client" not in "\n".join(
        line for line in result.stdout.splitlines() if "WARNING" in line
    )


def test_a_name_that_does_not_resolve_is_kept_and_the_others_rewritten(tmp_path):
    result, received, _ = run_command(
        tmp_path,
        argdump(tmp_path),
        "-a ghost_server -s picoquic_server",
        peers=["ghost_server", "picoquic_server"],
        resolved=["picoquic_server"],
    )

    assert received == ["[-a]", "[ghost_server]", "[-s]", f"[{PEER_IPV4}]"], (
        result.stdout + result.stderr
    )
    assert (
        "WARNING: Could not resolve hostname 'ghost_server', keeping it in command"
        in result.stdout
    )


def test_a_service_name_without_a_role_suffix_is_kept(tmp_path):
    # mvfst's role argument: a service named "server" leaves it alone.
    result, received, _ = run_command(
        tmp_path,
        argdump(tmp_path),
        "-host=0.0.0.0 -mode=server",
        peers=["server", "client"],
        resolved=["server", "client"],
    )

    assert received == ["[-host=0.0.0.0]", "[-mode=server]"], (
        result.stdout + result.stderr
    )


@pytest.mark.parametrize(
    "fmt",
    [pytest.param("decimal", id="decimal"), pytest.param("hex", id="hex")],
)
def test_an_unresolved_decimal_or_hex_address_stops_the_run(tmp_path, fmt):
    result, received, _ = run_command(
        tmp_path,
        argdump(tmp_path),
        f"server_addr=$(resolve_hostname ghost_server {fmt}) -p 4443",
        peers=["ghost_server"],
    )

    assert received is None, result.stdout
    errors = [line for line in result.stdout.splitlines() if "ERROR" in line]
    assert any("ghost_server" in line for line in errors), result.stdout
    assert status(result) == UNRESOLVED_STATUS


@pytest.mark.parametrize(
    "address",
    [
        pytest.param("999.1.1.1\n", id="octet-out-of-range"),
        pytest.param("fe80::1\n", id="not-a-dotted-address"),
    ],
)
def test_a_decimal_address_that_is_no_ipv4_address_stops_the_run(tmp_path, address):
    # The peer's coordination file holds the value resolve_hostname reads.
    result, received, _ = run_command(
        tmp_path,
        argdump(tmp_path),
        "server_addr=$(resolve_hostname picoquic_server decimal) -p 4443",
        peers=["picoquic_server"],
        addresses={"picoquic_server": address},
    )

    assert received is None, result.stdout
    errors = [line for line in result.stdout.splitlines() if "ERROR" in line]
    assert any("picoquic_server" in line for line in errors), result.stdout
    assert status(result) == UNRESOLVED_STATUS


@pytest.mark.parametrize(
    "fmt",
    [pytest.param("decimal", id="decimal"), pytest.param("hex", id="hex")],
)
def test_an_unresolved_address_in_the_run_commands_environment_stops_the_run(
    tmp_path, fmt
):
    result, received, _ = run_command(
        tmp_path,
        argdump(tmp_path),
        "-p 4443",
        peers=["ghost_server"],
        environment={"SERVER_ADDR": f"@{{ghost_server:ip:{fmt}}}"},
    )

    assert received is None, result.stdout
    errors = [line for line in result.stdout.splitlines() if "ERROR" in line]
    assert any("ghost_server" in line for line in errors), result.stdout
    assert status(result) == UNRESOLVED_STATUS


def test_a_resolved_address_in_the_run_commands_environment_reaches_the_run(
    tmp_path,
):
    result, received, _ = run_command(
        tmp_path,
        argdump(tmp_path),
        '"$SERVER_ADDR"',
        peers=["picoquic_server"],
        resolved=["picoquic_server"],
        environment={"SERVER_ADDR": "@{picoquic_server:ip:decimal}"},
    )

    assert received == [f"[{PEER_DECIMAL}]"], result.stdout + result.stderr
    assert status(result) == "0"


def test_an_unresolved_dotted_address_does_not_stop_the_run(tmp_path):
    result, received, _ = run_command(
        tmp_path,
        argdump(tmp_path),
        "--peer=$(resolve_hostname ghost_server dotted)",
        peers=["ghost_server"],
    )

    assert received == ["[--peer=ghost_server]"], result.stdout + result.stderr
    assert status(result) == "0"


def test_an_unresolved_address_of_an_earlier_phase_does_not_stop_the_run(tmp_path):
    # A pre-run lookup's failure is in the file before the run step starts.
    result, received, _ = run_command(
        tmp_path,
        argdump(tmp_path),
        "server_addr=$(resolve_hostname picoquic_server decimal)",
        peers=["picoquic_server"],
        resolved=["picoquic_server"],
        unresolved="old_server\n",
    )

    assert received == [f"[server_addr={PEER_DECIMAL}]"], result.stdout + result.stderr
    assert status(result) == "0"


def test_the_unresolved_status_is_named_and_the_post_run_phase_still_runs(tmp_path):
    lines = lines_of(
        render(tmp_path, argdump(tmp_path), "-p 4443", post_run=["marker post-run"])
    )
    start = lines.index(STATUS_BLOCK_START)
    tail = lines[start : lines.index(ENTRYPOINT_EXIT, start) + 1]

    result, _, marks = run_lines(
        tmp_path,
        [*runner_functions(lines), f"RUN_STATUS={UNRESOLVED_STATUS}", *tail],
    )

    assert (
        "ERROR: Command not run: a decimal or hex address it needs did not resolve"
        in result.stdout.splitlines()
    ), result.stdout
    assert "unknown exit status" not in result.stdout
    assert marks == ["ran"], result.stdout + result.stderr
    assert result.returncode == UNRESOLVED_EXIT_CODE


def phase_lines(text, phase, end):
    """Return a phase's rendered lines, after the entrypoint's command runner.

    Args:
        text: The rendered entrypoint.
        phase: The phase's directory name, such as ``post-run``.
        end: The first line after the phase.
    """
    lines = lines_of(text)
    start = lines.index(f'PHASE_DIR="/app/logs/{phase}"')
    return [*runner_functions(lines), *lines[start : lines.index(end, start)]]


def test_a_post_run_glob_keeps_its_quotes(tmp_path):
    # The working directory holds qlog files, which an unquoted *.qlog would
    # match before find reads it.
    source = tmp_path / "qlogs"
    source.mkdir()
    (source / "a.qlog").write_text("a")
    (source / "b.qlog").write_text("b")
    (tmp_path / "x.qlog").write_text("x")
    (tmp_path / "y.qlog").write_text("y")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    text = render(
        tmp_path,
        argdump(tmp_path),
        "-p 4443",
        post_run=[
            f'find {source} -name "*.qlog" -exec cp {{}} {artifacts}/ \\; '
            "2>/dev/null || true;"
        ],
    )

    result, _, _ = run_lines(tmp_path, phase_lines(text, "post-run", POST_RUN_END))

    assert sorted(path.name for path in artifacts.iterdir()) == [
        "a.qlog",
        "b.qlog",
    ], (
        result.stdout + result.stderr
    )


def test_a_command_with_and_keeps_its_quotes(tmp_path):
    hosts = tmp_path / "hosts.txt"
    hosts.write_text("a b\n")
    out = tmp_path / "count.txt"
    text = render(
        tmp_path,
        argdump(tmp_path),
        "-p 4443",
        pre_run=[f'mkdir -p {tmp_path}/d && grep -c "a b" {hosts} > {out}'],
    )

    result, _, _ = run_lines(tmp_path, phase_lines(text, "pre-run", PRE_RUN_END))

    assert out.read_text().strip() == "1", result.stdout + result.stderr


@pytest.mark.parametrize(
    ("command", "logged"),
    [
        pytest.param(
            'true && grep -c "`marker` $HOME" /dev/null',
            "Executing command with && operator: ",
            id="and-operator",
        ),
        pytest.param(
            'X="`marker` $HOME"', "Executing variable assignment: ", id="assignment"
        ),
        pytest.param(
            "grep \"x 'y' `marker` $HOME\" /dev/null",
            "Executing command with nested quotes: ",
            id="nested-quotes",
        ),
        pytest.param("m`marker`$HOME", "Executing function call: ", id="function-call"),
    ],
)
def test_a_logged_command_is_printed_as_written_and_not_run(tmp_path, command, logged):
    text = render(tmp_path, argdump(tmp_path), "-p 4443", pre_run=[command])
    log_lines = [line for line in lines_of(text) if line.startswith(f'log "{logged}')]
    assert len(log_lines) == 1, text

    result, _, marks = run_lines(tmp_path, log_lines)

    assert f"{logged}{command}" in result.stdout.splitlines(), result.stdout
    assert marks == []


def test_a_function_name_read_from_a_command_runs_nothing(tmp_path):
    text = render(tmp_path, argdump(tmp_path), "-p 4443", pre_run=["m`marker`"])
    names = [line for line in lines_of(text) if line.startswith("FUNC_NAME=")]
    assert len(names) == 1, text

    result, _, marks = run_lines(tmp_path, [*names, 'echo "FUNC_NAME=$FUNC_NAME"'])

    assert "FUNC_NAME=m`marker`" in result.stdout.splitlines(), result.stdout
    assert marks == []
