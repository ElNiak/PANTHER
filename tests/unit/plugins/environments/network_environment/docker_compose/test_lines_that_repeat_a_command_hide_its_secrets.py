"""A service's start script masks a secret only where its log repeats a command.

The compose environment renders a service's commands into the script its
container starts. The script runs each command as it is written, and the lines
that say which command runs show a placeholder for a secret. A script whose
commands hold no secret gets none of the masking. The DEBUG line about a phase's
final commands is masked too, while the event and the audit file keep the
commands. No script is run here.
"""

import json
import logging
import time
from types import SimpleNamespace

import pytest

from panther.core.command_processor.mixins import CommandEventMixin
from panther.core.events.service.emitter import ServiceEventEmitter
from panther.core.observer.impl.command_audit_observer import CommandAuditObserver
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose import (
    docker_compose,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

SECRET = "pa55-hidden"

# What the script holds only when it hides a command, or a variable
MASKING = (
    "PANTHER_HIDDEN_XTRACE",
    "SHOWN_CMD",
    "WRAPPED_SHOWN",
    "${6:-$cmd}",
    "<TOKEN>",
)


class Service(CommandEventMixin):
    """A service manager with the members the entrypoint render reads."""

    def __init__(self, pre_run=(), run=None, environments=None, event_manager=None):
        """Keep the commands; send their events when an event manager is given."""
        super().__init__()
        self.service_name = "svc_client"
        self.implementation_name = "picoquic"
        self.environments = environments or {}
        self.volumes = []
        self.service_config_to_test = SimpleNamespace(ports=[], timeout=5)
        if event_manager:
            self.service_emitter = ServiceEventEmitter(event_manager)
        self.run_cmd = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": list(pre_run),
            "post_run_cmds": [],
            "run_cmd": {"command_binary": "srv", "command_args": "-v", **(run or {})},
        }

    def get_test_context(self):
        """Name the test."""
        return "t1"

    def is_tester(self):
        """Tell that the service is an implementation under test."""
        return False


class Lines(logging.Handler):
    """Keep the message of every record a logger emits."""

    def __init__(self):
        """Start with no message."""
        super().__init__(logging.DEBUG)
        self.messages = []

    def emit(self, record):
        """Keep the record's message."""
        self.messages.append(record.getMessage())


def render(folder, service, event_manager=None):
    """Return the start script the compose environment renders for a service."""
    folder.mkdir()
    compose = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(folder),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=event_manager,
    )
    compose.services_managers = [service]
    compose.initialize(None, folder, event_manager, None)
    compose.services_managers = [service]
    script = folder / "entrypoint.sh"
    compose.generate_entrypoint_with_structured_args(
        service,
        {"output_dir": str(folder), "log_dir": str(folder / "logs")},
        "run_timestamp",
        script,
        folder / "entrypoint_template.sh",
    )
    return script.read_text()


# What each dump of the environment goes through
ADDRESSES_MASKED = "LC_ALL=C sed 's|://[^/[:space:]][^/[:space:]]*@|://<REDACTED>@|g'"


def test_a_script_whose_commands_hold_no_secret_gets_no_masking(tmp_path):
    # A file's name that ends in .key is no secret, nor is a variable's PLAIN
    service = Service(
        pre_run=[
            "echo $PLAIN && ls /opt/ticket/ticket.key",
            "log_in() {\n  true\n}",
            "log_in",
        ],
        run={"command_args": "-T /opt/ticket/ticket.key -n servername"},
        environments={"PLAIN": "v", "SSLKEYLOGFILE": "/app/logs/keys.txt"},
    )

    script = render(tmp_path / "render", service)

    assert [text for text in MASKING if text in script] == []
    assert f'  env | {ADDRESSES_MASKED} > "$cmd_env_file" || :' in script


@pytest.mark.parametrize(
    ("change", "masking"),
    [
        (
            {"pre_run": [f"true --token {SECRET}"]},
            ["PANTHER_HIDDEN_XTRACE", "${6:-$cmd}"],
        ),
        (
            {"run": {"command_args": "$API_TOKEN"}},
            ["PANTHER_HIDDEN_XTRACE", "SHOWN_CMD", "WRAPPED_SHOWN"],
        ),
        ({"environments": {"API_TOKEN": SECRET}}, ["<TOKEN>"]),
        ({"run": {"environment": {"API_TOKEN": SECRET}}}, ["<TOKEN>"]),
        ({"pre_run": [f"API_TOKEN={SECRET} true"]}, [*MASKING[:1], *MASKING[3:]]),
    ],
    ids=["a phase command", "the run command", "a variable", "its own", "an assigned"],
)
def test_a_script_gets_the_masking_its_secret_needs(tmp_path, change, masking):
    script = render(tmp_path / "render", Service(**change))

    assert [text for text in MASKING if text in script] == masking


