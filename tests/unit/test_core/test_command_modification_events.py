"""An execution environment's command changes reach the observers as events."""

from panther.core.events.environment.events import (
    EnvironmentModificationCompletedEvent,
    EnvironmentModificationStartedEvent,
)
from panther.core.events.service.events import CommandModifiedEvent
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)

MODIFICATION_EVENTS = (
    EnvironmentModificationStartedEvent,
    EnvironmentModificationCompletedEvent,
    CommandModifiedEvent,
)


class DeliveredEvents:
    """An observer that keeps every event the EventManager delivers to it."""

    def __init__(self):
        self.events = []

    def on_event(self, event):
        self.events.append(event)


class StandInService:
    """The two attributes modify_service_commands reads from a service."""

    def __init__(self, service_name):
        self.service_name = service_name
        self.run_cmd = {
            "pre_run_cmds": ["cd /app"],
            "post_run_cmds": [],
            "run_cmd": {"command_env": {}},
        }


def strace_environment(tmp_path):
    # A real EventManager drops an event whose type, id and data repeat an
    # earlier one's. The package's autouse fixture resets the singleton again
    # after the test.
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    observer = DeliveredEvents()
    event_manager.register_observer(observer)
    environment = StraceEnvironment(
        env_config_to_test=StraceConfig(),
        output_dir=str(tmp_path),
        env_type="execution",
        env_sub_type="strace",
        event_manager=event_manager,
    )
    return environment, observer


def modify_like_build_and_apply(environment, service):
    # build_and_apply makes these two calls for each service: the wrapper, then
    # the post-processing commands alone.
    environment.modify_service_commands(
        service,
        "strace_wrapper",
        {
            "pre_run_cmds": ["strace -f -o /app/logs/trace.log"],
            "post_run_cmds": ["echo traced"],
            "environment": {"STRACE": "1"},
        },
    )
    environment.modify_service_commands(
        service,
        "strace_post_processing",
        {"post_run_cmds": ["gzip /app/logs/trace.log"]},
    )


def test_an_execution_environment_holds_its_emitter_as_event_emitter(tmp_path):
    environment, _ = strace_environment(tmp_path)

    assert getattr(environment, "environment_emitter", None) is None
    assert hasattr(environment.event_emitter, "emit_command_modified")


def test_every_modification_event_of_two_services_is_delivered(tmp_path):
    environment, observer = strace_environment(tmp_path)

    for name in ("server", "client"):
        modify_like_build_and_apply(environment, StandInService(name))

    delivered = [
        (type(e).__name__, e.entity_id)
        for e in observer.events
        if isinstance(e, MODIFICATION_EVENTS)
    ]
    expected = []
    for name in ("server", "client"):
        for modification_type in ("strace_wrapper", "strace_post_processing"):
            entity_id = f"strace_{name}_{modification_type}"
            expected += [
                ("EnvironmentModificationStartedEvent", entity_id),
                ("EnvironmentModificationCompletedEvent", entity_id),
                ("CommandModifiedEvent", entity_id),
            ]
    assert delivered == expected


def test_the_post_processing_call_reports_only_the_keys_it_changed(tmp_path):
    environment, observer = strace_environment(tmp_path)
    service = StandInService("server")

    modify_like_build_and_apply(environment, service)

    audit = [e for e in observer.events if isinstance(e, CommandModifiedEvent)]
    assert len(audit) == 2
    post_processing = audit[1]
    assert post_processing.get_type() == "service.command_modified"
    assert post_processing.data["service_name"] == "server"
    assert post_processing.data["phase"] == "run"
    assert post_processing.data["modifier"] == "strace"
    assert post_processing.data["original_command"] == "post_run_cmds=['echo traced']"
    assert post_processing.data["modified_command"] == (
        "post_run_cmds=['echo traced', 'gzip /app/logs/trace.log']"
    )
    details = post_processing.data["modification_details"]
    assert details["modification_type"] == "strace_post_processing"
    assert details["modifications"] == {
        "post_run_cmds": {
            "original": ["echo traced"],
            "modified": ["echo traced", "gzip /app/logs/trace.log"],
        }
    }
    completed = [
        e
        for e in observer.events
        if isinstance(e, EnvironmentModificationCompletedEvent)
    ]
    assert completed[1].data["modifications"] == details["modifications"]
    assert service.run_cmd["pre_run_cmds"] == [
        "cd /app",
        "strace -f -o /app/logs/trace.log",
    ]
    assert service.run_cmd["post_run_cmds"] == [
        "echo traced",
        "gzip /app/logs/trace.log",
    ]
    assert service.run_cmd["run_cmd"]["command_env"] == {"STRACE": "1"}


class StandInServiceInATest(StandInService):
    """A service that also names the test it runs in, as a service manager does."""

    def get_test_context(self):
        return "t1"


def test_each_command_modified_event_names_the_services_test(tmp_path):
    environment, observer = strace_environment(tmp_path)

    modify_like_build_and_apply(environment, StandInServiceInATest("server"))
    modify_like_build_and_apply(environment, StandInService("client"))

    audit = [e for e in observer.events if isinstance(e, CommandModifiedEvent)]
    assert [(e.data["service_name"], e.data["test_name"]) for e in audit] == [
        ("server", "t1"),
        ("server", "t1"),
        ("client", None),
        ("client", None),
    ]
