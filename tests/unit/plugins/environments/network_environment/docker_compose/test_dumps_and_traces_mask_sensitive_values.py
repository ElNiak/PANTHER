"""What a service's entrypoint saves of its environment and its trace hides secrets.

The entrypoint dumps its environment before each phase command and once in
``env.log``, and bash traces each command into the phase's and the run
command's ``stderr.log``. The dumps show a placeholder for each sensitive
variable, and bash traces no command that carries a secret: one line shows what
ran. The commands themselves, and the processes they start, keep the values.

Each case renders an entrypoint as the compose environment does and runs the
whole script in this machine's bash. Its ``/app`` is a folder of the test, and
the programs of the image that this machine lacks are stand-ins. No container
starts.
"""

import logging
import shlex
import subprocess
from types import SimpleNamespace

import pytest

from panther.core import command_processor
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.services.service_manager_mixin import ServiceManagerMixin

SECRET = "pa55-hidden"
ENVIRONMENT = {"API_TOKEN": SECRET, "PLAIN": "v"}

STAND_INS = {
    # The service: it keeps the words it receives and exits as it is told
    "srv": 'for word in "$@"; do echo "$word" >> "$RECEIVED"; done\nexit $ENDS_WITH\n',
    "setsid": 'exec "$@"\n',
    "timeout": 'shift\nexec "$@"\n',
    "fakewrap": 'exec "$@"\n',
    "ldd": "echo ldd\n",
    "hostname": "echo 10.0.0.2\n",
    "getent": "exit 2\n",
    "nslookup": "exit 1\n",
    "ping": "exit 1\n",
}


class Service:
    """A service manager with the members the entrypoint render reads."""

    def __init__(self, environments, pre_run, run, traces_children):
        """Build the commands, those of pre-compile as every service gets them."""
        self.service_name = "svc_client"
        self.implementation_name = "picoquic"
        self.environments = environments
        self.volumes = []
        self.service_config_to_test = SimpleNamespace(ports=[], timeout=5)
        self.logger = logging.getLogger("entrypoint-secrets-test")
        self.run_cmd = {
            "pre_compile_cmds": (
                ServiceManagerMixin.generate_pre_compile_commands(self)
                if traces_children
                else []
            ),
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": pre_run,
            "post_run_cmds": ["echo post"],
            "run_cmd": {"command_binary": "srv", "command_args": "", **run},
        }

    def emit_command_generation_started(self, phase):
        """Send no event."""

    def is_tester(self):
        """Tell that the service is an implementation under test."""
        return False


def render(folder, service):
    """Render a service's entrypoint the way the compose environment does."""
    folder.mkdir()
    EventManager.reset_instance()
    events = EventManager()
    compose = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(folder),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    services = [service, SimpleNamespace(service_name="peer_server")]
    compose.services_managers = services
    compose.initialize(None, folder, events, None)
    compose.services_managers = services
    script = folder / "entrypoint.sh"
    compose.generate_entrypoint_with_structured_args(
        service,
        {"output_dir": str(folder), "log_dir": str(folder / "logs")},
        "run_timestamp",
        script,
        folder / "entrypoint_template.sh",
    )
    EventManager.reset_instance()
    return script.read_text()


def run_entrypoint(
    folder,
    pre_run=(),
    environments=None,
    run=None,
    traces_children=True,
    traced=True,
    ends_with=0,
    inherited=None,
    errors_apart=False,
):
    """Render a service's entrypoint, run it, and return what it left.

    Args:
        folder: A folder of the test.
        pre_run: The service's pre-run commands.
        environments: The service's environment.
        run: The entries of its run command that differ from the default's.
        traces_children: Whether the service has the pre-compile commands every
            service gets, which make each child bash trace.
        traced: Whether bash runs the script with -x, as a container does.
        ends_with: The status the service exits with.
        inherited: Other variables bash starts with, which the service does not
            name.
        errors_apart: Whether the console holds standard output only.

    Returns:
        The exit code, the text of the console, the text of standard error where
        it is apart, the text of each file under /app/logs by its path there,
        and the words the service received.
    """
    environments = ENVIRONMENT if environments is None else environments
    service = Service(environments, list(pre_run), run or {}, traces_children)
    script = render(folder / "render", service)
    bin_dir, app = folder / "bin", folder / "app"
    bin_dir.mkdir()
    for name, body in STAND_INS.items():
        # The real setsid and timeout hand on every variable they get. An sh that
        # is dash, as on Ubuntu, drops the ones that hold exported functions.
        (bin_dir / name).write_text("#!/bin/bash\n" + body)
        (bin_dir / name).chmod(0o755)
    (app / "logs").mkdir(parents=True)
    (app / "coordination").mkdir()
    (app / "coordination" / ".cleanup_done").touch()
    (app / "coordination" / "peer_server_ip.txt").write_text("10.0.0.9\n")
    (folder / ".bashrc").touch()
    (folder / "run.sh").write_text(script.replace("/app/", f"{app}/"))
    ran = subprocess.run(
        ["/bin/bash", *(["-x"] if traced else []), str(folder / "run.sh")],
        cwd=folder,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(folder),
            "ROLE": "client",
            "RECEIVED": str(folder / "received"),
            "ENDS_WITH": str(ends_with),
            **environments,
            **(inherited or {}),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if errors_apart else subprocess.STDOUT,
        text=True,
        timeout=60,
    )
    received = folder / "received"
    return SimpleNamespace(
        exit=ran.returncode,
        console=ran.stdout.replace(f"{app}/", "/app/"),
        errors=ran.stderr,
        logs={
            str(path.relative_to(app / "logs")): path.read_text().replace(
                f"{app}/", "/app/"
            )
            for path in sorted((app / "logs").rglob("*"))
            if path.is_file()
        },
        received=received.read_text().splitlines() if received.exists() else None,
    )


