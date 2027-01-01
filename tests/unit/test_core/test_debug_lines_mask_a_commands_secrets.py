"""The DEBUG lines that print a service's commands or version file mask secrets.

A service manager logs its commands, its template's parameters and its version
file's dependencies at DEBUG, and the plugin factory logs the version file it
found and the experiment it builds a service for. The command processor logs a
command it parsed, a test case its configuration, the summary of a configuration
its values, and the audit observer a recorded command. Each of those lines shows
a placeholder for a sensitive key's value and for a value the command
summarizer's patterns recognise, such as the word after ``--password``. The
commands, the version file, the configuration and the event keep the value.

Each masking case plants a secret where a configuration can hold one, checks
that the line is there, and only then that it does not show the secret. The
other cases check what the lines keep, which logger prints them, and that
nothing is masked above DEBUG.
"""

import copy
import logging
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.core.command_processor import (
    CommandProcessor,
    CommandSummarizer,
    ShellCommand,
)
from panther.core.events.service.events import CommandGeneratedEvent
from panther.core.exceptions.fast_fail import PluginLoadException
from panther.core.observer.base.observer_interface import IObserver
from panther.core.observer.impl.command_audit_observer import CommandAuditObserver
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases import test_case_impl
from panther.core.utils.config_summarizer import (
    ConfigSummarizer,
    log_omega_config_summary,
)
from panther.core.utils.logger_factory import LoggerFactory
from panther.plugins.core.plugin_factory import PluginFactory
from panther.plugins.services import service_manager_mixin, services_interface
from panther.plugins.services.iut.quic.picoquic.picoquic import PicoquicServiceManager

MANAGER_LOGGER = f"{PicoquicServiceManager.__module__}.PicoquicServiceManager"
FACTORY_LOGGER = f"{PluginFactory.__module__}.PluginFactory"
MIXIN_LOGGER = service_manager_mixin.__name__
COMMAND_LOGGER = f"{ShellCommand.__module__}.ShellCommand"
MINIMAL_CONFIG = (
    Path(__file__).resolve().parents[3]
    / "experiment-config"
    / "base"
    / "experiment_config_example_minimal.yaml"
)
SECRET = "pa55-hidden"
PASSWORD_OPTION = f"--password {SECRET}"

RENDER_LINE = "Rendering command using template 'client_command.jinja'"
GENERATED_LINE = "Generated command for 'picoquic_client': "
RUN_CMD_KEY_LINE = "Command key 'run_cmd': "
PRE_RUN_KEY_LINE = "Command key 'pre_run_cmds': "
RUN_COMMANDS_LINE = "Run commands: "
RUN_PHASE_LINE = "Phase 'run_cmd' has command: "
LISTED_COMMAND_LINE = " - Command: ./login"


class _LineCollector(logging.Handler):
    """Keep every message a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class _Recorder(IObserver):
    """Keep every event the event manager delivers."""

    def __init__(self):
        super().__init__()
        self.events = []

    def on_event(self, event):
        self.events.append(event)


@pytest.fixture
def lines():
    """Return the lines seven loggers emit, one list each.

    They are those of the classes that log a command or a configuration, the
    services mixin module's and the root logger. The logger factory configures
    its own first, since a logger's first configuration clears the handlers a
    test attached before it.
    """
    loggers = {
        "manager": LoggerFactory.get_logger(MANAGER_LOGGER),
        "factory": LoggerFactory.get_logger(FACTORY_LOGGER),
        "command": LoggerFactory.get_logger(COMMAND_LOGGER),
        "processor": CommandProcessor().logger,
        "audit": logging.getLogger(CommandAuditObserver.__name__),
        "mixin": logging.getLogger(MIXIN_LOGGER),
        "root": logging.getLogger(),
    }
    levels = {name: logger.level for name, logger in loggers.items()}
    collectors = {name: _LineCollector() for name in loggers}
    for name, logger in loggers.items():
        logger.setLevel(logging.DEBUG)
        logger.addHandler(collectors[name])
    yield SimpleNamespace(**{name: c.lines for name, c in collectors.items()})
    for name, logger in loggers.items():
        logger.removeHandler(collectors[name])
        logger.setLevel(levels[name])


@pytest.fixture
def event_manager():
    """Return a real event manager, given back after the test."""
    EventManager.reset_instance()
    yield EventManager.get_instance()
    EventManager.reset_instance()


@pytest.fixture
def service(tmp_path):
    """Load the minimal config's picoquic client."""
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(yaml.safe_load(MINIMAL_CONFIG.read_text())))
    _, experiment = ConfigurationManager().load_full_config(str(path))
    return experiment.tests[0].services["picoquic_client"]


