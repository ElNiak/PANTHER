"""Command events name the service's protocol, and the mixins name their hosts.

A host of ``CommandEventMixin`` drives the real ``ServiceEventEmitter`` over a
mock event manager, and each test reads the events the manager was notified of;
the tests of the command an event carries, with the audit off and on, and one
that sends two tests' records to a real command audit use a real event manager.
"""

import inspect
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import panther.core.command_processor.mixins as mixins_package
from panther.core.command_processor.mixins import (
    CommandEventMixin,
    CommandModificationMixin,
)
from panther.core.docker_builder.plugin_mixin.environment_manager_docker_mixin import (
    StagedDockerMixin,
)
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)
from panther.core.events.service.emitter import ServiceEventEmitter
from panther.core.events.service.events import (
    CommandGeneratedEvent,
    CommandGenerationStartedEvent,
    DockerBuildCompletedEvent,
    DockerBuildFailedEvent,
    DockerBuildStartedEvent,
)
from panther.core.observer.base.observer_interface import IObserver
from panther.core.observer.impl.command_audit_observer import CommandAuditObserver
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment import BaseExecutionEnvironment
from panther.plugins.services.services_interface import IServiceManager

_REPO_ROOT = Path(__file__).resolve().parents[3]


class StandInHost(CommandEventMixin):
    """A mixin host holding only the attributes it is given.

    ``IServiceManager.__init__`` sets ``service_name``, ``implementation_name``,
    ``service_protocol``, ``service_emitter`` and ``logger``; a test passes the
    ones it needs and leaves the others absent.
    """

    def __init__(self, **attributes):
        for name, value in attributes.items():
            setattr(self, name, value)


def emitting_host(**attributes):
    """Return a host with a real emitter and a mock logger, and the event manager.

    Args:
        **attributes: The host's other attributes.

    Returns:
        The host and the mock event manager its emitter notifies.
    """
    event_manager = MagicMock()
    host = StandInHost(
        service_emitter=ServiceEventEmitter(event_manager),
        logger=MagicMock(),
        **attributes,
    )
    return host, event_manager


def notified(event_manager):
    """Return the events the manager was notified of, in order."""
    return [call.args[0] for call in event_manager.notify.call_args_list]


def command_events(host, event_manager):
    """Emit both command events from the host and return what was notified."""
    host.emit_command_generation_started("run")
    host.emit_command_generated("run", "./server --port 4443")
    events = notified(event_manager)
    assert [type(event) for event in events] == [
        CommandGenerationStartedEvent,
        CommandGeneratedEvent,
    ]
    return events


# The command events carry the service's protocol and implementation.


def test_service_protocol_names_both_command_events():
    host, event_manager = emitting_host(
        service_name="server",
        implementation_name="picoquic",
        service_protocol=SimpleNamespace(name="quic"),
    )

    events = command_events(host, event_manager)

    assert [event.data["protocol"] for event in events] == ["quic", "quic"]


def test_a_host_holding_only_protocol_names_it():
    host, event_manager = emitting_host(
        service_name="tester", protocol=SimpleNamespace(name="quic")
    )

    events = command_events(host, event_manager)

    assert [event.data["protocol"] for event in events] == ["quic", "quic"]


def test_service_protocol_wins_over_protocol():
    host, event_manager = emitting_host(
        service_protocol=SimpleNamespace(name="quic"),
        protocol=SimpleNamespace(name="http"),
    )

    events = command_events(host, event_manager)

    assert [event.data["protocol"] for event in events] == ["quic", "quic"]


def test_a_service_protocol_without_a_name_falls_through_to_protocol():
    host, event_manager = emitting_host(
        service_protocol="quic", protocol=SimpleNamespace(name="minip")
    )

    events = command_events(host, event_manager)

    assert [event.data["protocol"] for event in events] == ["minip", "minip"]


def test_a_host_with_no_named_protocol_sends_unknown():
    host, event_manager = emitting_host(service_protocol="quic")

    events = command_events(host, event_manager)

    assert [event.data["protocol"] for event in events] == ["unknown", "unknown"]


@pytest.mark.parametrize("name", [None, ""], ids=["name-none", "name-empty"])
def test_a_service_protocol_with_an_empty_name_falls_through_to_protocol(name):
    host, event_manager = emitting_host(
        service_protocol=SimpleNamespace(name=name),
        protocol=SimpleNamespace(name="quic"),
    )

    events = command_events(host, event_manager)

    assert [event.data["protocol"] for event in events] == ["quic", "quic"]