def own_shell_command(text):
    """Return a command that the entrypoint runs in its own shell."""
    return command_processor.ShellCommand(text, is_environment_variable_assignment=True)


def files_that_show(ran, text):
    """Return the paths of the saved files that hold a text."""
    return [path for path, saved in ran.logs.items() if text in saved]


def console_lines_that_show_a_command(ran):
    """Return the console's lines that hold the secret, but for the exports.

    Bash traces the script's own exports of the service's environment there.
    """
    return [
        line
        for line in ran.console.splitlines()
        if SECRET in line and "API_TOKEN=" not in line
    ]


# The dumps of the environment.


def test_every_dump_shows_placeholders(tmp_path):
    ran = run_entrypoint(
        tmp_path,
        pre_run=[
            command_processor.ShellCommand(
                f"export LATE_SECRET={SECRET}", is_environment_variable_assignment=True
            ),
            'printenv API_TOKEN > "$HOME/held"',
            'printenv LATE_SECRET >> "$HOME/held"',
        ],
        run={"environment": {"RUN_PASSWORD": SECRET, "RUN_PLAIN": "rp"}},
    )
    dumps = {
        path: saved.splitlines()
        for path, saved in ran.logs.items()
        if path == "env.log" or path.endswith("-env.env")
    }

    assert ran.exit == 0
    assert "pre-run/cmd-2-env.env" in dumps
    # The command's own process holds the values
    assert (tmp_path / "held").read_text().splitlines() == [SECRET, SECRET]
    for path, lines in dumps.items():
        assert "API_TOKEN=<TOKEN>" in lines, path
        assert "PLAIN=v" in lines, path
    assert "LATE_SECRET=<SECRET>" in dumps["pre-run/cmd-2-env.env"]
    assert "RUN_PASSWORD=<REDACTED>" in dumps["post-run/cmd-1-env.env"]
    assert "RUN_PLAIN=rp" in dumps["post-run/cmd-1-env.env"]
    # A variable shows only where it is set
    assert not [line for line in dumps["env.log"] if line.startswith("RUN_PASSWORD")]
    assert files_that_show(ran, SECRET) == []


@pytest.mark.parametrize(
    "command",
    [
        "read LATE_TOKEN < held; export LATE_TOKEN",
        "read -r _ LATE_TOKEN < held; export -- LATE_TOKEN",
        'printf -v LATE_TOKEN %s "$(cat held)"; export LATE_TOKEN',
        'printf -v "LATE_TOKEN" %s "$(cat held)"; export LATE_TOKEN',
        "LATE_TOKEN+=$(cat held); export LATE_TOKEN",
        "set -a; read LATE_TOKEN < held; set +a",
    ],
    ids=[
        "read",
        "read two",
        "printf",
        "printf, quoted",
        "added to",
        "exported by an option",
    ],
)
def test_a_variable_a_command_sets_is_masked_in_each_later_dump(tmp_path, command):
    (tmp_path / "held").write_text(f"{SECRET} {SECRET}\n")

    ran = run_entrypoint(
        tmp_path,
        pre_run=[
            command_processor.ShellCommand(
                command, is_environment_variable_assignment=True
            ),
            "echo after",
        ],
    )

    assert ran.exit == 0
    assert "LATE_TOKEN=<TOKEN>" in ran.logs["pre-run/cmd-2-env.env"].splitlines()
    assert files_that_show(ran, SECRET) == []
    assert console_lines_that_show_a_command(ran) == []


