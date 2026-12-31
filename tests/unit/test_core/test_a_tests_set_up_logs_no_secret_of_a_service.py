"""The log lines that repeat a service's command hide the secrets in it.

The first tests set a test case up as a run does, at DEBUG: the real experiment
manager, plugin manager, services and network environment, with a stand-in for
Docker. A password stands in the services' run command, in their
``command_override``, in a pre-run command and in their environment. It stands
in no line of the console or of a ``.log`` file of the run, while the rendered
files keep it as typed. Each environment names lines that must be there with a
placeholder, so that a line that is gone does not pass for a masked one.

The other tests call one class each, for the lines that such a set-up does not
reach. The last ones compare the masks with and without the early return for a
text that names no secret.
"""

import importlib
import io
import logging
import re
import subprocess
import sys
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml
from hypothesis import Phase, given, settings
from hypothesis import strategies as st
from omegaconf import OmegaConf

from panther.config import ConfigurationManager
from panther.config.core.models import ProtocolRole
from panther.core.command_processor import (
    ShellCommand,
    masked_command_text,
    masked_commands,
    masked_output,
)
from panther.core.command_processor.builders.service_builder import (
    ServiceCommandBuilder,
)
from panther.core.command_processor.mixins.modification_mixin import (
    CommandModificationMixin,
)
from panther.core.command_processor.utils import shell_utils, summarizer
from panther.core.command_processor.utils.command_utils import CommandUtils
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.events.service.events import CommandModifiedEvent
from panther.core.experiment_manager import ExperimentManager
from panther.core.observer.impl.experiment_observer import ExperimentObserver
from panther.core.template.template_renderer import ServiceTemplateRenderer
from panther.core.test_cases.test_case_impl import TestCase
from panther.core.utils.logger_factory import LoggerFactory
from panther.plugins.environments.network_environment.docker_compose.docker_compose_command_adapter import (  # noqa: E501
    DockerComposeCommandAdapter,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose_lifecycle_manager import (  # noqa: E501
    DockerComposeLifecycleManager,
)
from panther.plugins.environments.network_environment.localhost_single_container.single_container_monitor import (  # noqa: E501
    SingleContainerMonitor,
)

# How a time limit ends a test here: by signal, Hypothesis catches the failure and
# runs the test again without a timer.
pytestmark = pytest.mark.timeout(method="thread")

SECRET = "pa55-of-the-test"
PASSWORD_OPTION = f"--password {SECRET}"
MASKED_OPTION = "--password=<MASKED>"
LOGIN = f"./login {PASSWORD_OPTION} -v"

COMPOSE_LINES = (
    "Service server run_cmd before finalization: ",
    "Service server run_cmd after finalization: ",
    "Resolved command: ",
    "Processing phase 'pre_run_cmds' with commands: ",
    "Processing phase 'run_cmd' with structured command dict: ",
    "Processing command: <class 'dict'> - ",
    "Processing single command for service 'server' in phase 'run_cmd': ",
    "Processing command for service 'server' in phase 'pre_run_cmds': ",
    "  pre_run_cmds: ",
    "  run_cmd: ",
)
WRAPPED_LINES = (
    *COMPOSE_LINES,
    "Service server run_cmd before execution env setup: ",
    "Service server run_cmd after execution env setup: ",
    "Original pre_run_cmds: ",
    "Current commands before append: ",
    "Commands after append: ",
    "  original_command: ",
    "  modified_command: ",
    "  modification_details: ",
    "Applied modifications: ",
)
RESOLUTION_LINES = (
    "Service server commands before network resolution: ",
    "Service server commands after network resolution: ",
)
LOCALHOST_LINES = (*RESOLUTION_LINES, "Resolved localhost command: ")
SHADOW_LINES = (
    *RESOLUTION_LINES,
    "Resolved Shadow NS command: ",
    "Additional Param: ",
)


NETWORK = "panther.plugins.environments.network_environment"
EXECUTION = "panther.plugins.environments.execution_environment"
# The modules whose lines each set-up reaches
EVERY_SET_UP = (
    f"{NETWORK}.network_environment_interface",
    "panther.core.command_processor.models.shell_command",
    "panther.core.observer.impl.experiment_observer",
)
COMPOSE = (
    *EVERY_SET_UP,
    f"{NETWORK}.docker_compose.docker_compose",
    f"{NETWORK}.docker_compose.docker_compose_command_adapter",
)
WRAPPED = (
    *COMPOSE,
    f"{EXECUTION}.command_generation_utils",
    "panther.core.command_processor.mixins.modification_mixin",
)
WRAPPERS = ("strace", "gdb", "gperf_cpu", "memcheck", "helgrind")
OTHER_NETWORKS = ("localhost_single_container", "shadow_ns")
WATCHED = (
    *WRAPPED,
    *(f"{EXECUTION}.{name}.{name}" for name in WRAPPERS),
    *(f"{NETWORK}.{name}.{name}" for name in OTHER_NETWORKS),
)


class _Lines(logging.Handler):
    """Keep the text of every record a logger emits."""

    def __init__(self):
        super().__init__()
        self.texts = []

    def emit(self, record):
        self.texts.append(record.getMessage())


@pytest.fixture
def lines_of():
    """Give the lines that a logger emits from now on, at a level or above."""
    attached = []

    def attach(logger, level=logging.DEBUG):
        lines = _Lines()
        attached.append((logger, lines, logger.level))
        logger.addHandler(lines)
        logger.setLevel(level)
        return lines.texts

    yield attach
    for logger, lines, level in reversed(attached):
        logger.removeHandler(lines)
        logger.setLevel(level)


@pytest.fixture
def masking(monkeypatch):
    """Note each module whose lines are masked, of those given, from then on."""

    def watch(modules):
        asked = set()

        def noting(module, mask):
            def masked(*args, **options):
                asked.add(module)
                return mask(*args, **options)

            return masked

        for module in modules:
            loaded = importlib.import_module(module)
            for name in ("masked_command_text", "masked_commands"):
                mask = getattr(loaded, name, None)
                if mask is not None:
                    monkeypatch.setattr(loaded, name, noting(module, mask))
        return asked

    return watch


def _loggers_above(level):
    """Raise every logger above a level.

    A run's own loggers stand at DEBUG at every configured level, since
    ``experiment.log`` keeps DEBUG by default.
    """
    enabled = logging.Logger.isEnabledFor
    return patch.object(
        logging.Logger,
        "isEnabledFor",
        lambda logger, asked: asked > level and enabled(logger, asked),
    )


def _configuration(tmp_path, environment, wrapper, override, level, settings):
    """Write and load the configuration of one test with two services."""
    iut = "picoquic_shadow" if environment == "shadow_ns" else "picoquic"
    services = {
        name: {
            "name": name,
            "timeout": 10,
            "implementation": {"name": iut, "type": "iut"},
            "protocol": {"name": "quic", "version": "rfc9000", "role": name, **target},
            "environment": {
                "API_TOKEN": SECRET,
                "LOGIN_OPTIONS": f"{PASSWORD_OPTION} -v",
            },
        }
        for name, target in (("server", {}), ("client", {"target": "server"}))
    }
    if override is not None:
        services["server"]["command_override"] = override
    config = {
        "logging": {"level": level},
        # The observers have levels of their own, INFO by default
        "observers": {
            "experiment": {"enabled": True, "log_level": level},
            "logger": {"enabled": True, "log_level": level},
        },
        "paths": {"output_dir": str(tmp_path / "outputs")},
        "docker": {"force_build_docker_image": False},
        "tests": [
            {
                "name": "secrets",
                "network_environment": {"type": environment, **dict(settings)},
                "execution_environment": [{"type": wrapper}] if wrapper else [],
                "services": services,
                "steps": {"wait": 1},
            }
        ],
    }
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False))
    return ConfigurationManager().load_full_config(str(path))