@pytest.mark.parametrize("name", [None, ""], ids=["name-none", "name-empty"])
def test_protocols_with_empty_names_send_unknown(name):
    host, event_manager = emitting_host(
        service_protocol=SimpleNamespace(name=name),
        protocol=SimpleNamespace(name=name),
    )

    events = command_events(host, event_manager)

    assert [event.data["protocol"] for event in events] == ["unknown", "unknown"]


def test_both_command_events_name_the_implementation():
    host, event_manager = emitting_host(implementation_name="picoquic")

    events = command_events(host, event_manager)

    assert [event.data["implementation"] for event in events] == [
        "picoquic",
        "picoquic",
    ]


def test_command_events_without_an_implementation_send_unknown():
    host, event_manager = emitting_host()

    events = command_events(host, event_manager)

    assert [event.data["implementation"] for event in events] == [
        "unknown",
        "unknown",
    ]


def test_docker_build_started_names_the_implementation():
    host, event_manager = emitting_host(implementation_name="picoquic")

    host.emit_docker_build_started("/build/Dockerfile", image_name="pq:latest")

    (event,) = notified(event_manager)
    assert isinstance(event, DockerBuildStartedEvent)
    assert event.data["implementation"] == "picoquic"
    assert event.data["image_name"] == "pq:latest"


def emitted(emit, **arguments):
    """Call one of a real emitter's methods and return the event it notified.

    Args:
        emit: The name of the ``ServiceEventEmitter`` method to call.
        **arguments: The keyword arguments of the call.

    Returns:
        The one event the emitter's mock event manager was notified of.
    """
    event_manager = MagicMock()
    getattr(ServiceEventEmitter(event_manager), emit)(**arguments)
    (event,) = notified(event_manager)
    return event


@pytest.mark.parametrize(
    ("build", "keys"),
    [
        (
            lambda: CommandGenerationStartedEvent(
                service_id="server", service_name="server", phase="run"
            ),
            ["implementation", "protocol"],
        ),
        (
            lambda: CommandGeneratedEvent(
                service_id="server", service_name="server", phase="run", command="c"
            ),
            ["implementation", "protocol"],
        ),
        (
            lambda: DockerBuildStartedEvent(
                service_id="server", service_name="server", dockerfile_path="D"
            ),
            ["implementation"],
        ),
        (
            lambda: emitted(
                "emit_docker_build_started",
                service_id="server",
                service_name="server",
                dockerfile_path="D",
                image_name="img",
            ),
            ["implementation"],
        ),
    ],
    ids=[
        "CommandGenerationStartedEvent",
        "CommandGeneratedEvent",
        "DockerBuildStartedEvent",
        "emit_docker_build_started",
    ],
)
def test_an_event_built_without_the_keywords_stores_them_as_none(build, keys):
    event = build()

    assert [(key, key in event.data, event.data.get(key)) for key in keys] == [
        (key, True, None) for key in keys
    ]


@pytest.mark.parametrize(
    ("function", "keywords"),
    [
        (CommandGenerationStartedEvent.__init__, ["implementation", "protocol"]),
        (
            CommandGeneratedEvent.__init__,
            ["implementation", "protocol", "test_name"],
        ),
        (DockerBuildStartedEvent.__init__, ["implementation"]),
        (
            ServiceEventEmitter.emit_command_generated,
            ["implementation", "protocol", "command_type", "test_name"],
        ),
    ],
    ids=[
        "CommandGenerationStartedEvent",
        "CommandGeneratedEvent",
        "DockerBuildStartedEvent",
        "emit_command_generated",
    ],
)
def test_the_implementation_and_protocol_are_keyword_only(function, keywords):
    parameters = inspect.signature(function).parameters.values()

    assert [
        parameter.name
        for parameter in parameters
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY
    ] == keywords


# A command generated event carries the whole command when a command audit is
# registered, and otherwise the command cut at 200 characters; it also carries
# its kind and its test.


class Recorder(IObserver):
    """Keep every event the event manager delivers."""

    def __init__(self):
        super().__init__()
        self.events = []

    def on_event(self, event):
        self.events.append(event)