@pytest.mark.parametrize(
    "name",
    ["LATE_PASSPHRASE", '"LATE_PASSPHRASE"', "'LATE_PASSPHRASE'"],
    ids=["bare", "double quotes", "single quotes"],
)
def test_a_value_printf_writes_to_a_sensitive_variable_is_not_traced(tmp_path, name):
    # No pattern reads this name; bash would trace the value as printf's argument
    command = f'printf -v {name} %s "$(cat held)"; export LATE_PASSPHRASE'
    (tmp_path / "held").write_text(SECRET)

    ran = run_entrypoint(
        tmp_path,
        pre_run=[
            command_processor.ShellCommand(
                command, is_environment_variable_assignment=True
            ),
            "echo after",
        ],
    )

    dump = ran.logs["pre-run/cmd-2-env.env"].splitlines()
    assert ran.exit == 0
    assert "LATE_PASSPHRASE=<REDACTED>" in dump
    assert f"+ {command}" in ran.console.splitlines()
    assert files_that_show(ran, SECRET) == []
    assert console_lines_that_show_a_command(ran) == []


def _env_log_command(environments):
    service = Service(environments, [], {}, True)
    return service.run_cmd["pre_compile_cmds"][-1].command


def test_the_env_log_command_without_a_secret_only_reads_the_addresses():
    assert _env_log_command({"PLAIN": "v", "X": "$PLAIN"}) == (
        "env | LC_ALL=C sed 's|://[^/[:space:]][^/[:space:]]*@|://<REDACTED>@|g'"
        " >> /app/logs/env.log"
    )


def test_the_env_log_command_runs_in_the_shell_of_an_image_build(tmp_path):
    # A build step may run it in sh, which is not bash on every image
    command = _env_log_command(
        {**ENVIRONMENT, "my.token": SECRET, "LOGIN": "$API_TOKEN", "AGAIN": "${LOGIN}"}
    )

    subprocess.run(
        ["/bin/sh", "-c", command.replace("/app/logs", str(tmp_path))],
        env={
            "PATH": "/usr/bin:/bin",
            **ENVIRONMENT,
            "my.token": SECRET,
            "LOGIN": SECRET,
            "AGAIN": SECRET,
            "TYPED": f"pg://admin:{SECRET}@db/x",
        },
        check=True,
    )

    saved = (tmp_path / "env.log").read_text().splitlines()
    assert {"API_TOKEN=<TOKEN>", "my.token=<TOKEN>", "PLAIN=v"} <= set(saved)
    assert {"LOGIN=<REDACTED>", "AGAIN=<REDACTED>"} <= set(saved)
    assert "TYPED=pg://<REDACTED>@db/x" in saved
    assert not [line for line in saved if SECRET in line]


# A variable that takes in a secret, one that does so through another, and an
# address with a password typed in it, beside values that hold no secret.
TAKING_IN = {
    "DB_PASSWORD": SECRET,
    "DSN": "pg://$DB_PASSWORD@db/x",
    "THIRD": "${DSN}?a=b",
    "TYPED": f"pg://admin:{SECRET}@db/x",
    "PLAIN": "v",
    "COPY": "$PLAIN/w",
}
# Values that a shell could read otherwise, and addresses that hide nothing
READABLE = {
    "SPACE": "two words",
    "SEMICOLON": "left;right",
    "TILDE": "~/tilde",
    "DOLLAR": "one$$dollar",
    "QUOTES": 'it\'s a "quote" and a \\ and a `tick`',
    "LINES": "first\nsecond, a@b.example",
    "MAIL": "mail someone@b.example",
    "ADDRESS": "https://db/x?mail=a@b.example",
    "VERSION": "git+https://db/project@v1",
}


def _dumps(ran):
    return {
        path: saved
        for path, saved in ran.logs.items()
        if path == "env.log" or path.endswith("-env.env")
    }


