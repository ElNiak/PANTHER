"""The entrypoint hands a phase command to the bash that runs it as it is written.

A critical command of one line, alone or with ``&&``, runs in a bash of its own.
That bash alone reads the text: a dollar in it is expanded once, by that bash,
and the value is not read again as shell. The one thing replaced before is a
``$(resolve_hostname NAME FORMAT)`` placeholder, inside single quotes too.

A command of one word calls the function of that name when the entrypoint has
one, and else runs as any command does; one whose name is empty fails. The
entrypoint's own checks, ``ldd`` and ``uname``, keep their records beside those
of the pre-run commands.

Each case renders an entrypoint as the compose environment does and runs the
whole script in this machine's bash. Its ``/app`` and ``/opt`` are folders of the
test, and stand-ins replace the programs of the image. No container starts.
"""

import logging
import subprocess
from types import SimpleNamespace

import pytest

from panther.core.command_processor import ShellCommand
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

SERVICE = "svc_client"
SECRET = "pa55-hidden"
# The line around a command's output in a phase's stdout.log.
EDGE = "-" * 40
IVY_TEST = "quic_server_test_stream"

STAND_INS = {
    "srv": "exit 0\n",
    "setsid": 'exec "$@"\n',
    "ldd": "echo ldd\n",
    "hostname": "echo 10.0.0.2\n",
    "getent": "exit 2\n",
    "nslookup": "exit 1\n",
    "ping": "exit 1\n",
    # Programs that take no argument
    "tool": "echo tool ran\n",
    "fails": "exit 7\n",
    # What the Ivy tester's compile phase starts
    "sudo": "exit 0\n",
    "ivyc": 'for part in "" .cpp .h; do echo "$*" > "'
    + IVY_TEST
    + '$part"; done\necho "compiled in $PWD"\n',
}


class Service:
    """A service manager with the members the entrypoint render reads."""

    def __init__(self, phases, environments, run_environment):
        self.service_name = SERVICE
        self.implementation_name = "picoquic"
        self.environments = environments
        self.volumes = []
        self.service_config_to_test = SimpleNamespace(ports=[])
        self.run_cmd = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": [],
            "post_run_cmds": [],
            "run_cmd": {
                "command_binary": "srv",
                "command_args": "",
                "timeout": None,
                "environment": run_environment,
            },
            **phases,
        }

    def is_tester(self):
        return False


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Leave no environment subscribed to the process-wide event manager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


def run_entrypoint(
    folder, environments=None, run_environment=None, traced=False, **phases
):
    """Render a service's entrypoint, run it, and return what it left.

    Args:
        folder: A folder of the test.
        environments: The service's environment, which the script exports.
        run_environment: The run command's own environment.
        traced: Whether the script and each bash it starts trace, as with an
            exported SHELLOPTS.
        **phases: The service's phases that are not empty, such as
            ``pre_run_cmds``.

    Returns:
        The exit code, the console's text, the messages the script logged, and
        the text of each file under /app/logs by its path there.
    """
    out = folder / "render"
    out.mkdir()
    events = EventManager()
    compose = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(out),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    service = Service(phases, environments or {}, run_environment or {})
    compose.services_managers = [service, SimpleNamespace(service_name="peer_server")]
    compose.initialize(None, out, events, None)
    rendered = out / "entrypoint.sh"
    compose.generate_entrypoint_with_structured_args(
        service,
        {"output_dir": str(out), "log_dir": str(out / "logs")},
        "run_timestamp",
        rendered,
        out / "entrypoint_template.sh",
    )
    bin_dir, app = folder / "bin", folder / "app"
    bin_dir.mkdir()
    for name, body in STAND_INS.items():
        (bin_dir / name).write_text("#!/bin/sh\n" + body)
        (bin_dir / name).chmod(0o755)
    (app / "logs").mkdir(parents=True)
    (app / "coordination").mkdir()
    (app / "coordination" / ".cleanup_done").touch()
    (app / "coordination" / "peer_server_ip.txt").write_text("10.0.0.9\n")
    (folder / ".bashrc").touch()
    script = folder / "run.sh"
    script.write_text(
        rendered.read_text()
        .replace("/app/", f"{app}/")
        .replace("/opt/", f"{folder}/opt/")
    )
    ran = subprocess.run(
        ["/bin/bash", str(script)],
        cwd=folder,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(folder),
            **({"SHELLOPTS": "xtrace"} if traced else {}),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=60,
    )
    logs = {
        str(path.relative_to(app / "logs")): path.read_text()
        for path in sorted((app / "logs").rglob("*"))
        if path.is_file()
    }
    return SimpleNamespace(
        exit=ran.returncode,
        console=ran.stdout,
        logged=[
            line.split("] ", 1)[-1]
            for line in logs[f"{SERVICE}_entrypoint.log"].splitlines()
        ],
        logs=logs,
    )


