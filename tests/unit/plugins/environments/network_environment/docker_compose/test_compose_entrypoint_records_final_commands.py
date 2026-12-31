"""The compose environment records the commands each service's entrypoint receives.

Two service managers send their command events through a real EventManager to a
real CommandAuditObserver; a real strace environment changes their commands,
and the compose environment then renders their entrypoints, as a run does, with
no pause between the steps. With no CommandAuditObserver registered, the same
run sends no record of the final commands, and an environment with no event
manager renders and sends none either.
"""

import json
import logging
import re
from types import SimpleNamespace

import pytest

from panther.core.command_processor.mixins import CommandEventMixin
from panther.core.events.service.emitter import ServiceEventEmitter
from panther.core.events.service.events import (
    CommandGeneratedEvent,
    CommandModifiedEvent,
)
from panther.core.observer.base.observer_interface import IObserver
from panther.core.observer.impl.command_audit_observer import CommandAuditObserver
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.services.service_manager_mixin import ServiceManagerMixin


class AuditedService(ServiceManagerMixin, CommandEventMixin):
    """A service manager with the shared command generation and a real emitter."""

    def __init__(self, name, event_manager):
        super().__init__()
        self.service_name = name
        self.implementation_name = "picoquic"
        self.service_emitter = ServiceEventEmitter(event_manager)
        self.service_config_to_test = SimpleNamespace(timeout=60, ports=[])
        self.environments = {}
        self.volumes = []

    def get_test_context(self):
        return "t1"

    def is_tester(self):
        return False

    def generate_run_command(self):
        return {
            "working_dir": "/app",
            "command_binary": f"{self.service_name}-binary",
            "command_args": "-p 4443",
            "timeout": 60,
            "environment": {},
        }


class PingPongLikeService(AuditedService):
    """A service that also records its run command as it generates it."""

    def generate_run_command(self):
        run_command = super().generate_run_command()
        self.emit_command_generated("run", str(run_command))
        return run_command


class Levels(logging.Handler):
    """Keep the level of every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.levels = []

    def emit(self, record):
        self.levels.append(record.levelno)


class Recorder(IObserver):
    """Keep every event the event manager delivers."""

    def __init__(self):
        super().__init__()
        self.events = []

    def on_event(self, event):
        self.events.append(event)


def run_to_the_entrypoints(event_manager, tmp_path):
    """Run two services from command generation to their rendered entrypoints.

    Args:
        event_manager: The event manager the services and environments use.
        tmp_path: The directory the environments write in.
    """
    services = [
        AuditedService("server", event_manager),
        PingPongLikeService("client", event_manager),
    ]
    strace = StraceEnvironment(
        env_config_to_test=StraceConfig(),
        output_dir=str(tmp_path / "strace"),
        env_type="execution",
        env_sub_type="strace",
        event_manager=event_manager,
    )
    for service in services:
        strace.modify_service_commands(
            service, "strace_wrapper", {"pre_run_cmds": ["echo strace-pre"]}
        )
        strace.modify_service_commands(
            service,
            "strace_post_processing",
            {"post_run_cmds": ["echo strace-post"]},
        )

    render = tmp_path / "render"
    render.mkdir()
    compose = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(render),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=event_manager,
    )
    compose.services_managers = services
    compose.initialize(None, render, event_manager, None)
    for service in services:
        compose.generate_entrypoint_with_structured_args(
            service,
            {"output_dir": str(render), "log_dir": str(render / "logs")},
            "run_timestamp",
            render / f"entrypoint_{service.service_name}.sh",
            render / "entrypoint_template.sh",
        )


@pytest.fixture
def audit(tmp_path):
    """Run two services to their rendered entrypoints with the audit on.

    Returns:
        The audit file's content and the levels the audit observer logged at.
    """
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    observer = CommandAuditObserver(output_dir=tmp_path / "audit")
    event_manager.register_observer(observer)
    levels = Levels()
    observer.logger.addHandler(levels)
    old_level = observer.logger.level
    observer.logger.setLevel(logging.DEBUG)
    try:
        run_to_the_entrypoints(event_manager, tmp_path)
    finally:
        observer.logger.removeHandler(levels)
        observer.logger.setLevel(old_level)
        EventManager.reset_instance()
    return json.loads(observer.audit_file.read_text()), levels.levels


@pytest.fixture
def events_without_an_audit(tmp_path):
    """Run two services to their rendered entrypoints with the audit off.

    Returns:
        Every event a recording observer, the only one registered, received.
    """
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    recorder = Recorder()
    event_manager.register_observer(recorder)
    try:
        run_to_the_entrypoints(event_manager, tmp_path)
    finally:
        EventManager.reset_instance()
    return recorder.events


def final_record(data, service, phase):
    """Return the one "final" record of a service's phase."""
    (record,) = [
        record
        for record in data["command_history"][f"{service}_{phase}"]
        if record["command_type"] == "final"
    ]
    return record