def test_no_dump_or_trace_shows_a_secret_that_another_variable_takes_in(tmp_path):
    ran = run_entrypoint(
        tmp_path,
        pre_run=[
            'printf "%s\\n" "$DSN" "$THIRD" "$TYPED" "$COPY" > "$HOME/held"',
            own_shell_command('export LATE="$THIRD" LATE_PLAIN="$COPY"'),
            own_shell_command('read LATE_READ <<< "$LATE"; export LATE_READ'),
            own_shell_command(f"export LATE_TYPED=pg://admin:{SECRET}@db/y"),
            "echo after",
        ],
        run={"environment": {"RUN": "$LATE"}, "command_args": "$RUN $TYPED"},
        environments={**TAKING_IN, **READABLE},
    )

    assert ran.exit == 0
    # The commands and the service get the values
    dsn, typed = f"pg://{SECRET}@db/x", TAKING_IN["TYPED"]
    held = (tmp_path / "held").read_text().splitlines()
    assert held == [dsn, f"{dsn}?a=b", typed, "v/w"]
    assert ran.received == [f"{dsn}?a=b", typed]
    dumps = _dumps(ran)
    assert len(dumps) > 5
    for path, saved in dumps.items():
        lines = saved.splitlines()
        assert "DSN=<REDACTED>" in lines, path
        assert "THIRD=<REDACTED>" in lines, path
        assert "TYPED=pg://<REDACTED>@db/x" in lines, path
        assert "COPY=v/w" in lines, path
        for name, value in READABLE.items():
            assert f"\n{name}={value}\n".replace("$$", "$") in f"\n{saved}", path
    late = dumps["pre-run/cmd-5-env.env"].splitlines()
    assert "LATE=<REDACTED>" in late
    assert "LATE_READ=<REDACTED>" in late
    assert "LATE_TYPED=pg://<REDACTED>@db/y" in late
    assert "LATE_PLAIN=v/w" in late
    assert "RUN=<REDACTED>" in dumps["post-run/cmd-1-env.env"].splitlines()
    assert files_that_show(ran, SECRET) == []


@pytest.mark.parametrize(
    "environments",
    [
        pytest.param({"USED": f"pg://admin:{SECRET}@db/x"}, id="typed"),
        pytest.param(
            {"TYPED": f"pg://admin:{SECRET}@db/x", "USED": "$TYPED"}, id="through-one"
        ),
        pytest.param({"CRED": SECRET, "USED": "pg://$CRED@db/x"}, id="harmless-name"),
    ],
)
def test_a_command_that_uses_such_an_address_alone_is_shown_as_written(
    tmp_path, environments
):
    ran = run_entrypoint(
        tmp_path,
        pre_run=[
            'true "$USED"',
            own_shell_command('export LATE="$USED"'),
            "true $LATE",
        ],
        run={"command_args": "--db $USED"},
        environments=environments,
    )

    assert ran.exit == 0
    credentials = SECRET if "CRED" in environments else f"admin:{SECRET}"
    assert ran.received == ["--db", f"pg://{credentials}@db/x"]
    assert '+ true "$USED"' in ran.logs["pre-run/stderr.log"]
    assert "--db $USED" in ran.logs["runtime/stdout.log"]
    dumps = _dumps(ran)
    # The address keeps its host in a dump
    for path, saved in dumps.items():
        assert "USED=pg://<REDACTED>@db/x" in saved.splitlines(), path
    # A dump shows CRED, whose name tells nothing
    shows = files_that_show(ran, SECRET)
    assert shows == (sorted(dumps) if "CRED" in environments else [])


def test_a_script_that_ends_at_an_error_goes_on_without_sed(tmp_path, monkeypatch):
    monkeypatch.setitem(STAND_INS, "sed", "exit 127\n")

    ran = run_entrypoint(
        tmp_path,
        # The dump before a command with && runs where a set -e can end the script
        pre_run=[own_shell_command("set -e"), "true && echo after"],
        run={"command_args": "started"},
    )

    assert ran.exit == 0
    assert ran.received == ["started"]
    assert "after" in ran.logs["pre-run/stdout.log"].splitlines()
    assert set(_dumps(ran).values()) == {""}


# The traces.


@pytest.mark.parametrize(
    ("command", "shown"),
    [
        ('test -n "$API_TOKEN"', 'test -n "$API_TOKEN"'),
        (f"true --password {SECRET} -v", "true --password=<MASKED> -v"),
        ("X=$API_TOKEN", "X=$API_TOKEN"),
        (f"true && true --token {SECRET}", "true && true --token=<MASKED>"),
        (
            "for i in 1 2; do\n  true $API_TOKEN\ndone",
            "for i in 1 2; do   true $API_TOKEN done",
        ),
        ('true "$(printenv API_TOKEN)" $API_TOKEN', None),
    ],
    ids=["a test", "an option", "an assignment", "and", "a loop", "a substitution"],
)
def test_one_line_shows_the_command_that_bash_does_not_trace(tmp_path, command, shown):
    ran = run_entrypoint(tmp_path, pre_run=["echo before", command, "echo after"])

    trace = ran.logs["pre-run/stderr.log"].splitlines()
    shown = shown or command
    assert ran.exit == 0
    assert [line for line in trace if "API_TOKEN" in line or "MASKED" in line] == [
        f"+ {shown}"
    ]
    # The commands around it are traced as before, each by one line
    assert trace.count("+ echo before") == 1
    assert trace.count("+ echo after") == 1
    assert "+ set +x" not in ran.console.splitlines()
    assert files_that_show(ran, SECRET) == []
    assert "+ log 'Executing post-run commands...'" in ran.console