def generated_command(*observers):
    """Send a 500-character command through a real event manager.

    Args:
        *observers: The observers registered beside a recording one.

    Returns:
        The command the delivered event carries.
    """
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    recorder = Recorder()
    try:
        for observer in (*observers, recorder):
            event_manager.register_observer(observer)
        host = StandInHost(
            service_name="server",
            service_emitter=ServiceEventEmitter(event_manager),
            logger=MagicMock(),
        )
        host.emit_command_generated("run", "x" * 500)
    finally:
        EventManager.reset_instance()
    (event,) = [e for e in recorder.events if isinstance(e, CommandGeneratedEvent)]
    return event.data["command"]


def test_with_the_audit_off_a_command_generated_event_carries_the_cut_command():
    assert generated_command() == "x" * 200 + "..."


def test_with_the_audit_on_a_command_generated_event_carries_the_whole_command(
    tmp_path,
):
    assert generated_command(CommandAuditObserver(output_dir=tmp_path)) == "x" * 500


class StandInHostInATest(StandInHost):
    """A host that names the test it runs in, as a service manager does."""

    def get_test_context(self):
        return "t1"


class StandInHostInAnUnnamedTest(StandInHost):
    """A host whose test name is empty, as a test with a blank name gets."""

    def get_test_context(self):
        return ""


@pytest.mark.parametrize(
    ("host_class", "command_type", "entity_id"),
    [
        (StandInHost, None, "server:run:generated"),
        (StandInHost, "final", "server:run:final"),
        (StandInHostInATest, None, "server:run:generated:t1"),
        (StandInHostInATest, "final", "server:run:final:t1"),
        (StandInHostInAnUnnamedTest, "final", "server:run:final"),
    ],
    ids=[
        "generated",
        "final",
        "generated-in-a-test",
        "final-in-a-test",
        "final-in-an-unnamed-test",
    ],
)
def test_the_entity_id_names_the_service_phase_and_kind(
    host_class, command_type, entity_id
):
    event_manager = MagicMock()
    host = host_class(
        service_name="server",
        service_emitter=ServiceEventEmitter(event_manager),
        logger=MagicMock(),
    )

    host.emit_command_generated("run", "cmd", command_type=command_type)

    (event,) = notified(event_manager)
    assert (event.entity_id, event.data["command_type"]) == (entity_id, command_type)


def test_the_event_names_the_hosts_test_or_none():
    event_manager = MagicMock()
    emitter = ServiceEventEmitter(event_manager)

    for host_class in (StandInHostInATest, StandInHost):
        host_class(service_emitter=emitter, logger=MagicMock()).emit_command_generated(
            "run", "cmd"
        )

    assert [event.data["test_name"] for event in notified(event_manager)] == [
        "t1",
        None,
    ]


class StandInHostAcrossTests(StandInHost):
    """A host whose test changes from one test to the next, as a run's does."""

    def get_test_context(self):
        return self.test_name


def test_two_tests_final_records_within_a_second_both_reach_the_audit(tmp_path):
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    audit = CommandAuditObserver(output_dir=tmp_path)
    try:
        event_manager.register_observer(audit)
        host = StandInHostAcrossTests(
            service_name="server",
            service_emitter=ServiceEventEmitter(event_manager),
            logger=MagicMock(),
        )
        for test_name in ("t1", "t2"):
            host.test_name = test_name
            host.emit_command_generated("run", "./server", command_type="final")
            # The experiment clears this cache after each test
            event_manager.clear_signature_cache()
    finally:
        EventManager.reset_instance()

    assert [record["test_name"] for record in audit.command_history["server_run"]] == [
        "t1",
        "t2",
    ]


# The mixins package names every class that mixes them in.


#: A child Python imports the modules of ``panther`` and prints, as its last
#: line, each mixin's direct subclasses defined in ``panther`` and the
#: ``panther.tools.docs_gen`` modules that ended up loaded. The walk never
#: descends into two packages: ``panther.tools.docs_gen``, whose mkdocs
#: generators build documentation pages when they are imported, and the
#: panther_ivy submodule, whose modules, scripts and tests run code when they
#: are imported. It recurses by hand, because ``pkgutil.walk_packages`` imports
#: every package below a skipped name in order to recurse into it.
_LIST_HOSTS = """
import importlib
import json
import pkgutil
import sys

import panther
from panther.core.command_processor.mixins import (
    CommandEventMixin,
    CommandModificationMixin,
)

DOCS_GEN = "panther.tools.docs_gen"
LEFT_OUT = (DOCS_GEN, "panther.plugins.services.testers.panther_ivy")


def under(name, package):
    return name == package or name.startswith(package + ".")


def walk(path, prefix):
    for module in pkgutil.iter_modules(path, prefix):
        if any(under(module.name, package) for package in LEFT_OUT):
            continue
        try:
            imported = importlib.import_module(module.name)
        except BaseException as error:
            print("not imported:", module.name, type(error).__name__)
            continue
        if module.ispkg:
            walk(getattr(imported, "__path__", None) or [], module.name + ".")


walk(panther.__path__, "panther.")
print(json.dumps({
    "panther": panther.__file__,
    "docs_gen_modules": sorted(name for name in sys.modules if under(name, DOCS_GEN)),
    "hosts": {
        mixin.__name__: sorted(
            f"{host.__module__}.{host.__qualname__}"
            for host in mixin.__subclasses__()
            if host.__module__.startswith("panther.")
        )
        for mixin in (CommandEventMixin, CommandModificationMixin)
    },
}))
"""