def _with_a_password(manager):
    """Give a service's manager a password in its run and pre-run commands."""
    run_command = manager.generate_run_command
    pre_run_commands = manager.generate_pre_run_commands

    def generate_run_command():
        command = run_command()
        arguments = f"{command['command_args']} {PASSWORD_OPTION} --at @{{server:ip}}"
        return {**command, "command_args": arguments}

    manager.generate_run_command = generate_run_command
    manager.generate_pre_run_commands = lambda: [*pre_run_commands(), LOGIN]


@pytest.fixture
def opened(monkeypatch):
    """Open the experiment manager of a run, with a stand-in for Docker."""
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-panther-test.sock")
    real_run = subprocess.run

    def run(command, *args, **options):
        # The certificates are made by openssl
        if command[0] == "docker":
            return subprocess.CompletedProcess(command, 0, "", "")
        return real_run(command, *args, **options)

    @contextmanager
    def open_manager(global_config):
        with (
            # A logger that an earlier test made still writes to that test's console
            LoggerFactory.console_to(sys.stdout),
            patch.object(subprocess, "run", run),
            patch("panther.core.docker_builder.docker_builder.docker"),
            patch.object(DockerBuilder, "image_exists", lambda *_, **__: True),
            patch.object(DockerBuilder, "build_image", lambda *_, **__: "stand-in:1"),
            ExperimentManager(global_config) as run_manager,
        ):
            yield run_manager

    return open_manager