def _build_manager(service, event_manager=None):
    """Build the manager with the arguments the plugin factory passes."""
    return PicoquicServiceManager(
        service_config_to_test=service,
        service_type=service.implementation.type,
        protocol=service.protocol,
        implementation_name=service.implementation.name,
        event_manager=event_manager,
        emitter_registry=None,
        global_config=None,
        test_case=None,
    )


def _pass_client_parameters(service, parameters):
    """Set the additional parameters of the version file's client block."""
    block = copy.deepcopy(service.version.client)
    block["protocol"]["additional_parameters"] = parameters
    service.version.client = block


def _starting_with(lines, prefix):
    """Return the lines any class or the root logged: one or more, or fail."""
    found = [
        line
        for name, logged in vars(lines).items()
        if name != "mixin"
        for line in logged
        if line.startswith(prefix)
    ]
    assert found, f"no line starts with {prefix!r}"
    return found


def _assert_masked(lines, prefix, placeholder="<MASKED>"):
    """Check a site's lines are there, show the placeholder and not the secret."""
    found = _starting_with(lines, prefix)
    assert not [line for line in found if SECRET in line]
    assert [line for line in found if placeholder in line]


# A secret in the run command.


@pytest.mark.parametrize(
    "prefix", [RUN_CMD_KEY_LINE, RUN_COMMANDS_LINE, RUN_PHASE_LINE]
)
def test_a_command_overrides_password_is_masked(lines, service, prefix):
    service.command_override = f"/opt/demo {PASSWORD_OPTION} -p 4443"

    commands = _build_manager(service).finalize_commands()

    _assert_masked(lines, prefix)
    assert commands["run_cmd"]["command_args"] == f"{PASSWORD_OPTION} -p 4443"


@pytest.mark.parametrize(
    "prefix",
    [
        RENDER_LINE,
        GENERATED_LINE,
        RUN_CMD_KEY_LINE,
        RUN_COMMANDS_LINE,
        RUN_PHASE_LINE,
    ],
)
def test_a_version_files_password_parameter_is_masked(lines, service, prefix):
    # The template gets the parameters as a list of words, so the option and
    # its value are two items there and one text in the other lines.
    _pass_client_parameters(service, f"-D {PASSWORD_OPTION}")

    commands = _build_manager(service).finalize_commands()

    _assert_masked(lines, prefix)
    assert PASSWORD_OPTION in commands["run_cmd"]["command_args"]


def test_the_run_commands_sensitive_variable_is_masked(lines, service):
    manager = _build_manager(service)
    manager.initialize_commands()
    manager.run_cmd["run_cmd"]["environment"]["API_TOKEN"] = SECRET

    commands = manager.finalize_commands()

    _assert_masked(lines, RUN_PHASE_LINE, placeholder="<TOKEN>")
    assert commands["run_cmd"]["environment"] == {"API_TOKEN": SECRET}


# A secret in a listed command.


@pytest.mark.parametrize(
    "prefix", [PRE_RUN_KEY_LINE, RUN_COMMANDS_LINE, " - Command: "]
)
def test_a_pre_run_commands_password_is_masked(lines, service, monkeypatch, prefix):
    # A processed command also holds its words, as the list 'arguments'.
    manager = _build_manager(service)
    monkeypatch.setattr(
        manager, "generate_pre_run_commands", lambda: [f"./login {PASSWORD_OPTION}"]
    )

    commands = manager.finalize_commands()

    _assert_masked(lines, prefix)
    (command,) = commands["pre_run_cmds"]
    assert command["command"].startswith(f"./login {PASSWORD_OPTION}")
    assert command["arguments"][0] == "--password"
    assert SECRET in command["arguments"][1]