def test_a_call_of_a_function_that_holds_a_secret_is_not_traced(tmp_path):
    ran = run_entrypoint(
        tmp_path,
        pre_run=[
            "outer() {\n  log_in\n}",
            f"log_in() {{\n  true --password {SECRET} $API_TOKEN\n}}",
            "log_in",
            "for i in 1 2; do\n  outer\ndone",
            "if true; then log_in; fi",
        ],
    )

    assert ran.exit == 0
    assert files_that_show(ran, SECRET) == []
    # The script's own exports are traced on the console, whose copy is masked
    assert {line for line in ran.console.splitlines() if SECRET in line} == {
        f"+ export API_TOKEN={SECRET}",
        f"+ API_TOKEN={SECRET}",
    }
    assert SECRET not in command_processor.masked_output(ran.console)
    # A call has no secret of its own: its line shows it as it is
    trace = ran.logs["pre-run/stderr.log"].splitlines()
    assert "+ for i in 1 2; do   outer done" in trace
    assert "+ if true; then log_in; fi" in trace


def test_a_run_command_that_calls_such_a_function_is_not_traced(tmp_path):
    ran = run_entrypoint(
        tmp_path,
        pre_run=[
            command_processor.ShellCommand(
                f"log_in() {{ true --password {SECRET}; }}; export -f log_in",
                is_environment_variable_assignment=True,
            )
        ],
        run={"command_args": "a && log_in"},
        environments={"PLAIN": "v"},
    )

    assert ran.exit == 0
    assert ran.received == ["a"]
    assert ran.logs["runtime/stderr.log"].splitlines()[1:] == [
        "+ timeout 60 srv a && log_in"
    ]
    # env prints the body of an exported function: a limit of the dumps
    shown = [path for path in files_that_show(ran, SECRET) if "-env.env" not in path]
    assert shown == []


def test_what_runs_in_the_scripts_own_shell_is_shown_by_one_line_too(tmp_path):
    definition = f"log_in() {{\n  true --password {SECRET}\n}}"
    ran = run_entrypoint(
        tmp_path,
        pre_run=[
            definition,
            "log_in",
            command_processor.ShellCommand(
                f"export LATE_TOKEN={SECRET}", is_environment_variable_assignment=True
            ),
            # The variable has its value in the script's own shell
            f'test "${{#LATE_TOKEN}}" = {len(SECRET)}',
        ],
        environments={"PLAIN": "v"},
    )

    assert ran.exit == 0
    assert [
        line
        for line in ran.console.splitlines()
        if line.startswith(("+ log_in", "+ eval", "+ export LATE_TOKEN"))
    ] == [
        "+ log_in() {   true --password=<MASKED> }",
        "+ log_in",
        "+ export LATE_TOKEN=<TOKEN>",
    ]
    assert SECRET not in ran.console
    assert files_that_show(ran, SECRET) == []


def test_such_a_line_goes_to_standard_error_as_a_trace_does(tmp_path):
    command = own_shell_command(f"export LATE_TOKEN={SECRET}")

    ran = run_entrypoint(tmp_path, pre_run=[command], errors_apart=True)

    assert "+ export LATE_TOKEN=<TOKEN>" in ran.errors.splitlines()
    assert "LATE_TOKEN" not in ran.console