@pytest.fixture
def set_up(tmp_path, opened):
    """Set a test case up as a run does; return its logs, console and files."""

    def set_the_test_up(
        environment, wrapper=None, override=None, level="DEBUG", settings=()
    ):
        global_config, experiment = _configuration(
            tmp_path, environment, wrapper, override, level, settings
        )
        console = io.StringIO()
        with (
            redirect_stdout(console),
            redirect_stderr(console),
            opened(global_config) as run_manager,
        ):
            case = TestCase(
                experiment.tests[0],
                global_config,
                run_manager.plugin_manager,
                run_manager.experiment_dir,
                emitter_registry=run_manager.emitter_registry,
                workflow_tracker=run_manager.workflow_tracker,
            )
            case.setup_observers()
            case.setup_services()
            for manager in case.service_managers:
                _with_a_password(manager)
            case.setup_environment()
            folder = run_manager.experiment_dir
        [test_log] = folder.rglob("test.log")
        rendered = [
            path.read_text()
            for path in test_log.parent.rglob("*")
            if path.suffix in (".sh", ".yml", ".yaml", ".Dockerfile")
        ]
        # By its path in the folder: two logs of a run may have one name
        logs = list(folder.rglob("*.log"))
        files = {str(path.relative_to(folder)): path.read_text() for path in logs}
        assert len(files) == len(logs)
        return SimpleNamespace(
            experiment_log=(folder / "experiment.log").read_text(),
            test_log=test_log.read_text(),
            files=files,
            console=console.getvalue(),
            rendered="\n".join(rendered),
        )

    return set_the_test_up


@pytest.fixture(scope="module")
def made():
    """Keep each set-up at DEBUG for the tests that only read what it left."""
    return {}


@pytest.fixture
def set_up_once(set_up, masking, made):
    """Give a set-up at DEBUG, made for the first test that asks for it.

    Its ``asked`` names the modules whose lines were masked.
    """

    def give(environment, wrapper=None, override=None):
        key = (environment, wrapper, override)
        if key not in made:
            asked = masking(WATCHED)
            made[key] = set_up(*key)
            made[key].asked = frozenset(asked)
        return made[key]

    return give


def _masked_lines(text):
    """Return the lines of a log that show the option's placeholder."""
    return [line for line in text.splitlines() if MASKED_OPTION in line]


# A test's set-up, as a run does it.


@pytest.mark.parametrize(
    "override",
    [None, f"/opt/demo {PASSWORD_OPTION} --at @{{server:ip}}"],
    ids=["generated", "override"],
)
@pytest.mark.parametrize(
    "environment, wrapper, expected",
    [
        pytest.param("docker_compose", None, COMPOSE_LINES, id="compose"),
        pytest.param("docker_compose", "strace", WRAPPED_LINES, id="compose-strace"),
        pytest.param("docker_compose", "gdb", WRAPPED_LINES, id="compose-gdb"),
        pytest.param("docker_compose", "gperf_cpu", WRAPPED_LINES, id="compose-gperf"),
        pytest.param("docker_compose", "memcheck", WRAPPED_LINES, id="memcheck"),
        pytest.param("docker_compose", "helgrind", WRAPPED_LINES, id="helgrind"),
        pytest.param("localhost_single_container", None, LOCALHOST_LINES, id="local"),
        pytest.param("shadow_ns", None, SHADOW_LINES, id="shadow"),
    ],
)
def test_a_set_up_at_debug_shows_no_password_and_renders_it(
    set_up_once, environment, wrapper, expected, override
):
    logs = set_up_once(environment, wrapper, override)

    names = {Path(name).name for name in logs.files}
    assert {"experiment.log", "experiment_events.log", "test.log"} <= names
    assert [name for name, text in logs.files.items() if SECRET in text] == []
    assert SECRET not in logs.console
    in_the_file = _masked_lines(logs.experiment_log)
    on_the_console = _masked_lines(logs.console)
    for words in expected:
        assert any(words in line for line in in_the_file), words
        assert any(words in line for line in on_the_console), words
    assert "Creating test case '" in logs.test_log
    assert PASSWORD_OPTION in logs.rendered
    # Shadow's files hold no pre-run command
    assert (LOGIN in logs.rendered) is (environment != "shadow_ns")


def test_the_line_on_an_environments_settings_is_masked(set_up):
    settings = {"environment": {"LOGIN_OPTIONS": PASSWORD_OPTION}}

    logs = set_up("docker_compose", settings=settings)

    lines = logs.experiment_log.splitlines()
    [line] = [line for line in lines if "Environment settings: " in line]
    assert f"'LOGIN_OPTIONS': '{MASKED_OPTION}" in line
    assert SECRET not in line