@pytest.mark.parametrize(
    "prefix", [PRE_RUN_KEY_LINE, RUN_COMMANDS_LINE, LISTED_COMMAND_LINE]
)
def test_a_command_the_processor_did_not_convert_is_masked(
    lines, service, monkeypatch, prefix
):
    # When the processor fails, the lines print the commands as the manager
    # gave them: here a ShellCommand object beside a dict.
    def refuse(self, commands, target_format="generic"):
        raise RuntimeError("the processor refuses")

    monkeypatch.setattr(CommandProcessor, "process_commands", refuse)
    manager = _build_manager(service)
    given = {"command": "echo hello"}
    login = ShellCommand(f"./login {PASSWORD_OPTION}")
    monkeypatch.setattr(manager, "generate_pre_run_commands", lambda: [given, login])

    commands = manager.finalize_commands()

    _assert_masked(lines, prefix)
    assert commands["pre_run_cmds"] == [given, login]
    assert SECRET in login.command


def test_a_tuple_of_words_is_read_joined_as_a_list_is():
    masked = service_manager_mixin.masked_command_text(("--password", SECRET))

    assert masked == "--password=<MASKED>"


def test_a_list_that_holds_a_list_is_not_read_joined():
    texts = ["--password", SECRET, []]

    assert service_manager_mixin.masked_command_text(texts) == str(texts)


# What the lines keep, and what the patterns hide beside secrets.


def test_a_long_command_keeps_its_end(lines, service):
    _pass_client_parameters(service, f"{PASSWORD_OPTION} -w {'w' * 150}")

    _build_manager(service).generate_run_command()

    (line,) = _starting_with(lines, GENERATED_LINE)
    assert "w" * 150 in line
    assert line.endswith("ivy_server 4443")


def test_a_command_no_pattern_matches_is_shown_as_it_is(lines, service):
    # An override of one word leaves the arguments empty, and an empty text
    # stays empty.
    service.command_override = "/opt/demo"

    commands = _build_manager(service).finalize_commands()

    assert commands["run_cmd"]["command_args"] == ""
    assert _starting_with(lines, RUN_COMMANDS_LINE) == [
        f"{RUN_COMMANDS_LINE}{commands}"
    ]
    assert _starting_with(lines, RUN_PHASE_LINE) == [
        f"{RUN_PHASE_LINE}{commands['run_cmd']}"
    ]


def test_the_clients_own_command_is_shown_as_it_is(lines, service):
    # Its ticket file's name ends in .key, and the word after it is no key
    commands = _build_manager(service).finalize_commands()

    arguments = commands["run_cmd"]["command_args"]
    assert "-T /opt/ticket/ticket.key -n servername" in arguments
    (generated,) = _starting_with(lines, GENERATED_LINE)
    assert generated.endswith("ivy_server 4443")
    assert "-T /opt/ticket/ticket.key -n servername -l - " in generated
    (rendered,) = _starting_with(lines, RENDER_LINE)
    assert "'-T', '/opt/ticket/ticket.key', '-n', 'servername', '-l'" in rendered


# Which logger prints a command key, and when a line is masked at all.


def _of_the_check(logged):
    """Return the lines validate_cmd logged."""
    return [
        line
        for line in logged
        if line.startswith(("Validating command structure", "Command key '"))
    ]


def test_the_command_keys_are_logged_by_the_managers_logger(lines, service):
    _build_manager(service).initialize_commands()

    assert len(_of_the_check(lines.manager)) == 7
    assert _of_the_check(lines.mixin) == []
    assert _of_the_check(lines.root) == []


@pytest.mark.parametrize(
    "arguments",
    [(), (object(),), (SimpleNamespace(logger=None),)],
    ids=["none", "no logger", "logger is None"],
)
def test_a_function_without_a_logger_logs_on_the_modules_logger(lines, arguments):
    commands = {
        "pre_compile_cmds": [],
        "compile_cmds": [],
        "post_compile_cmds": [],
        "pre_run_cmds": [f"./login {PASSWORD_OPTION}"],
        "run_cmd": {
            "working_dir": "/app",
            "command_binary": "./demo",
            "command_args": "",
            "timeout": 1,
            "environment": {},
        },
        "post_run_cmds": [],
    }

    @service_manager_mixin.validate_cmd
    def generate(*_):
        return commands

    assert generate(*arguments) is commands

    assert len(_of_the_check(lines.mixin)) == 7
    assert [line for line in lines.mixin if "--password=<MASKED>" in line]
    assert not [line for line in lines.mixin if SECRET in line]