@pytest.mark.parametrize(
    "commands",
    [
        [f"quiet() {{\n  set +x\n  true --password {SECRET}\n}}", "quiet"],
        # The function that turns it off holds no secret itself
        [
            "quiet() {\n  set +x\n}",
            f"outer() {{\n  quiet\n  true --password {SECRET}\n}}",
            "outer",
        ],
        ["quiet() {\n  set +x\n}", f"quiet\ntrue --password {SECRET}"],
        [f"for i in 1; do\n  set +o xtrace\n  true --token {SECRET}\ndone"],
        [f"for i in 1; do\n  set -e +vx\n  set +e\n  true --token {SECRET}\ndone"],
        [f"shopt -uo xtrace\ntrue --token {SECRET}"],
        [f"set -\ntrue --token {SECRET}"],
        # A group that defines and calls it
        [f"{{ quiet() {{ set +x; }}\nquiet\ntrue --token {SECRET}; }}"],
        # A definition and what follows it in the same command
        [f"quiet() {{ :; }}\nset +x\ntrue --token {SECRET}"],
        None,
    ],
    ids=[
        "a function",
        "a function in a function",
        "a function in a command of two lines",
        "set +o",
        "set +vx",
        "shopt",
        "set -",
        "a group",
        "after a definition",
        "an assignment",
    ],
)
def test_the_tracing_a_hidden_command_turns_off_stays_off(tmp_path, commands):
    (tmp_path / "held").write_text(SECRET)
    commands = commands or [own_shell_command(f"set +x; export LATE_TOKEN={SECRET}")]

    ran = run_entrypoint(
        tmp_path,
        pre_run=[*commands, own_shell_command('Y="$(cat held)"'), "true later"],
        run={"command_args": "-v"},
        environments={"PLAIN": "v"},
    )

    assert ran.exit == 0
    assert ran.received == ["-v"]
    assert SECRET not in ran.console
    assert files_that_show(ran, SECRET) == []
    assert "+ true later" not in ran.logs["pre-run/stderr.log"].splitlines()
    assert "\n+ " not in ran.logs["runtime/stderr.log"]


def test_a_definition_and_its_call_in_one_line_leave_the_tracing_off_too(tmp_path):
    # The commands after such a line would be joined to it, so it stands alone
    ran = run_entrypoint(
        tmp_path,
        pre_run=[f"quiet() {{ set +x; }}; quiet; true --token {SECRET}"],
        environments={"PLAIN": "v"},
    )

    assert ran.exit == 0
    assert SECRET not in ran.console
    assert "\n+ " not in ran.logs["runtime/stderr.log"]


@pytest.mark.parametrize(
    "command",
    [
        # Only a definition: nothing has turned the tracing off yet
        f"quiet() {{\n  set +x\n  true --password {SECRET}\n}}",
        # It runs in a bash of its own
        f"set +x && true --password {SECRET}",
        # It turns other options off
        f"set +eu\ntrue --password {SECRET}",
        # It turns the tracing on again itself
        f"set +x\ntrue --password {SECRET}\nset -x",
    ],
    ids=["a definition", "a child", "other options", "on again"],
)
def test_the_script_is_traced_on_after_a_command_that_leaves_it_so(tmp_path, command):
    ran = run_entrypoint(
        tmp_path, pre_run=[command, "true later"], environments={"PLAIN": "v"}
    )

    assert ran.exit == 0
    assert SECRET not in ran.console
    assert files_that_show(ran, SECRET) == []
    assert "+ true later" in ran.logs["pre-run/stderr.log"].splitlines()


@pytest.mark.parametrize(
    "definition",
    [
        "first() {{ :; }}; {}",
        "true && {}",
        "false || {}",
        "case x in (x) {} ;; esac",
        "{{ {} ; }}",
        "if true; then {}; fi",
        "if false; then :; else {}; fi",
        "for i in 1; do {}; done",
        "true; function log_in {{ true --password " + SECRET + "; }}",
    ],
    ids=[
        "a second one",
        "and",
        "or",
        "case",
        "braces",
        "then",
        "else",
        "do",
        "the word function",
    ],
)
def test_a_function_defined_inside_a_line_is_not_traced_either(tmp_path, definition):
    function = f"log_in() {{ true --password {SECRET}; }}"

    ran = run_entrypoint(
        tmp_path,
        pre_run=[
            own_shell_command(definition.format(function) + "; export -f log_in"),
            "true; log_in",
        ],
        run={"command_args": "-v && log_in"},
        environments={"PLAIN": "v"},
    )

    assert ran.exit == 0
    assert ran.received == ["-v"]
    assert SECRET not in ran.console
    assert set(files_that_show(ran, SECRET)) <= {
        path for path in ran.logs if path.endswith("env.env")
    }
    assert [
        line
        for line in ran.logs["runtime/stderr.log"].splitlines()
        if line.startswith("+ ") and line.endswith("srv -v && log_in")
    ] != []