def test_the_line_on_a_templates_parameters_keeps_what_is_no_secret(set_up_once):
    logs = set_up_once("docker_compose")

    # Both names end in a word that names a key, and hold no key
    assert "'compose_service_keys': {'server': {" in logs.experiment_log
    assert "'compose_file_environment_keys': ('SSLKEYLOGFILE', " in logs.experiment_log


@pytest.mark.parametrize(
    "environment", ["docker_compose", "localhost_single_container", "shadow_ns"]
)
def test_the_warning_on_a_placeholder_that_cannot_be_read_shows_no_password(
    set_up, environment
):
    override = f"/opt/demo {PASSWORD_OPTION} --at @{{{{server}}:ip}}"

    logs = set_up(environment, override=override, level="WARNING")

    warning = f"Failed to resolve placeholders in command '{MASKED_OPTION} --at @{{"
    assert warning in logs.experiment_log
    assert warning in logs.console
    assert SECRET not in "".join(logs.files.values()) + logs.console


@pytest.mark.parametrize(
    "environment, wrapper, modules",
    [
        pytest.param("docker_compose", None, COMPOSE, id="compose"),
        *(
            pytest.param(
                "docker_compose",
                wrapper,
                (*WRAPPED, f"{EXECUTION}.{wrapper}.{wrapper}"),
                id=wrapper,
            )
            for wrapper in WRAPPERS
        ),
        *(
            pytest.param(
                name, None, (*EVERY_SET_UP, f"{NETWORK}.{name}.{name}"), id=name
            )
            for name in OTHER_NETWORKS
        ),
    ],
)
def test_the_lines_of_a_set_up_are_worked_out_when_their_level_asks(
    set_up, set_up_once, masking, environment, wrapper, modules
):
    # The same set-up reaches each module's lines at DEBUG
    assert set(modules) <= set_up_once(environment, wrapper).asked
    asked = masking(modules)

    with _loggers_above(logging.INFO):
        logs = set_up(environment, wrapper)

    assert PASSWORD_OPTION in logs.rendered
    assert asked == set()


def test_the_line_on_an_initialized_test_case_is_masked(
    tmp_path, opened, masking, capsys
):
    global_config, experiment = _configuration(
        tmp_path, "docker_compose", None, f"/opt/demo {PASSWORD_OPTION}", "INFO", ()
    )
    asked = masking(["panther.core.experiment_manager"])

    with opened(global_config) as run_manager:
        with _loggers_above(logging.INFO):
            run_manager.initialize_experiments(experiment)
        assert asked == set()
        run_manager.initialize_experiments(experiment)
        folder = run_manager.experiment_dir

    console = "".join(capsys.readouterr())
    log = (folder / "experiment.log").read_text()
    for text in (log, console):
        [line] = [x for x in text.splitlines() if "Initialized test case '" in x]
        assert f"command_override='/opt/demo {MASKED_OPTION}" in line
        assert SECRET not in text


# The lines that such a set-up does not reach.


@pytest.mark.parametrize(
    "commands, start",
    [
        (
            lambda: {"run_cmd": ShellCommand(LOGIN)},
            "Processing phase 'run_cmd' with single ShellCommand: ",
        ),
        (
            lambda: {"run_cmd": LOGIN},
            "Processing phase 'run_cmd' with string command: ",
        ),
        (
            lambda: {"pre_run_cmds": [f"--password {SECRET}"]},
            "Processing command: <class 'str'> - ",
        ),
    ],
    ids=["phase-object", "phase-text", "listed-text"],
)
def test_the_compose_adapter_masks_each_form_of_a_command(lines_of, commands, start):
    lines = lines_of(logging.getLogger(DockerComposeCommandAdapter.__module__))

    DockerComposeCommandAdapter().adapt_commands(commands())

    assert any(line.startswith(start) for line in lines)
    assert SECRET[:4] not in "\n".join(lines)


def test_a_command_the_syntax_check_remarks_on_is_masked(lines_of, capsys):
    builder = ServiceCommandBuilder(ProtocolRole.SERVER)
    lines = lines_of(builder._logger)

    builder.add_command(f"{LOGIN} `date`")

    console = capsys.readouterr().out
    assert f"   Command: ./login {MASKED_OPTION} -v `date`\n" in console
    assert (
        "Command syntax validation found issues in command: "
        f"./login {MASKED_OPTION} -v `date`"
    ) in lines
    assert SECRET not in console + "\n".join(lines)
    remark = "Backticks detected - use $() for command substitution instead"
    assert f". {remark}\n" in console
    assert f"  - {remark}" in lines