def output_of(ran, number, phase="pre-run"):
    """Return what a phase's command wrote to its stdout, by its number."""
    text = ran.logs[f"{phase}/stdout.log"]
    block = text.split(f"=== Command {number} ===\n")[1]
    return block.split(EDGE + "\n")[1]


def one_line(text):
    """Return a command that goes the way of one line with exactly this text.

    ShellCommand cuts blanks and line ends at both ends, and sends a text of
    several lines, or one with quotes inside quotes, another way.
    """
    joined = text.startswith("true && ")
    command = ShellCommand("true && tool x" if joined else "tool x")
    command.command = text
    return command


# The text arrives as it is written.

# A bash before 4.4, such as the 3.2 of macOS, drops a backslash at the very end; a
# later one prints it. The same bash, given the text alone, says what to expect. So
# only a later one shows it when PANTHER itself drops the backslash.
AS_THIS_BASH_PRINTS_IT = object()

TEXTS = [
    pytest.param("/bin/echo x \\", AS_THIS_BASH_PRINTS_IT, id="backslash-at-the-end"),
    pytest.param("/bin/echo x\n\n\n", "x\n", id="blank-lines-at-the-end"),
    pytest.param("/bin/echo\t'a\tb'\t", "a\tb\n", id="tabs"),
    pytest.param("/bin/echo '('", "(\n", id="opening-parenthesis"),
    pytest.param("/bin/echo ')'", ")\n", id="closing-parenthesis"),
    pytest.param("/bin/echo \\`", "`\n", id="backquote"),
    pytest.param("cat <<'E'\n$1 ) \\\nE", "$1 ) \\\n", id="its-own-here-document"),
    pytest.param("/bin/echo" + " x" * 50_000, "x " * 49_999 + "x\n", id="100-kB"),
]


@pytest.mark.parametrize("before", ["", "true && "], ids=["alone", "and"])
@pytest.mark.parametrize(("text", "printed"), TEXTS)
def test_a_text_arrives_as_it_is_written(tmp_path, text, printed, before):
    if printed is AS_THIS_BASH_PRINTS_IT:
        printed = subprocess.check_output(["/bin/bash", "-c", before + text], text=True)
        assert printed in ("x\n", "x \\\n")

    ran = run_entrypoint(tmp_path, pre_run_cmds=[one_line(before + text)])

    assert ran.exit == 0, ran.console[-500:]
    assert (
        f"Starting execution of {before}{text}\nIs Multiline: false\n"
        in ran.logs["pre-run/stdout.log"]
    )
    assert output_of(ran, 1) == printed


# Quotes, backslashes, dollars, a backquote, letters beyond ASCII and empty lines.
# The first line keeps the text that the bash got; the comment is only carried.
EVERY_KIND = """/usr/bin/printf %s "$BASH_EXECUTION_STRING" > received

# 'one' '' "two" it's '\\'' \\ \\\\ $NAME ${NAME} $(tool) $$ ` é ü ß 日本 %s \\n ! PEER

: end\\"""