@pytest.fixture(scope="module")
def listing_of_panther_modules():
    """Return what the child prints once it has imported the ``panther`` modules.

    The modules are imported in a child Python started from the repository root,
    so the pytest worker's own modules and plugin registry stay as they were. A
    module that fails to import is skipped, and the walk never descends into
    ``panther.tools.docs_gen`` or the panther_ivy submodule.

    Returns:
        A dict with ``panther``, the file the child imported ``panther`` from;
        ``docs_gen_modules``, the sorted names of the ``panther.tools.docs_gen``
        modules loaded in the child; and ``hosts``, a dict from each mixin's name
        to the sorted dotted names of the classes in ``panther`` that subclass it
        directly.
    """
    result = subprocess.run(
        [sys.executable, "-c", _LIST_HOSTS],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=_REPO_ROOT,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    assert result.returncode == 0, result.stderr
    listing = json.loads(result.stdout.strip().splitlines()[-1])
    assert Path(listing["panther"]).resolve().is_relative_to(_REPO_ROOT)
    return listing


@pytest.fixture(scope="module")
def hosts_of_every_panther_module(listing_of_panther_modules):
    """Return each mixin's hosts among the ``panther`` modules the child imported.

    Args:
        listing_of_panther_modules: What the child printed.

    Returns:
        A dict from each mixin's name to the dotted names of the classes in
        ``panther`` that subclass it directly, sorted.
    """
    return listing_of_panther_modules["hosts"]


def test_the_module_walk_never_descends_into_a_package_it_leaves_out(
    listing_of_panther_modules,
):
    assert listing_of_panther_modules["docs_gen_modules"] == []


def dotted_name(cls):
    """Return a class's module and qualified name, joined by a dot."""
    return f"{cls.__module__}.{cls.__qualname__}"


def bullet_of(mixin_name):
    """Return the package docstring's bullet for one mixin.

    Args:
        mixin_name: The mixin's class name.

    Returns:
        The text after the bullet's double-backtick mixin name, up to the next
        bullet.
    """
    _, _, rest = mixins_package.__doc__.partition(f"- ``{mixin_name}``")
    return rest.split("\n- ")[0]


@pytest.mark.parametrize(
    ("mixin", "hosts"),
    [
        (
            CommandEventMixin,
            [IServiceManager, ServiceManagerDockerMixin, StagedDockerMixin],
        ),
        (CommandModificationMixin, [BaseExecutionEnvironment]),
    ],
    ids=["CommandEventMixin", "CommandModificationMixin"],
)
def test_the_mixins_package_names_every_class_that_mixes_them_in(
    mixin, hosts, hosts_of_every_panther_module
):
    assert hosts_of_every_panther_module[mixin.__name__] == sorted(
        dotted_name(host) for host in hosts
    )
    assert [
        host.__name__
        for host in hosts
        if f"``{host.__name__}``" not in bullet_of(mixin.__name__)
    ] == []


# What each of the mixin's four methods reads and falls back to.


def test_every_method_falls_back_to_the_class_name_for_the_service_name():
    host, event_manager = emitting_host()

    host.emit_command_generation_started("run")
    host.emit_command_generated("run", "cmd")
    host.emit_docker_build_started("/build/Dockerfile")
    host.emit_docker_build_completed("img", success=True)

    assert [event.data["service_name"] for event in notified(event_manager)] == [
        "StandInHost"
    ] * 4


def test_a_service_name_of_none_passes_through():
    host, event_manager = emitting_host(service_name=None)

    host.emit_command_generation_started("run")
    host.emit_command_generated("run", "cmd")

    assert [event.data["service_name"] for event in notified(event_manager)] == [
        None,
        None,
    ]


def test_an_image_name_of_none_falls_back_to_the_implementation():
    host, event_manager = emitting_host(implementation_name="picoquic")

    host.emit_docker_build_started("/build/Dockerfile")
    host.emit_docker_build_started("/build/Dockerfile", image_name=None)

    assert [event.data["image_name"] for event in notified(event_manager)] == [
        "picoquic",
        "picoquic",
    ]


def test_an_empty_image_name_passes_through():
    host, event_manager = emitting_host(implementation_name="picoquic")

    host.emit_docker_build_started("/build/Dockerfile", image_name="")

    (event,) = notified(event_manager)
    assert event.data["image_name"] == ""


def test_an_image_name_falls_back_to_unknown_without_an_implementation():
    host, event_manager = emitting_host()

    host.emit_docker_build_started("/build/Dockerfile")

    (event,) = notified(event_manager)
    assert event.data["image_name"] == "unknown"


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        ({}, None),
        ({"image_name": None}, None),
        ({"image_name": ""}, ""),
        ({"image_name": "pq:latest"}, "pq:latest"),
    ],
    ids=["left-out", "none", "empty", "given"],
)
def test_the_emitter_stores_the_image_name_it_was_given(given, stored):
    event = emitted(
        "emit_docker_build_started",
        service_id="server",
        service_name="server",
        dockerfile_path="D",
        **given,
    )

    assert event.data["image_name"] == stored