@pytest.mark.parametrize(
    "module",
    [service_manager_mixin, services_interface],
    ids=["the manager's lines", "render_commands"],
)
def test_nothing_is_masked_above_debug(lines, service, monkeypatch, module):
    masked = []
    monkeypatch.setattr(module, "masked_command_text", masked.append)
    logger = logging.getLogger(MANAGER_LOGGER)
    # A listed command, so that finalize_commands' loop has a line to print.
    monkeypatch.setattr(
        PicoquicServiceManager, "generate_pre_run_commands", lambda self: ["./login"]
    )

    logger.setLevel(logging.INFO)
    _build_manager(service).finalize_commands()
    assert masked == []

    # The same calls do mask at DEBUG, so the empty list above means something.
    logger.setLevel(logging.DEBUG)
    _build_manager(service).finalize_commands()
    assert masked != []


# The event, the version file and its dependencies.


def test_the_generated_events_line_is_masked_and_the_event_is_not(
    lines, service, event_manager
):
    recorder = _Recorder()
    event_manager.register_observer(recorder)
    manager = _build_manager(service, event_manager)
    command = f"./demo {PASSWORD_OPTION} {'x' * 300}"

    manager.emit_command_generated("run", command)

    prefix = "Emitted command generated event for phase run: "
    _assert_masked(lines, prefix)
    (line,) = _starting_with(lines, prefix)
    assert line.endswith(f"{'x' * 150}...")
    (event,) = [e for e in recorder.events if isinstance(e, CommandGeneratedEvent)]
    assert event.data["command"] == f"{command[:200]}..."


def test_a_dependencys_sensitive_key_is_masked(lines, service):
    dependencies = [{"name": "picotls", "access_token": SECRET}]
    service.implementation.version_config = {"dependencies": dependencies}
    manager = _build_manager(service)

    _, loaded = manager.load_version_config()

    _assert_masked(lines, "Extracted dependencies: ", placeholder="<TOKEN>")
    assert loaded == [{"name": "picotls", "access_token": SECRET}]


def test_a_found_version_files_sensitive_variable_is_masked(lines):
    version_config = {"commit": "abc123", "env": {"DB_PASSWORD": SECRET}}
    plugin_manager = MagicMock()
    plugin_manager.get_plugin.return_value = SimpleNamespace(path=None)
    config = SimpleNamespace(
        implementation=SimpleNamespace(version=None, version_config=None)
    )

    with (
        patch(
            "panther.plugins.core.plugin_decorators.get_version_config",
            return_value=version_config,
        ),
        patch("panther.plugins.core.plugin_loader_utils.PluginManagerUtils"),
    ):
        PluginFactory(plugin_manager).create_service_manager(
            protocol=SimpleNamespace(name="quic", version="rfc9000"),
            implementation=SimpleNamespace(name="picoquic", type="iut"),
            implementation_dir=Path("/nonexistent"),
            service_config_to_test=config,
        )

    _assert_masked(lines, "Found version_config: ", placeholder="<REDACTED>")
    assert config.implementation.version_config is version_config
    assert version_config["env"] == {"DB_PASSWORD": SECRET}


# The lines of the command processor, a configuration and a test case.


@pytest.mark.parametrize(
    ("command", "shown"),
    [
        (
            f"./login --password {SECRET}",
            "Parsed command: ./login --password=<MASKED>, Executable: ./login, "
            "Arguments: <MASKED>, Redirections: []",
        ),
        (
            f"DB_PASS='a {SECRET}' ./server > /a/log",
            "Parsed command: DB_PASS=<REDACTED> ./server > /a/log, "
            "Executable: <MASKED>, Arguments: <MASKED>, Redirections: <MASKED>",
        ),
        (
            f"./set-password {SECRET}",
            "Parsed command: ./set-password=<MASKED>, Executable: ./set-password, "
            "Arguments: <MASKED>, Redirections: []",
        ),
        (
            "./server -p 4443",
            "Parsed command: ./server -p 4443, Executable: ./server, "
            "Arguments: ['-p', '4443'], Redirections: []",
        ),
    ],
)
def test_a_parsed_commands_line_is_masked(lines, command, shown):
    parsed = ShellCommand(command)

    assert _starting_with(lines, "Parsed command: ") == [shown]
    assert parsed.command == command
    words = shlex.split(parsed.base_command)
    assert [parsed.executable, *parsed.arguments] == words