@pytest.mark.parametrize(
    "after", ["", "\n", "\n\n"], ids=["end", "line-end", "empty-line"]
)
@pytest.mark.parametrize("before", ["", "true && "], ids=["alone", "and"])
@pytest.mark.parametrize(
    ("peer", "address"),
    [("", ""), ("$(resolve_hostname peer_server dotted)", "10.0.0.9")],
    ids=["as-it-is", "placeholder"],
)
def test_a_text_of_every_kind_arrives_byte_for_byte(
    tmp_path, peer, address, before, after
):
    text = before + EVERY_KIND + after

    ran = run_entrypoint(
        tmp_path,
        environments={"NAME": "value"},
        pre_run_cmds=[one_line(text.replace("PEER", peer))],
    )

    assert ran.exit == 0, ran.logs["pre-run/stderr.log"]
    received = (tmp_path / "received").read_bytes()
    # The entrypoint has the same bash read .bashrc before the command
    assert received.startswith(b"source  ~/.bashrc; ")
    received = received.removeprefix(b"source  ~/.bashrc; ")
    assert received == text.replace("PEER", address).encode()


def test_a_case_pattern_may_follow_an_and(tmp_path):
    ran = run_entrypoint(
        tmp_path, pre_run_cmds=["true && case x in x) /bin/echo y;; esac"]
    )

    assert ran.exit == 0, ran.console[-500:]
    assert output_of(ran, 1) == "y\n"


def test_blank_lines_stay_when_a_placeholder_is_replaced(tmp_path):
    # The blank after "$(" is the only form of the call in this script
    text = "/bin/echo '$( resolve_hostname peer_server dotted)'\n\n"

    ran = run_entrypoint(tmp_path, pre_run_cmds=[one_line(text)])

    assert (
        "Starting execution of /bin/echo '10.0.0.9'\n\n\nIs Multiline: false\n"
        in ran.logs["pre-run/stdout.log"]
    )
    assert output_of(ran, 1) == "10.0.0.9\n"


@pytest.mark.parametrize("before", ["", "true && "], ids=["alone", "and"])
@pytest.mark.parametrize("text", ["/bin/echo (", "/bin/echo )"])
def test_a_syntax_error_is_the_failure_of_its_command(tmp_path, text, before):
    ran = run_entrypoint(
        tmp_path, pre_run_cmds=["/bin/echo first", before + text, "tool"]
    )

    assert output_of(ran, 1) == "first\n"
    assert ran.exit != 0
    assert ran.logs["pre-run/cmd-2-status.txt"] == f"{ran.exit}\n"
    assert f"ERROR: Command failed with exit status {ran.exit}" in ran.logged
    assert "=== Command 3 ===" not in ran.logs["pre-run/stdout.log"]


@pytest.mark.parametrize("option", ["set -e", "trap 'exit 9' ERR"])
def test_the_text_arrives_when_a_command_made_errors_end_the_script(tmp_path, option):
    """A command of several lines runs in the script's shell and can set this.

    The address file of ``bad`` holds no address, so its name stays the answer.
    """
    ran = run_entrypoint(
        tmp_path,
        pre_run_cmds=[
            f"{option}\necho 1.2.3 > app/coordination/bad_ip.txt",
            "/bin/echo alone",
            "true && /bin/echo '$(resolve_hostname peer_server dotted)'",
            "/bin/echo '$(resolve_hostname bad dotted)'",
            "true && /bin/echo '$(resolve_hostname bad dotted)'",
            "tool",
        ],
    )

    assert output_of(ran, 2) == "alone\n"
    assert output_of(ran, 3) == "10.0.0.9\n"
    assert output_of(ran, 4) == output_of(ran, 5) == "bad\n"
    assert output_of(ran, 6) == "tool ran\n"


# One reading of the text.

READINGS = [
    pytest.param("/usr/bin/awk '{print $1}' words", "one\n", id="field-of-awk"),
    pytest.param("false; /bin/echo $?", "1\n", id="last-status"),
    pytest.param("/bin/echo $PROBE", "a;echo X\n", id="value-with-a-semicolon"),
    pytest.param("/bin/echo '$PROBE'", "$PROBE\n", id="name-in-single-quotes"),
    pytest.param('/bin/echo "$QUOTED"', 'a"  b\n', id="value-with-a-double-quote"),
    pytest.param("/bin/echo $LATER", "$HOME\n", id="value-that-names-a-variable"),
    pytest.param("/bin/echo [$PHASE_DIR]", "[]\n", id="variable-not-exported"),
    pytest.param("/bin/echo \\$PROBE", "$PROBE\n", id="escaped-dollar"),
]