def call_every_method(host):
    """Call each of the mixin's four methods once."""
    host.emit_command_generation_started("run")
    host.emit_command_generated("run", "cmd")
    host.emit_docker_build_started("/build/Dockerfile")
    host.emit_docker_build_completed("img", success=False)


@pytest.mark.parametrize(
    "attributes",
    [{}, {"service_emitter": None}],
    ids=["no-emitter", "emitter-none"],
)
def test_a_host_without_an_emitter_needs_no_logger(attributes):
    # The host has no logger, so a method that logs raises AttributeError
    call_every_method(StandInHost(**attributes))


def test_a_falsy_emitter_and_the_hosts_logger_are_never_called():
    emitter = MagicMock()
    emitter.__bool__.return_value = False
    logger = MagicMock()

    call_every_method(StandInHost(service_emitter=emitter, logger=logger))

    assert emitter.method_calls == []
    assert logger.method_calls == []


def test_a_truthy_emitter_without_a_logger_raises_after_the_event():
    event_manager = MagicMock()
    host = StandInHost(service_emitter=ServiceEventEmitter(event_manager))

    with pytest.raises(AttributeError):
        host.emit_command_generation_started("run")

    assert len(notified(event_manager)) == 1


def test_an_emitter_without_the_method_raises_before_logging():
    logger = MagicMock()
    host = StandInHost(service_emitter=SimpleNamespace(), logger=logger)

    with pytest.raises(AttributeError):
        host.emit_command_generated("run", "cmd")

    logger.debug.assert_not_called()


def test_a_successful_build_emits_a_completed_event():
    host, event_manager = emitting_host(service_name="server")

    host.emit_docker_build_completed("pq:latest", success=True)

    (event,) = notified(event_manager)
    assert isinstance(event, DockerBuildCompletedEvent)
    assert event.data["success"] is True
    assert event.data["image_name"] == "pq:latest"
    host.logger.info.assert_called_once()


def test_a_failed_build_emits_a_failed_event_with_its_message():
    host, event_manager = emitting_host(service_name="server")

    host.emit_docker_build_completed("pq:latest", success=False, error_message="boom")
    host.emit_docker_build_completed("pq:latest", success=False)

    events = notified(event_manager)
    assert [type(event) for event in events] == [DockerBuildFailedEvent] * 2
    assert [event.data["error_message"] for event in events] == [
        "boom",
        "Docker build failed",
    ]
    assert host.logger.error.call_count == 2


def test_a_failed_build_without_a_failed_method_emits_completed_unsuccessful():
    emitter = MagicMock(spec=["emit_docker_build_completed"])
    host = StandInHost(
        service_name="server", service_emitter=emitter, logger=MagicMock()
    )

    host.emit_docker_build_completed("pq:latest", success=False)

    emitter.emit_docker_build_completed.assert_called_once()
    kwargs = emitter.emit_docker_build_completed.call_args.kwargs
    assert (kwargs["service_name"], kwargs["image_name"], kwargs["success"]) == (
        "server",
        "pq:latest",
        False,
    )