def test_a_variable_the_shell_cannot_export_is_in_no_dump(tmp_path):
    service = Service(run={"environment": {"my.token": SECRET, "API_TOKEN": SECRET}})

    script = render(tmp_path / "render", service)

    dump = f'env ${{API_TOKEN+"API_TOKEN=<TOKEN>"}} env | {ADDRESSES_MASKED}'
    assert f'  {dump} > "$cmd_env_file" || :' in script
    assert "my.token=<TOKEN>" not in script


def test_the_line_that_names_a_function_call_is_masked(tmp_path):
    # A command of one word is taken for a function's name
    service = Service(pre_run=[f"https://h/?password={SECRET}"])

    lines = render(tmp_path / "render", service).splitlines()

    shown = "https://h/?password=<REDACTED>"
    assert f'log "Executing function call: {shown}"' in lines


def test_the_script_runs_each_command_as_it_is_written(tmp_path):
    service = Service(
        pre_run=[f"true --token {SECRET}", f"echo --token {SECRET}"],
        run={"command_args": f"--password {SECRET}"},
        environments={"API_TOKEN": SECRET},
    )

    lines = render(tmp_path / "render", service).splitlines()

    assert f'  export API_TOKEN="{SECRET}"' in lines
    assert f'FULL_CMD="srv --password {SECRET}"' in lines
    assert f"echo --token {SECRET}" in lines
    assert f"MULTILINE_CMD='true --token {SECRET}'" in lines
    (plain,) = [line for line in lines if '"true --token=<MASKED>"' in line]
    assert ' "$MULTILINE_CMD" ' in plain
    assert plain.endswith(' "true --token=<MASKED>" || {')
    # No log line holds the value
    assert not [
        line
        for line in lines
        if SECRET in line and line.lstrip().startswith(("log ", 'echo "'))
    ]


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
def test_the_final_commands_are_masked_for_their_line_only(
    tmp_path, monkeypatch, level
):
    masked = []
    monkeypatch.setattr(
        docker_compose, "masked_commands", lambda value: masked.append(1) or value
    )
    EventManager.reset_instance()
    events = EventManager.get_instance()
    events.register_observer(CommandAuditObserver(output_dir=tmp_path / "audit"))
    service = Service(pre_run=["echo first"], event_manager=events)
    service.logger = logging.Logger("start-script-secrets-test", level)
    try:
        render(tmp_path / "render", service, events)
    finally:
        EventManager.reset_instance()

    # One phase command and the run command
    assert len(masked) == (2 if level == logging.DEBUG else 0)


def test_a_hidden_command_with_many_blank_lines_is_read_in_a_short_time(tmp_path):
    gap = "\n" * 20_000
    service = Service(pre_run=[f"true --password {SECRET}{gap}true"])

    start = time.process_time()
    render(tmp_path / "render", service)

    assert time.process_time() - start < 8


def test_the_final_commands_line_is_masked_and_the_record_is_not(tmp_path):
    EventManager.reset_instance()
    events = EventManager.get_instance()
    observer = CommandAuditObserver(output_dir=tmp_path / "audit")
    events.register_observer(observer)
    service = Service(
        pre_run=["echo first", f"login --password {SECRET}"],
        # The program's name asks for the secret: the text of the run command's
        # dict does not hold the two side by side
        run={"command_binary": "set-password", "command_args": f"{SECRET} -p 4443"},
        event_manager=events,
    )
    service.logger = logging.Logger("start-script-secrets-test")
    kept = Lines()
    service.logger.addHandler(kept)
    try:
        render(tmp_path / "render", service, events)
    finally:
        EventManager.reset_instance()

    lines = kept.messages
    (pre_run,) = [line for line in lines if " phase pre_run: " in line]
    assert pre_run.endswith(": echo first\nlogin --password=<MASKED>")
    (run,) = [line for line in lines if " phase run: " in line]
    assert "'command_args': '<MASKED> -p 4443'" in run
    assert not [line for line in lines if SECRET in line]
    history = json.loads(observer.audit_file.read_text())["command_history"]
    (record,) = history["svc_client_pre_run"]
    assert f"login --password {SECRET}" in record["command"]
    (record,) = history["svc_client_run"]
    assert f"'command_args': '{SECRET} -p 4443'" in record["command"]