@pytest.mark.parametrize("service", ["server", "client"])
def test_each_service_records_its_final_pre_compile_commands(audit, service):
    data, _ = audit

    command = final_record(data, service, "pre_compile")["command"]

    assert "export SHELLOPTS" in command
    assert re.search(r"^env .*>> /app/logs/env\.log$", command, re.MULTILINE)


@pytest.mark.parametrize("service", ["server", "client"])
def test_the_final_records_hold_the_execution_environments_commands(audit, service):
    data, _ = audit

    assert "echo strace-pre" in final_record(data, service, "pre_run")["command"]
    assert "echo strace-post" in final_record(data, service, "post_run")["command"]


def test_a_generated_run_record_does_not_fold_the_final_one(audit):
    data, _ = audit

    records = data["command_history"]["client_run"]

    assert [record["command_type"] for record in records] == [None, "final"]
    assert "client-binary" in records[1]["command"]


@pytest.mark.parametrize("service", ["server", "client"])
def test_each_services_modifications_are_listed_under_it(audit, service):
    data, _ = audit

    modifications = data["modifications"][service]

    assert [(m["modifier"], m["test_name"]) for m in modifications] == [
        ("strace", "t1"),
        ("strace", "t1"),
    ]


def test_every_record_names_the_test(audit):
    data, _ = audit

    assert {
        record["test_name"]
        for key, records in data["command_history"].items()
        if key != "config_generation"
        for record in records
    } == {"t1"}


def test_the_audit_logs_no_warning(audit):
    _, levels = audit

    assert levels
    assert [level for level in levels if level >= logging.WARNING] == []


def test_with_the_audit_off_no_final_record_goes_out(events_without_an_audit):
    generated = [
        (event.data["service_name"], event.data["phase"], event.data["command_type"])
        for event in events_without_an_audit
        if isinstance(event, CommandGeneratedEvent)
    ]
    modified = [
        event.data["service_name"]
        for event in events_without_an_audit
        if isinstance(event, CommandModifiedEvent)
    ]

    assert generated == [("client", "run", None)]
    assert modified == ["server", "server", "client", "client"]


def test_an_environment_without_an_event_manager_renders_and_records_nothing(
    tmp_path,
):
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    recorder = Recorder()
    event_manager.register_observer(recorder)
    render = tmp_path / "render"
    render.mkdir()
    compose = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(render),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=None,
    )
    service = AuditedService("server", event_manager)
    try:
        compose.services_managers = [service]
        compose.initialize(None, render, None, None)
        compose.generate_entrypoint_with_structured_args(
            service,
            {"output_dir": str(render), "log_dir": str(render / "logs")},
            "run_timestamp",
            render / "entrypoint_server.sh",
            render / "entrypoint_template.sh",
        )
    finally:
        EventManager.reset_instance()

    assert (render / "entrypoint_server.sh").is_file()
    assert not [
        event for event in recorder.events if isinstance(event, CommandGeneratedEvent)
    ]