def test_the_pre_run_preview_is_masked_and_then_cut(lines):
    # The value ends after the 100th character
    command = f"./login {'x' * 70} --password {SECRET * 3} {'y' * 100}"

    CommandProcessor().process_commands({"pre_run_cmds": [command]})

    assert _starting_with(lines, "pre_run_cmds preview: ") == [
        "pre_run_cmds preview: " + f"./login {'x' * 70} --password=<MASKED> y..."
    ]


def test_a_configurations_summary_is_masked(lines):
    config = {
        "parameters": f"-v --password {SECRET}",
        "environment": {"API_TOKEN": SECRET},
        "words": ["--password", SECRET],
        "port": 4443,
    }
    before = copy.deepcopy(config)

    log_omega_config_summary(logging.getLogger(), "Test Config", config)

    assert _starting_with(lines, "Test Config: ") == [
        "Test Config: Config: parameters=-v --password=<MASKED>, "
        "environment(API_TOKEN=<TOKEN>), words=--password=<MASKED>, port=4443"
    ]
    assert config == before


@pytest.mark.parametrize("value", ["QUIC key update test", ["quic", "key", "exchange"]])
def test_the_word_key_in_a_configurations_text_is_kept(lines, value):
    log_omega_config_summary(logging.getLogger(), "Test Config", {"about": value})

    assert _starting_with(lines, "Test Config: ") == [
        f"Test Config: Config: about={value}"
    ]


def test_a_configurations_summary_is_built_at_debug_only(lines, monkeypatch):
    built = []
    monkeypatch.setattr(ConfigSummarizer, "summarize", lambda *_, **__: built.append(1))
    logger = logging.getLogger()

    logger.setLevel(logging.INFO)
    log_omega_config_summary(logger, "Test Config", {"port": 4443})
    assert built == []

    logger.setLevel(logging.DEBUG)
    log_omega_config_summary(logger, "Test Config", {"port": 4443})
    assert built == [1]


def test_a_configurations_differences_are_masked():
    shown = ConfigSummarizer.diff_configs(
        {"parameters": "-v"}, {"parameters": f"-v --password {SECRET}"}
    )

    assert "new=-v --password=<MASKED>" in shown
    assert SECRET not in shown


def _build_test_case(tmp_path, level, client_values):
    """Build the minimal config's test case at a log level, its client changed."""
    global_config, experiment = ConfigurationManager().load_full_config(
        str(MINIMAL_CONFIG)
    )
    global_config.logging.level = level
    test = experiment.tests[0]
    for name, value in client_values.items():
        setattr(test.services["picoquic_client"], name, value)
    test_case_impl.TestCase(test, global_config, MagicMock(), tmp_path)
    return test


def _test_case_line(tmp_path):
    """Return the line that shows the configuration in the test's own log file."""
    (line,) = {
        line
        for path in tmp_path.rglob("*.log")
        for line in path.read_text().splitlines()
        if "Creating test case '" in line
    }
    return line


def test_a_test_cases_configuration_is_masked(tmp_path):
    values = {
        "environment": {"API_TOKEN": SECRET, "PLAIN": "v"},
        "command_override": f"/opt/demo {PASSWORD_OPTION} -p 4443",
    }

    test = _build_test_case(tmp_path, "DEBUG", values)

    line = _test_case_line(tmp_path)
    assert SECRET not in line
    assert "'API_TOKEN': '<TOKEN>', 'PLAIN': 'v'" in line
    assert "/opt/demo --password=<MASKED> -p 4443" in line
    client = test.services["picoquic_client"]
    assert {name: getattr(client, name) for name in values} == values


def test_a_test_cases_configuration_without_a_secret_is_shown_as_it_is(tmp_path):
    values = {"command_override": "/opt/demo QUIC key update"}
    test = _build_test_case(tmp_path, "DEBUG", values)

    assert f" and test configuration '{test}'" in _test_case_line(tmp_path)


def _create_for_an_experiment(experiment_context):
    """Ask the factory for a plugin its plugin manager does not find."""
    plugin_manager = MagicMock()
    plugin_manager.get_plugin.return_value = None
    PluginFactory(plugin_manager).create_service_manager(
        protocol=SimpleNamespace(name="quic", version="rfc9000"),
        implementation=SimpleNamespace(name="picoquic", type="iut"),
        implementation_dir=Path("/nonexistent"),
        service_config_to_test=None,
        experiment_context=experiment_context,
    )