@pytest.mark.parametrize(
    "name", ["shown", "SHOWN_CMD", "WRAPPED_SHOWN", "HIDDEN_XTRACE"]
)
def test_a_hidden_command_changes_no_variable_that_a_command_reads(tmp_path, name):
    ran = run_entrypoint(
        tmp_path,
        pre_run=[
            "true $API_TOKEN",
            f'echo "${name}" > "$HOME/kept"',
            # eval runs this one, in a function that has arguments of its own
            f'for i in 1; do\n  echo "${name} ${{6:-no}} $#" >> "$HOME/kept"'
            "; true $API_TOKEN\ndone",
        ],
        run={"command_args": f'"${name}" "$API_TOKEN"'},
        environments={name: "mine", "API_TOKEN": SECRET},
    )

    assert ran.exit == 0
    assert (tmp_path / "kept").read_text().splitlines() == ["mine", "mine no 5"]
    assert ran.received == ["mine", SECRET]
    assert f"{name}=mine" in ran.logs["pre-run/cmd-2-env.env"].splitlines()


def test_such_a_line_is_written_only_where_the_script_is_traced(tmp_path):
    ran = run_entrypoint(
        tmp_path,
        pre_run=[f"log_in() {{\n  true --password {SECRET}\n}}", "log_in"],
        environments={"PLAIN": "v"},
        traces_children=False,
        traced=False,
    )

    assert ran.exit == 0
    assert not [line for line in ran.console.splitlines() if line.startswith("+")]


def test_a_failed_call_in_the_scripts_own_shell_ends_it_with_its_status(tmp_path):
    ran = run_entrypoint(
        tmp_path,
        pre_run=[f"log_in() {{\n  true --password {SECRET}\n  return 9\n}}", "log_in"],
        environments={"PLAIN": "v"},
    )

    assert ran.exit == 9
    assert "+ log_in" in ran.console.splitlines()


def test_the_run_command_is_shown_by_one_line_and_not_traced(tmp_path):
    ran = run_entrypoint(
        tmp_path, run={"command_args": f"-p 4443 --password {SECRET} -a $API_TOKEN"}
    )

    assert ran.received == ["-p", "4443", "--password", SECRET, "-a", SECRET]
    assert ran.logs["runtime/stderr.log"].splitlines()[1:] == [
        "+ timeout 60 srv -p 4443 --password=<MASKED> -a $API_TOKEN"
    ]
    # The script is traced again as soon as the service has started
    assert "\n+ wait " in ran.console


@pytest.mark.parametrize("wrapped", [True, False])
def test_each_line_that_repeats_the_run_command_hides_its_secrets(tmp_path, wrapped):
    wrapper = "/app/logs/svc_client_exec_env_wrappers.txt"
    ran = run_entrypoint(
        tmp_path,
        pre_run=[f"echo 'fakewrap \"$@\"' > {wrapper}"] if wrapped else [],
        run={"command_args": f"--password {SECRET} -h peer_server -a $API_TOKEN"},
    )

    shown = "srv --password=<MASKED> -h 10.0.0.9 -a $API_TOKEN"
    under_wrapper = f"fakewrap {shown}" if wrapped else shown
    log = ran.logs["svc_client_entrypoint.log"]
    assert ran.received == ["--password", SECRET, "-h", "10.0.0.9", "-a", SECRET]
    assert f"Running command: timeout 60 {under_wrapper}\n" in log
    assert f"\nCommand: timeout 60 {under_wrapper}\n" in ran.logs["runtime/stdout.log"]
    if wrapped:
        assert f"Main command: {shown}\n" in log
        assert f"After substitution: {under_wrapper}\n" in log
        assert ran.logs["svc_client_exec_env_wrapping.log"].splitlines()[1:] == [
            f"Main command: {shown}",
            f"Wrapped command after substitution: {under_wrapper}",
            f"Wrapped command under the run timeout: timeout 60 {under_wrapper}",
        ]
    assert files_that_show(ran, SECRET) == []
    assert console_lines_that_show_a_command(ran) == []