VARIABLES = "Unquoted variables detected: "
TEMPLATES = "TEMPLATE ERROR: Unprocessed template variables: "
REDIRECTIONS = "REDIRECTION ERROR: Found malformed redirections: "
LEFT_OUT = "(1 left out, masked in the command)"


@pytest.mark.parametrize(
    "command, remark, hidden",
    [
        ("--password pa$SEKRIT", f"{VARIABLES}{LEFT_OUT}", "$SEKRIT"),
        (
            "--password pa$SEKRIT --to $SEKRITS $HOST",
            f"{VARIABLES}$SEKRITS, $HOST {LEFT_OUT}",
            "$SEKRIT,",
        ),
        # A name ends before a letter that is not ASCII
        ("--password a$W $W\u00e9", f"{VARIABLES}$W, $W", "left out"),
        ("--password {{SEKRIT}}", f"{TEMPLATES}{LEFT_OUT}", "SEKRIT"),
        # The mask of the command itself hides the first word only
        ("--password {{ SEKRIT }}", f"{TEMPLATES}{LEFT_OUT}", "{{ SEKRIT"),
        (
            f"{{{{ {PASSWORD_OPTION} }}}} {{{{ host }}}}",
            f"{TEMPLATES}['{{{{ host }}}}'] {LEFT_OUT}",
            SECRET,
        ),
        ("--password x>55/y 2>1/z", f"{REDIRECTIONS}['>1/'] {LEFT_OUT}", ">55/"),
        ("--to $HOST", f"{VARIABLES}$HOST", LEFT_OUT),
        ("--to {{ host }}", f"{TEMPLATES}['{{{{ host }}}}']", LEFT_OUT),
        ("--to x 2>1/z", f"{REDIRECTIONS}['>1/']", LEFT_OUT),
    ],
    ids=[
        *("variable", "longer-variable", "accent", "template", "spaced-template"),
        *(
            "option",
            "redirection",
            "plain-variable",
            "plain-template",
            "plain-redirection",
        ),
    ],
)
def test_a_remark_leaves_out_what_the_command_masks(
    lines_of, capsys, command, remark, hidden
):
    builder = ServiceCommandBuilder(ProtocolRole.SERVER)
    lines = lines_of(builder._logger)

    builder.add_command(f"./login {command}")

    console = capsys.readouterr().out
    assert f". {remark}\n" in console
    assert f"  - {remark}" in lines
    assert hidden not in console + "\n".join(lines)


def test_a_commands_metadata_is_masked(lines_of):
    lines = lines_of(ShellCommand("true").logger)

    command = ShellCommand(
        "./login",
        description=f"Command: {LOGIN}",
        environment={"API_TOKEN": SECRET, "PLAIN": "v"},
    )

    start = "Setting ShellCommand metadata"
    assert [line for line in lines if line.startswith(start)] == [
        f"{start} 'description' to 'Command: ./login {MASKED_OPTION} -v'",
        f"{start} 'environment' to '{{'API_TOKEN': '<TOKEN>', 'PLAIN': 'v'}}'",
    ]
    assert command.metadata.description == f"Command: {LOGIN}"
    assert command.metadata.environment == {"API_TOKEN": SECRET, "PLAIN": "v"}


@pytest.mark.parametrize(
    "details",
    [
        {"modifications": {"pre_run_cmds": {"original": [], "modified": [LOGIN]}}},
        {"modifications": {"pre_run_cmds": [LOGIN]}},
        {"modifications": [LOGIN]},
        {"note": LOGIN},
        None,
    ],
    ids=["mixin", "change-list", "list", "other", "none"],
)
def test_the_observer_masks_a_modified_command_whatever_its_details(lines_of, details):
    observer = ExperimentObserver()
    lines = lines_of(observer.logger)

    observer.on_event(
        CommandModifiedEvent(
            "id", "server", "run", "", f"pre_run_cmds={[LOGIN]!r}", "wrapper", details
        )
    )

    shown = f"['./login {MASKED_OPTION} -v']"
    assert f"  modified_command: pre_run_cmds={shown}" in lines
    assert SECRET not in "\n".join(lines)


def test_the_observer_leaves_a_command_that_is_none(lines_of):
    observer = ExperimentObserver()
    lines = lines_of(observer.logger)
    change = {"original": None, "modified": [LOGIN]}

    observer.on_event(
        CommandModifiedEvent(
            "id",
            "server",
            "run",
            "run_cmd=None",
            f"run_cmd={[LOGIN]!r}, timeout=None",
            "wrapper",
            {"modifications": {"run_cmd": change}},
        )
    )

    assert "  original_command: run_cmd=None" in lines
    shown = f"['./login {MASKED_OPTION} -v']"
    assert f"  modified_command: run_cmd={shown}, timeout=None" in lines