def test_the_experiment_a_service_is_built_for_is_masked(lines):
    context = {"name": "a key update", "environment": {"API_TOKEN": SECRET}}

    with pytest.raises(PluginLoadException):
        _create_for_an_experiment(context)

    assert _starting_with(lines, "Experiment context: ") == [
        "Experiment context: "
        "{'name': 'a key update', 'environment': {'API_TOKEN': '<TOKEN>'}}"
    ]
    assert context["environment"] == {"API_TOKEN": SECRET}


def _refuse(*_, **__):
    raise AssertionError("a line that is not logged was built")


def test_a_parsed_commands_line_is_built_at_debug_only(lines, monkeypatch):
    monkeypatch.setattr(
        sys.modules[ShellCommand.__module__], "masked_commands", _refuse
    )
    logging.getLogger(COMMAND_LOGGER).setLevel(logging.INFO)
    assert ShellCommand("./server").command == "./server"

    # The same call does build it at DEBUG, so the line above means something.
    logging.getLogger(COMMAND_LOGGER).setLevel(logging.DEBUG)
    with pytest.raises(AssertionError, match="not logged"):
        ShellCommand("./server")


def test_a_test_cases_line_is_built_at_debug_only(monkeypatch, tmp_path):
    monkeypatch.setattr(test_case_impl, "masked_command_text", _refuse)
    _build_test_case(tmp_path, "INFO", {})

    with pytest.raises(AssertionError, match="not logged"):
        _build_test_case(tmp_path, "DEBUG", {})


def test_an_experiments_line_is_built_at_debug_only(lines, monkeypatch):
    monkeypatch.setattr(
        sys.modules[PluginFactory.__module__], "masked_command_text", _refuse
    )
    logging.getLogger(FACTORY_LOGGER).setLevel(logging.INFO)
    with pytest.raises(PluginLoadException):
        _create_for_an_experiment({"name": "experiment"})

    logging.getLogger(FACTORY_LOGGER).setLevel(logging.DEBUG)
    with pytest.raises(AssertionError, match="not logged"):
        _create_for_an_experiment({"name": "experiment"})


# The line of an event whose text is not the event's own.


def test_the_generated_events_line_takes_the_text_it_is_given(
    lines, service, event_manager
):
    recorder = _Recorder()
    event_manager.register_observer(recorder)
    manager = _build_manager(service, event_manager)

    manager.emit_command_generated("run", f"a {SECRET}", log_text=lambda: "b --token c")

    prefix = "Emitted command generated event for phase run: "
    assert _starting_with(lines, prefix) == [f"{prefix}b --token=<MASKED>"]
    (event,) = [e for e in recorder.events if isinstance(e, CommandGeneratedEvent)]
    assert event.data["command"] == f"a {SECRET}"


def test_the_generated_events_line_is_built_at_debug_only(
    lines, service, event_manager, monkeypatch
):
    masked = []
    monkeypatch.setattr(
        CommandSummarizer,
        "summarize_single_command",
        lambda text, _: masked.append(text) or text,
    )
    manager = _build_manager(service, event_manager)
    logger = logging.getLogger(MANAGER_LOGGER)

    logger.setLevel(logging.INFO)
    masked.clear()
    manager.emit_command_generated("run", "a", log_text=lambda: masked.append("b"))
    assert masked == []

    logger.setLevel(logging.DEBUG)
    manager.emit_command_generated("run", "a", log_text=lambda: "b")
    assert masked == ["b"]


def test_the_audit_observers_line_masks_a_variable_in_a_dicts_text(
    lines, service, event_manager, tmp_path
):
    event_manager.register_observer(CommandAuditObserver(output_dir=tmp_path))
    manager = _build_manager(service, event_manager)
    command = str({"environment": {"API_TOKEN": SECRET}, "timeout": 5})

    manager.emit_command_generated("run", command)

    prefix = "Command generated for picoquic_client in phase run: "
    assert _starting_with(lines, prefix) == [
        f"{prefix}{command.replace(SECRET, '<TOKEN>')}"
    ]
    assert SECRET in (tmp_path / "command_audit.json").read_text()