@pytest.mark.parametrize("joined", [False, True], ids=["alone", "and"])
@pytest.mark.parametrize(("command", "printed"), READINGS)
def test_only_the_bash_that_runs_a_command_reads_it(tmp_path, command, printed, joined):
    (tmp_path / "words").write_text("one two\n")
    command = f"true && {command}" if joined else command

    ran = run_entrypoint(
        tmp_path,
        environments={"PROBE": "a;echo X", "QUOTED": 'a"  b', "LATER": "$$HOME"},
        pre_run_cmds=[command],
    )

    assert output_of(ran, 1) == printed, ran.logs["pre-run/stderr.log"]
    assert ran.exit == 0
    # The line above the output shows the text, not the values
    assert f"Starting execution of {command}\n" in ran.logs["pre-run/stdout.log"]


@pytest.mark.parametrize("joined", [False, True], ids=["alone", "and"])
def test_a_placeholder_is_replaced_wherever_it_stands(tmp_path, joined):
    command = (
        "/bin/echo '$(resolve_hostname peer_server dotted):$PORT "
        "$(resolve_hostname peer_server hex) $( resolve_hostname peer_server HEX ) "
        "$(resolve_hostname peer_server) $(resolve_hostname peer_server dotted) "
        "$(resolve_hostname peer-server.1 dotted)' "
        "$(resolve_hostname peer_server decimal) $(resolve_hostname ghost_server "
        "dotted) $(resolve_hostname $PEER hex)"
    )

    ran = run_entrypoint(
        tmp_path,
        environments={"PEER": "peer_server", "PORT": "4443"},
        pre_run_cmds=[
            "/bin/echo 10.0.0.7 > app/coordination/peer-server.1_ip.txt",
            f"true && {command}" if joined else command,
        ],
    )

    assert output_of(ran, 2) == (
        "10.0.0.9:$PORT 0x0A000009 10.0.0.9 10.0.0.9 10.0.0.9 10.0.0.7 "
        "167772169 ghost_server 0x0A000009\n"
    )


@pytest.mark.parametrize("before", ["", "true && "], ids=["alone", "and"])
def test_a_command_with_a_secret_and_a_placeholder_shows_no_secret(tmp_path, before):
    ran = run_entrypoint(
        tmp_path,
        traced=True,
        pre_run_cmds=[
            f"{before}srv --password {SECRET} "
            "'$(resolve_hostname peer_server dotted)' $1",
        ],
    )

    assert ran.exit == 0
    assert (
        f"Starting execution of {before}srv --password=<MASKED> "
        "'$(resolve_hostname peer_server dotted)' $1\n"
    ) in ran.logs["pre-run/stdout.log"]
    assert SECRET not in ran.console
    assert [path for path, text in ran.logs.items() if SECRET in text] == []
    traces = ran.logs["pre-run/stderr.log"]
    assert traces.count(f"+ {before}srv --password=") == 1


# Commands of one word.


@pytest.mark.parametrize(
    ("command", "printed"),
    [
        pytest.param("tool", "tool ran\n", id="program"),
        pytest.param("./bin/tool", "tool ran\n", id="path"),
        pytest.param("$TOOL", "tool ran\n", id="variable"),
    ],
)
def test_a_program_without_arguments_runs(tmp_path, command, printed):
    ran = run_entrypoint(
        tmp_path,
        environments={"TOOL": "tool"},
        pre_run_cmds=[command, "/bin/echo next"],
    )

    assert ran.exit == 0, ran.logged[-1]
    assert output_of(ran, 1) == printed
    assert output_of(ran, 2) == "next\n"
    assert [line for line in ran.logged if line.startswith("ERROR")] == []


@pytest.mark.parametrize(
    ("command", "status"),
    [pytest.param("fails", 7, id="fails"), pytest.param("nosuch", 127, id="missing")],
)
def test_one_word_that_fails_ends_the_phase_with_its_status(tmp_path, command, status):
    ran = run_entrypoint(tmp_path, pre_run_cmds=[command, "/bin/echo next"])

    assert ran.exit == status
    assert ran.logs["pre-run/cmd-1-status.txt"] == f"{status}\n"
    assert "=== Command 2 ===" not in ran.logs["pre-run/stdout.log"]
    # What the script did is in its log, and bash's own message in the phase's
    assert (
        f"No function has this name, running it as a command: {command} "
        "(status 127 means that there is no such command either)"
    ) in ran.logged
    missing = "nosuch: command not found" in ran.logs["pre-run/stderr.log"]
    assert missing is (status == 127)