def test_a_modification_that_holds_a_secret_is_masked(lines_of):
    class Wrapper(CommandModificationMixin):
        """An execution environment that changes a service's commands."""

        env_sub_type = "wrapper"
        logger = logging.getLogger("a-wrapper-of-the-test")

    lines = lines_of(Wrapper.logger)
    service = SimpleNamespace(service_name="server", run_cmd={})

    Wrapper().modify_service_commands(
        service,
        "wrapper",
        {"pre_run_cmds": [LOGIN], "environment": {"API_TOKEN": SECRET}},
    )

    shown = (
        f"{{'pre_run_cmds': ['./login {MASKED_OPTION} -v'], "
        "'environment': {'API_TOKEN': '<TOKEN>'}}"
    )
    assert lines[0] == (
        f"Modifying service server command with wrapper modifications: {shown}"
    )
    assert f"Modification type: wrapper, Modifications: {shown}" in lines
    assert f"Adding commands: ['./login {MASKED_OPTION} -v']" in lines
    assert "  environment: {'API_TOKEN': '<TOKEN>'}" in lines
    assert SECRET not in "\n".join(lines)
    assert service.run_cmd == {
        "pre_run_cmds": [LOGIN],
        "run_cmd": {"command_env": {"API_TOKEN": SECRET}},
    }


def test_a_commands_first_word_is_masked_in_the_statistics(lines_of):
    logger = logging.getLogger("statistics-of-the-test")
    lines = lines_of(logger)

    CommandUtils.log_command_generation(
        logger, "pre-run", [f"API_TOKEN={SECRET} ./use", "ls -la"]
    )

    [line] = lines
    assert line.endswith(" | ['API_token=<MASKED>', 'ls(1)']")
    assert SECRET not in line


def test_the_last_lines_of_a_dead_container_are_masked(lines_of):
    logs = f"ready\n+ {LOGIN}\n"
    host = MagicMock()
    host.execute_docker_command.return_value = SimpleNamespace(stdout=logs)
    monitor = SingleContainerMonitor.__new__(SingleContainerMonitor)
    monitor.localhost_env = host
    monitor.container_name = "container"
    monitor.logger = logging.getLogger("monitor-of-the-test")
    lines = lines_of(monitor.logger)

    monitor._log_container_debug_info()

    assert lines == [
        "Container logs (last 50 lines):",
        "  ready",
        f"  + ./login {MASKED_OPTION} -v",
    ]


LOOP = f"for i in {PASSWORD_OPTION}; do"
# Over 40 characters, which its lines cut, with the password in the first 40
LONG_LOOP = f"for i in {PASSWORD_OPTION} alpha beta gamma; do"


@pytest.mark.parametrize(
    "commands, expected",
    [
        (
            [LOOP, "ls", "done"],
            {
                "Starting for construct (pattern match): ",
                "Combined for loop into multiline command: ",
            },
        ),
        (
            [f"while\t{LOGIN}; do", "ls", f"done < {PASSWORD_OPTION}"],
            {
                "Starting while construct (first word match): ",
                "Ending while construct: ",
                "Combined unknown into multiline command: ",
            },
        ),
        (
            [f"if {LOGIN}; then ls; fi"],
            {
                "Starting if construct (pattern match): ",
                "Ending if construct: ",
                "Combined if block into multiline command: ",
            },
        ),
        (
            [LOOP, LOGIN],
            {
                "Starting for construct (pattern match): ",
                "Incomplete shell construct detected: ['for']. Commands: ",
                "Combined remaining commands into multiline command: ",
            },
        ),
        (
            [LONG_LOOP, "ls"],
            {
                "Starting for construct (pattern match): ",
                "Incomplete shell construct detected: ['for']. Commands: ",
                "Combined remaining commands into multiline command: ",
            },
        ),
    ],
    ids=["for", "while", "if", "unfinished", "unfinished-long"],
)
def test_the_lines_on_a_shell_construct_are_masked(lines_of, commands, expected):
    lines = lines_of(logging.getLogger(shell_utils.__name__))

    combined = shell_utils.combine_shell_constructs(commands)

    assert combined == ["\n".join(commands)]
    masked = [line for line in lines if MASKED_OPTION in line]
    assert {line.split(": ")[0] for line in masked} == {
        words.split(": ")[0] for words in expected
    }
    for words in expected:
        assert any(line.startswith(words) for line in masked), words
    assert SECRET[:4] not in "\n".join(lines)


def test_the_lines_on_a_shell_construct_are_worked_out_at_debug_only(lines_of, masking):
    asked = masking([shell_utils.__name__])
    logger = logging.getLogger(shell_utils.__name__)

    lines = lines_of(logger, logging.INFO)
    shell_utils.combine_shell_constructs([LOOP, "ls", "done"])
    assert (lines, asked) == ([], set())

    lines_of(logger)
    shell_utils.combine_shell_constructs([LOOP, "ls", "done"])
    assert asked == {shell_utils.__name__}