@pytest.mark.parametrize(
    ("command", "line", "critical"),
    [
        (f"echo --token {SECRET} > /dev/null", "Executing shell builtin: ", True),
        (f"true && true --token {SECRET}", "command with && operator: ", True),
        (f"X=1 true --token {SECRET}", "Executing variable assignment: ", True),
        (f"fakewrap true 'a \"b\"' --token {SECRET}", "nested quotes: ", True),
        (f"for i in 1; do\n  true --token {SECRET}\ndone", None, True),
        (f"X_TOKEN=$(printf %s {SECRET}) true", "variable assignment: ", True),
        (f"X_TOKEN=a; X_TOKEN+={SECRET}; true", "variable assignment: ", True),
        (f"TOKENS[0]={SECRET}; true", None, True),
        (f"X_TOKENS=(a {SECRET}); true", None, True),
        (f"true --token {SECRET}", None, True),
        (f"true --token {SECRET}", None, False),
    ],
    ids=[
        "a builtin",
        "and",
        "an assignment",
        "nested quotes",
        "a loop",
        "a substitution",
        "an addition",
        "an array's element",
        "an array",
        "a plain command",
        "one that may fail",
    ],
)
def test_each_line_that_repeats_a_phase_command_hides_its_secrets(
    tmp_path, command, line, critical
):
    ran = run_entrypoint(
        tmp_path,
        pre_run=[command_processor.ShellCommand(command, is_critical=critical)],
    )

    shown = command_processor.shown_command(command)
    assert "<MASKED>" in shown or "<TOKEN>" in shown
    assert ran.exit == 0
    assert f"Starting execution of {shown}\n" in ran.logs["pre-run/stdout.log"]
    if line:
        assert [
            text
            for text in ran.logs["svc_client_entrypoint.log"].splitlines()
            if line in text and text.endswith(shown)
        ]
    assert files_that_show(ran, SECRET) == []


@pytest.mark.parametrize("secret", [True, False])
def test_no_line_is_added_where_a_child_bash_does_not_trace(tmp_path, secret):
    word = "$API_TOKEN" if secret else "$PLAIN"

    ran = run_entrypoint(
        tmp_path,
        pre_run=[f"true {word}"],
        run={"command_args": word},
        traces_children=False,
    )

    assert len(ran.logs["pre-run/stderr.log"].splitlines()) == 1
    assert len(ran.logs["runtime/stderr.log"].splitlines()) == 1


def test_a_loop_is_shown_where_only_the_script_is_traced(tmp_path):
    # eval runs it in the script's own bash, which traces it there
    ran = run_entrypoint(
        tmp_path,
        pre_run=["for i in 1 2; do\n  true $API_TOKEN\ndone"],
        traces_children=False,
    )

    assert ran.logs["pre-run/stderr.log"].splitlines()[1:] == [
        "+ for i in 1 2; do   true $API_TOKEN done"
    ]


@pytest.mark.parametrize(
    "inherited", [{}, {"SHELLOPTS": "braceexpand"}], ids=["none", "shell options"]
)
def test_an_untraced_script_stays_untraced(tmp_path, inherited):
    ran = run_entrypoint(
        tmp_path,
        pre_run=["true $API_TOKEN"],
        run={"command_args": "$API_TOKEN"},
        traces_children=False,
        traced=False,
        inherited=inherited,
    )

    assert ran.exit == 0
    assert not [line for line in ran.console.splitlines() if line.startswith("+")]
    assert len(ran.logs["pre-run/stderr.log"].splitlines()) == 1
    assert len(ran.logs["runtime/stderr.log"].splitlines()) == 1


@pytest.mark.parametrize(
    ("run", "ends_with", "exit_code"),
    [
        ({"command_args": "$API_TOKEN"}, 7, 7),
        (
            {"command_args": "$API_TOKEN $(resolve_hostname nosuch_server decimal)"},
            0,
            101,
        ),
        ({"command_binary": "nosuchprogram", "command_args": "$API_TOKEN"}, 0, 127),
    ],
    ids=["a failed service", "a service that is not started", "a missing program"],
)
def test_the_exit_code_is_kept_and_the_script_is_traced_again(
    tmp_path, run, ends_with, exit_code
):
    ran = run_entrypoint(tmp_path, run=run, ends_with=ends_with)

    assert ran.exit == exit_code
    assert "+ log 'Executing post-run commands...'" in ran.console
    assert "+ echo post" in ran.logs["post-run/stderr.log"]
    assert files_that_show(ran, SECRET) == []
    assert console_lines_that_show_a_command(ran) == []


def test_a_failed_critical_command_ends_the_script_with_its_status(tmp_path):
    ran = run_entrypoint(
        tmp_path, pre_run=[f"sh -c 'exit 9' --password {shlex.quote(SECRET)}"]
    )

    assert ran.exit == 9
    assert files_that_show(ran, SECRET) == []
    assert console_lines_that_show_a_command(ran) == []


def test_a_command_goes_back_to_its_folder_after_it(tmp_path):
    command = command_processor.ShellCommand("true $API_TOKEN", working_directory="/")

    ran = run_entrypoint(tmp_path, pre_run=[command, "pwd"])

    assert ran.exit == 0
    assert f"\n{tmp_path}\n" in ran.logs["pre-run/stdout.log"]