@pytest.mark.parametrize(
    ("command", "shown"),
    [
        pytest.param("$NOT_SET", "$NOT_SET", id="variable"),
        pytest.param(
            f"${{NOT_SET:+password={SECRET}}}",
            "${NOT_SET:+password=<REDACTED>",
            id="secret",
        ),
    ],
)
def test_one_word_without_a_value_ends_the_phase(tmp_path, command, shown):
    ran = run_entrypoint(tmp_path, pre_run_cmds=[command, "/bin/echo next"])

    assert ran.exit == 1
    assert f"ERROR: The command has an empty name: {shown}" in ran.logged
    assert "=== Command 2 ===" not in ran.logs["pre-run/stdout.log"]
    assert SECRET not in ran.console


@pytest.mark.parametrize(
    ("commands", "called"),
    [
        pytest.param(["tool() {\n  log called\n}", "tool"], "called", id="a-commands"),
        pytest.param(["set_environment"], None, id="the-scripts-own"),
    ],
)
def test_one_word_calls_the_function_of_that_name(tmp_path, commands, called):
    ran = run_entrypoint(tmp_path, pre_run_cmds=commands)

    assert ran.exit == 0
    assert called is None or called in ran.logged
    assert "tool ran" not in ran.logs["pre-run/stdout.log"]
    assert [line for line in ran.logged if line.startswith("No function")] == []


@pytest.mark.parametrize(
    ("command", "logged", "printed"),
    [
        pytest.param(
            'TARGET_IP=127.0.0.1; echo "$TARGET_IP"',
            "Executing variable assignment: {command}",
            "127.0.0.1\n",
            id="assignment",
        ),
        pytest.param(
            "set -f; echo *",
            "Executing shell builtin: {command}",
            "*\n",
            id="builtin",
        ),
        pytest.param(
            "while [ ! -f ready.log ]; do touch ready.log; echo waited; done",
            "Executing multi-line PRE_RUN command #1",
            "waited\n",
            id="loop",
        ),
        pytest.param(
            """bash -c 'echo "in ${USE:-no} use"'""",
            "Executing command with nested quotes: {command}",
            "in no use\n",
            id="nested-quotes",
        ),
    ],
)
def test_each_kind_of_one_line_command_runs_whole(tmp_path, command, logged, printed):
    """The log names the kind; a loop goes the way of several lines."""
    ran = run_entrypoint(tmp_path, pre_run_cmds=[command, "/bin/echo next"])

    assert ran.exit == 0, ran.console
    assert logged.format(command=command) in ran.logged
    assert output_of(ran, 1) == printed
    assert output_of(ran, 2) == "next\n"


def test_only_bash_itself_names_a_secret_in_one_missing_word(tmp_path):
    ran = run_entrypoint(
        tmp_path, traced=True, pre_run_cmds=[f"./nosuch?password={SECRET}"]
    )

    assert [line for line in ran.logged if SECRET in line] == []
    # The line that names the call, and the one that says it is a command
    assert len([line for line in ran.logged if "password=<REDACTED>" in line]) == 2
    assert ran.exit == 127
    assert SECRET not in ran.console + ran.logs["pre-run/stdout.log"]
    # The trace line hides it. bash's own message about the missing program does not
    named = [x for x in ran.logs["pre-run/stderr.log"].splitlines() if "nosuch" in x]
    assert len(named) == 2
    assert named[0] == "+ ./nosuch?password=<REDACTED>"
    assert f"./nosuch?password={SECRET}: No such file or directory" in named[1]


# The records of the script's own checks.