def _lifecycle_manager(value):
    """Return a Compose lifecycle manager of one service with one variable."""
    return DockerComposeLifecycleManager(
        services_managers=[
            SimpleNamespace(
                service_name="server", environments={"LOGIN_OPTIONS": value}
            )
        ],
        network_name="panther-test",
        config_file_path=Path("docker-compose.yml"),
        output_dir=Path("outputs"),
        timeout=1,
        logger=logging.getLogger("lifecycle-of-the-test"),
    )


@pytest.mark.parametrize(
    "option, shown",
    [(PASSWORD_OPTION, MASKED_OPTION), ("-v", "-v")],
    ids=["password", "plain"],
)
@pytest.mark.parametrize(
    "value, resolved, line",
    [
        ("{} -x", "{} -x", "Collected env var LOGIN_OPTIONS={} -x from service server"),
        (
            "{} -d $SOURCE_DIR",
            "{} -d /opt",
            "Resolved LOGIN_OPTIONS: {0} -d $SOURCE_DIR -> {0} -d /opt",
        ),
        (
            "$PATH:/x {}",
            "$PATH:/x {}",
            "Preserving Docker/system variable LOGIN_OPTIONS=$PATH:/x {}",
        ),
        (
            "{} -d $NOT_SET",
            "{} -d $NOT_SET",
            "Could not fully resolve environment variable LOGIN_OPTIONS={} -d $NOT_SET",
        ),
    ],
    ids=["collected", "resolved", "preserved", "unresolved"],
)
def test_the_lines_on_a_services_variables_mask_a_password_in_a_value(
    lines_of, value, resolved, line, option, shown
):
    manager = _lifecycle_manager(value.format(option))
    lines = lines_of(manager.logger)

    variables = manager.extract_service_environment_variables()

    assert line.format(shown) in lines
    assert SECRET not in "\n".join(lines)
    assert variables["LOGIN_OPTIONS"] == resolved.format(option)


def test_the_warning_on_a_services_variable_shows_no_password(lines_of):
    manager = _lifecycle_manager(f"{PASSWORD_OPTION} -d $NOT_SET")
    lines = lines_of(manager.logger, logging.WARNING)

    manager.extract_service_environment_variables()

    assert lines == [
        "Could not fully resolve environment variable "
        f"LOGIN_OPTIONS={MASKED_OPTION} -d $NOT_SET",
        "Failed to resolve 1 environment variables",
    ]


@pytest.fixture
def renderer(tmp_path):
    """Return a renderer whose template shows the arguments it is given."""
    folder = tmp_path / "templates"
    folder.mkdir()
    (folder / "server_command.jinja").write_text("./login {{ command_args_string }}")
    return ServiceTemplateRenderer(tmp_path)


def test_the_lines_on_a_templates_context_are_masked(lines_of, renderer, tmp_path):
    lines = lines_of(renderer.logger, 5)  # TRACE
    parameters = {
        "password": SECRET,
        "role": "server",
        "note": "alpha beta gamma delta",
    }

    command = renderer.render_structured_command(
        "server",
        parameters,
        ["--password", SECRET],
        {"API_TOKEN": SECRET},
    )
    written = renderer.render_to_file(
        "server_command.jinja",
        {"command_args_string": PASSWORD_OPTION},
        tmp_path / "command.sh",
    )

    assert command.command == f"./login {PASSWORD_OPTION}"
    assert written.read_text() == f"./login {PASSWORD_OPTION}"
    texts = "\n".join(lines)
    assert SECRET[:4] not in texts
    assert "password=<REDACTED>, role=server, " in texts
    assert 'note="alpha beta gamma ..."' in texts
    assert "command_args=list(2)" in texts
    assert "Rendered template 'server_command.jinja' to 'command.sh' | " in texts
    [first, _] = [x for x in lines if x.startswith("Full template context for ")]
    assert f"'command_args_string': '{MASKED_OPTION}'" in first
    assert "'env_vars': {'API_TOKEN': '<TOKEN>'}" in first


def test_the_summary_of_a_context_masks_it_as_a_whole():
    context = {
        "command_binary": "set-password",
        "command_args": SECRET,
        "token_length": 32,
        "tls_key": None,
        "use_token": True,
        "api_keys": ["a", "b"],
        "hosts": OmegaConf.create({"a": 1}),
        "port": 4443,
        "folder": Path("/opt/a-folder-with-a-long-name"),
    }

    summary = summarizer.CommandSummarizer.summarize_template_context(context, 9)

    assert summary == (
        "9 parameters | key params: command_binary=set-password, "
        "command_args=<MASKED>, token_length=<TOKEN>, tls_key=None, "
        "use_token=True, api_keys=list(2), hosts={'a': 1}, port=4443, "
        "folder=/opt/a-folder-with-a-long-name"
    )


def test_a_templates_context_is_summed_up_at_debug_only(lines_of, renderer, tmp_path):
    summary = MagicMock(return_value="a summary")
    file = ("server_command.jinja", {"command_args_string": "-v"}, tmp_path / "a.sh")

    with patch.object(
        summarizer.CommandSummarizer, "summarize_template_context", summary
    ):
        lines_of(renderer.logger, logging.INFO)
        renderer.render_to_file(*file)
        assert summary.call_count == 0
        lines_of(renderer.logger)
        renderer.render_to_file(*file)
        assert summary.call_count == 2


# The early return of the masks for a text that names no secret.

# Written out here, and not taken from the lists that the early return is built from
NAMES = [
    *("password", "passwd", "passphrase", "secret", "token", "credential", "apikey"),
    *("key", "keys", "pem", "access_token", "clientSecret", "ssh-passphrase"),
    *("X-Api-Key", "private_key_pem", "SSLKEYLOGFILE", "auth", "bearer", "pwd"),
    # Letters that ignore case with an ASCII one: the long s and the Kelvin sign
    *("pa\u017fsword", "\u017fecret", "to\u212aen", "\u212aey"),
]
HARMLESS = ["-v", "/opt/demo", "monk", "pass", "word", "server", "x=1", "$HOME", "1"]
NAME = st.builds(
    lambda prefix, name, change, suffix: f"{prefix}{change(name)}{suffix}",
    st.sampled_from(["", "--", "-", "--api-", "DB_", "app.", "x"]),
    st.sampled_from([*NAMES, *HARMLESS]),
    st.sampled_from([str, str.upper, str.title]),
    st.sampled_from(["", "", "s", "_file", "."]),
)
VALUE = st.sampled_from([SECRET, f"'{SECRET} two'", f'"{SECRET}"', "<TOKEN>", "", "-x"])
PIECE = st.one_of(
    st.sampled_from(HARMLESS),
    st.builds("{}{}{}".format, NAME, st.sampled_from([" ", "=", " = ", ": "]), VALUE),
    st.builds("{{'{}': '{}'}}".format, NAME, st.sampled_from([SECRET, "one two"])),
    st.builds('{{"{}": "{}"}}'.format, NAME, st.sampled_from([SECRET, "one two"])),
)
TEXT = st.lists(PIECE, max_size=4).flatmap(
    lambda pieces: st.sampled_from([" ", "\n", "; "]).map(lambda sep: sep.join(pieces))
)


def _shown_by_each_mask(text):
    """Return what each mask makes of a text, alone and in a phase's commands."""
    return (
        masked_command_text(text),
        masked_command_text(text, configuration=True),
        masked_commands({"pre_run_cmds": [text, "ls"], "run_cmd": text.split()}),
        masked_commands({"command_binary": "./x", "command_args": text}),
        masked_output(text),
        masked_output(text, command=True),
    )


@settings(deadline=None, max_examples=400)
@given(text=TEXT)
def test_a_text_is_masked_the_same_without_the_early_return(text):
    shown = _shown_by_each_mask(text)

    with patch.object(summarizer, "ANY_SECRET_WORD", re.compile("")):
        assert _shown_by_each_mask(text) == shown


@pytest.mark.parametrize(
    "word",
    [
        *("password", "passwd", "passphrase", "secret", "token", "credential"),
        *("apikey", "key", "keys", "pem"),
    ],
)
def test_a_name_with_each_secret_word_is_masked(word):
    shown = masked_command_text(f"{{'my_{word}': '{SECRET}'}}")

    assert shown.startswith(f"{{'my_{word}': '<")
    assert SECRET not in shown


def test_a_text_that_a_pattern_reads_is_not_returned_early():
    patterns = {
        pattern
        for table in (
            summarizer.CommandSummarizer.SENSITIVE_PATTERNS,
            summarizer.CONFIGURATION_PATTERNS,
            summarizer.AROUND_PLACEHOLDERS,
        )
        for pattern, _ in table
    }

    for pattern in sorted(patterns):
        # Any text shows the fault, so no time goes into a shorter one
        @settings(deadline=None, max_examples=25, phases=[Phase.generate])
        @given(text=st.from_regex(re.compile(pattern, re.IGNORECASE)))
        def holds_a_word(text):
            assert summarizer.ANY_SECRET_WORD.search(text)

        holds_a_word()