def test_the_own_checks_leave_the_records_of_the_first_commands(tmp_path):
    ran = run_entrypoint(
        tmp_path,
        run_environment={"RUN_ONLY": "yes"},
        pre_run_cmds=[
            ShellCommand("fails", is_critical=False),
            ShellCommand("sh -c 'exit 3'", is_critical=False),
        ],
    )

    assert ran.exit == 0
    records = {
        path.removeprefix("pre-run/cmd-"): text
        for path, text in ran.logs.items()
        if path.startswith("pre-run/cmd-")
    }
    assert {
        name.removesuffix("-status.txt"): text
        for name, text in records.items()
        if name.endswith("-status.txt")
    } == {"1": "7\n", "2": "3\n", "ldd": "0\n", "uname": "0\n"}
    # The run command's environment is set after the pre-run commands
    assert {
        name.removesuffix("-env.env"): "RUN_ONLY=yes\n" in text
        for name, text in records.items()
        if name.endswith("-env.env")
    } == {"1": False, "2": False, "ldd": True, "uname": True}
    assert [
        line
        for line in ran.logs["pre-run/stdout.log"].splitlines()
        if line.startswith("=== Command ")
    ] == [f"=== Command {name} ===" for name in ("1", "2", "ldd", "uname")]


# The commands of the Ivy tester's compile phase, the shipped ones with a dollar.


def test_the_ivy_testers_compile_commands_give_what_they_gave(tmp_path):
    ivy = pytest.importorskip(
        "panther.plugins.services.testers.panther_ivy.ivy_command_mixin"
    )

    class Tester(ivy.IvyCommandMixin):
        """The Ivy tester's command generation, for one QUIC server test."""

        def __init__(self):
            self.service_name = "ivy_client"
            self.role = SimpleNamespace(name="client")
            self.logger = logging.getLogger("phase-commands-test")
            self.test_to_compile = IVY_TEST
            self.env_protocol_model_path = "/opt/panther_ivy/protocol-testing/quic"
            self.service_config_to_test = SimpleNamespace(
                implementation=SimpleNamespace(use_system_models=False),
                internal_iterations_per_test=3,
            )
            super().__init__()

        def get_protocol_name(self):
            return "quic"

    opt, egg = tmp_path / "opt", tmp_path / "egg"
    picotls = opt / "picotls"
    model = opt / "panther_ivy" / "protocol-testing" / "quic"
    for path in (
        picotls / "libpicotls-core.a",
        picotls / "include" / "picotls.h",
        picotls / "include" / "picotls" / "minicrypto.h",
        model / "quic_utils" / "quic_ser_deser.h",
        model / "quic_stack" / "quic_frame.ivy",
        model / "quic_tests" / "server_tests" / f"{IVY_TEST}.ivy",
        opt / "panther_ivy" / "ivy" / "include" / "1.7" / "collections.ivy",
        opt / "panther_ivy" / "ivy" / "lib" / "libz3.so",
        egg / "ivy" / "include" / "1.7" / "order.ivy",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(path.name)

    ran = run_entrypoint(
        tmp_path,
        environments={"EGGS": str(tmp_path), "PYTHON_IVY_DIR": "$EGGS/egg"},
        compile_cmds=Tester().generate_ivy_compile_commands(),
    )

    assert ran.exit == 0, ran.logs["compile/stderr.log"]
    compiled = f"{IVY_TEST}.ivy"
    include = egg / "ivy" / "include" / "1.7"
    assert {path.name for path in include.iterdir()} == {
        "order.ivy",
        "collections.ivy",
        "quic_frame.ivy",
        "quic_ser_deser.h",
        *(IVY_TEST + part for part in ("", ".cpp", ".h", ".ivy")),
    }
    assert (egg / "ivy" / "lib" / "libpicotls-core.a").is_file()
    assert (egg / "ivy" / "include" / "picotls" / "minicrypto.h").is_file()
    assert (model / "build" / IVY_TEST).read_text().endswith(f" {compiled}\n")
    assert ran.logs[f"compile/{IVY_TEST}.cpp"].endswith(f" {compiled}\n")
    assert f"compiled in {include}\n" in ran.logs["compile/ivy_compile.log"]
    # Only the lines that show the commands differ: they name the variable
    shown = ran.logs["compile/stdout.log"]
    assert f"Starting execution of cp $PYTHON_IVY_DIR/ivy/include/1.7/{IVY_TEST} " in (
        shown
    )
    assert " && echo $PATH && ivyc " in shown
    assert str(egg) not in shown
