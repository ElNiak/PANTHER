"""An IUT reads the role its configuration sets, and its environment carries ROLE.

The managers are built as an experiment builds them: the config is loaded with
load_full_config, and the real test-case mixins' setup_services creates the
managers through a real PluginManager. No image check reaches a Docker daemon:
each test points DOCKER_HOST at a dead socket, and before and after it resets
every PluginManager, DockerBuilder and EventManager singleton the file's code
reads: the PluginManager this file imported with the DockerBuilder and
EventManager its module holds and, once panther's modules have been purged and
re-imported, the new classes the code's call-time imports reach. So no
manager, builder or event manager an earlier test left is consulted or kept.
Each test also restores DOCKER_BUILDKIT, COMPOSE_DOCKER_CLI_BUILD and
DOCKER_PY_VERBOSE, the variables a DockerBuilder's first initialization writes
when it is built with no config and a non-empty DOCKER_HOST, as every builder
in this file is. It writes DOCKER_HOST too when DOCKER_HOST is unset or empty, or
when the builder is given, or follows, a config whose docker section names a
server in docker_host_override, which no config in this file does; the fixtures
set DOCKER_HOST through monkeypatch, whose undo restores it. The levels a
builder sets on the docker and requests loggers are not restored.

The guards plant a leftover PluginManager, DockerBuilder and EventManager and
pin that a pair built and prepared after the reset neither consults nor keeps
one, that the reset after a test leaves none behind, that the autouse fixture
fresh_singletons runs that reset, that each test of the module run in the same
session as the guard resolves only the fixture of that name defined at its own
line in this module, that the plant leaves no environment change, and that the
variables restored are the ones a builder writes when it is built as every
builder in this file is. One guard runs in a child Python, which purges and
re-imports panther's modules, so that the re-imported classes are reset too
while this process's modules and logging stay as they are.

The root conftest's autouse artifact cleanup is outside this: it tears down
after DOCKER_HOST is restored, so at each test's end it pings the daemon the
restored environment reaches (the outer DOCKER_HOST, or docker-py's default
local socket when none is set) and, when one answers, force-removes its
containers whose name, and its images any of whose tags, holds "test" or
"panther" in any letter case. A manager built from an edited config is
constructed by its class, with five of the keyword arguments the plugin factory
passes (see ``rebuild``).

The network environment injects a client's wait for the ``server_ready_<target>``
marker of the server it targets, and the entrypoint writes
``server_ready_<service>`` only when the service's ROLE is "server". So an IUT
server must read as a server (or it waits for a marker nobody writes) and must
carry ROLE=server (or the client waits for a marker it never writes).

lsquic, mvfst, picoquic_shadow, quant, quic_go, aioquic, quiche and quinn
carry the IUT mixin without calling its standard initialization; picoquic
calls it. Each also carries the Docker mixin, whose prepare() builds or finds
the service's image. A manager without prepare() would build no image, and
preparing a service that runs one is refused (a stand-in manager pins that).
"""

import ast
import importlib
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from docker.errors import NotFound

import panther
from panther.config import ConfigurationManager
from panther.config.core.models import ProtocolRole
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.exceptions.experiment_exceptions import PluginValidationError
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.core.utils.logger_factory import LoggerFactory
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.plugin_manager import PluginManager

REPO_ROOT = Path(__file__).resolve().parents[4]
EXAMPLES = REPO_ROOT / "experiment-config"

# The IUT managers whose role tests run both as a server and as a client.
IUTS = [
    "quant",
    "quic_go",
    "lsquic",
    "mvfst",
    "picoquic_shadow",
    "picoquic",
    "aioquic",
    "quiche",
    "quinn",
]

PAIR = """logging:
  level: ERROR
paths:
  output_dir: "{output_dir}"
docker:
  force_build_docker_image: false
tests:
  - name: "roles"
    network_environment:
      type: docker_compose
    services:
      {server}_server:
        implementation:
          name: {server}
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server
        ports:
          - "4443:4443"
{server_extra}
      {client}_client:
        implementation:
          name: {client}
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: client
          target: {server}_server
        ports:
          - "5001:5001"
    steps:
      wait: 5
"""

SERVER_READY = "/app/coordination/server_ready_"
IVY_READY = "/app/coordination/*ivy*_ready"
IVY_COMPLETE = "Ivy compilation complete - "

DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"
PLUGIN_MANAGER_MODULE = "panther.plugins.plugin_manager"
DOCKER_BUILDER_MODULE = "panther.core.docker_builder.docker_builder"
EVENT_MANAGER_MODULE = "panther.core.observer.management.event_manager"
DOCKER_MIXIN_MODULE = (
    "panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin"
)

# The singleton classes that code reaches through an import it makes when it
# runs: the config loader imports PluginManager, whose module brings
# DockerBuilder and EventManager. After panther's modules are purged and
# re-imported, these are new classes, not the ones this file imported. Each
# row names the class's reset method.
CALL_TIME_SINGLETONS = [
    (PLUGIN_MANAGER_MODULE, "PluginManager", "reset_singleton"),
    (DOCKER_BUILDER_MODULE, "DockerBuilder", "reset_singleton"),
    (EVENT_MANAGER_MODULE, "EventManager", "reset_instance"),
]

# The variables a DockerBuilder's first initialization writes into os.environ
# when it is built with no config and a non-empty DOCKER_HOST, as every builder
# in this file is. It writes DOCKER_HOST too when DOCKER_HOST is unset or empty,
# or when the builder is given, or follows, a config whose docker section names
# a server in docker_host_override, which no config in this file does; the
# fixtures set DOCKER_HOST through monkeypatch, whose undo restores it.
DOCKER_BUILDER_ENVIRONMENT = [
    ("DOCKER_BUILDKIT", "1"),
    ("COMPOSE_DOCKER_CLI_BUILD", "1"),
    ("DOCKER_PY_VERBOSE", "1"),
]

# The exit status of a child that found a leftover consulted or kept.
CHILD_FAILED = 3

# The tag of the child's stdout line that carries its panther package's path;
# panther's logger also writes to that stdout, so the line is found by its tag.
CHILD_PANTHER_FILE_TAG = "PANTHER_FILE="

# Loads this file by its path in a child Python, runs the purge guard and
# prints the path of the panther package the child imported, tagged.
CHILD_CODE = (
    "import importlib.util, sys\n"
    "spec = importlib.util.spec_from_file_location('iut_role_guard', sys.argv[1])\n"
    "role = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(role)\n"
    "status = role.report_a_leftover_after_a_purge(sys.argv[2])\n"
    "import panther\n"
    "print(role.CHILD_PANTHER_FILE_TAG + panther.__file__)\n"
    "sys.exit(status)\n"
)


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes setup_services reads."""


class _RecordCollector(logging.Handler):
    """Keep the level name and message of every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append((record.levelname, record.getMessage()))


def _trio(plugin_manager_class):
    """Return a PluginManager class with the DockerBuilder and EventManager it uses.

    Args:
        plugin_manager_class: A PluginManager class.

    Returns:
        The PluginManager class, then the DockerBuilder and EventManager classes
        its module holds.
    """
    names = plugin_manager_class.__init__.__globals__
    return (plugin_manager_class, names["DockerBuilder"], names["EventManager"])


def _plugin_manager_classes():
    """Return the file's own PluginManager, and the call-time one when it differs."""
    current = getattr(sys.modules.get(PLUGIN_MANAGER_MODULE), "PluginManager", None)
    if current is None or current is PluginManager:
        return [PluginManager]
    return [PluginManager, current]


def _singleton_resets():
    """Return the reset method of every singleton class the file's code reads.

    The file's own PluginManager comes first, with the DockerBuilder and
    EventManager its module holds; each class the call-time imports reach is
    added when it differs from those.
    """
    own_manager, own_builder, own_event_manager = _trio(PluginManager)
    classes = [own_manager, own_builder, own_event_manager]
    resets = [
        own_manager.reset_singleton,
        own_builder.reset_singleton,
        own_event_manager.reset_instance,
    ]
    for module_name, class_name, reset_name in CALL_TIME_SINGLETONS:
        current = getattr(sys.modules.get(module_name), class_name, None)
        if current is not None and all(current is not known for known in classes):
            classes.append(current)
            resets.append(getattr(current, reset_name))
    return resets


def singletons_reset_around():
    """Reset every singleton the file's code reads, yield, then reset them again.

    The classes are looked up again after the yield: the code run in between
    may have imported new ones, so no PluginManager, DockerBuilder or
    EventManager is left behind.

    Yields:
        None, once, between the two resets.
    """
    for reset in _singleton_resets():
        reset()
    yield
    for reset in _singleton_resets():
        reset()


def record_builder_environment(patch):
    """Set the variables a DockerBuilder's first initialization writes, via ``patch``.

    ``patch`` records each variable's state before a builder can write it, so
    its undo restores that state whatever the builder wrote.

    Args:
        patch: The ``pytest.MonkeyPatch`` whose undo restores the variables.
    """
    for name, value in DOCKER_BUILDER_ENVIRONMENT:
        patch.setenv(name, value)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)
    record_builder_environment(monkeypatch)


@pytest.fixture(autouse=True)
def fresh_singletons():
    yield from singletons_reset_around()


def _plant(directory):
    """Leave a PluginManager, DockerBuilder and EventManager of each trio behind.

    A trio is the file's own PluginManager, or the call-time one when it
    differs, with the classes its module holds. Each planted builder holds a
    recording client, and each planted manager holds its trio's planted builder
    and event manager. The environment the builders write is restored.

    Args:
        directory: The directory under which each builder's HOME is set.

    Returns:
        A list of (classes, leftovers, client) per trio, the leftovers in the
        classes' order.
    """
    planted = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(directory / "home"))
        patch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)
        record_builder_environment(patch)
        for plugin_manager_class in _plugin_manager_classes():
            classes = _trio(plugin_manager_class)
            manager_class, builder_class, event_manager_class = classes
            builder_class.reset_singleton()
            builder = builder_class()
            client = MagicMock(name="leftover-client")
            client.images.get.side_effect = NotFound("not on the leftover client")
            builder.client = client
            builder.image_cache.set_docker_client(client)
            event_manager_class.reset_instance()
            event_manager = event_manager_class.get_instance()
            manager_class.reset_singleton()
            manager = manager_class(event_manager=event_manager)
            assert manager.docker_builder is builder
            planted.append((classes, (manager, builder, event_manager), client))
    return planted


def _unplant(planted):
    """Reset every class of each planted trio."""
    for (manager_class, builder_class, event_manager_class), _, _ in planted:
        manager_class.reset_singleton()
        builder_class.reset_singleton()
        event_manager_class.reset_instance()


def _leftovers_consulted_or_kept(planted):
    """Name each planted client that was called and each leftover still returned.

    Every client is read before the first ``get_instance()`` call, which builds
    a fresh instance of a class that holds none.
    """
    problems = []
    for classes, _, client in planted:
        if client.mock_calls:
            problems.append(
                f"{_trio_label(classes)} builder's leftover client was called "
                f"{len(client.mock_calls)} times"
            )
    for classes, leftovers, _ in planted:
        for singleton_class, leftover in zip(classes, leftovers):
            if singleton_class.get_instance() is leftover:
                problems.append(
                    f"{_trio_label(classes)} {singleton_class.__name__} is kept"
                )
    return problems


def _trio_label(classes):
    """Say whether a trio is the file's own classes or re-imported ones."""
    return "the file's own" if classes[0] is PluginManager else "the re-imported"


@pytest.fixture(scope="class")
def leftovers(tmp_path_factory):
    """Leave a PluginManager, DockerBuilder and EventManager of each trio behind.

    Class-scoped, it runs before the function-scoped autouse fixtures, as a
    leftover an earlier test left would be there before them. It yields what
    ``_plant`` returns.
    """
    planted = _plant(tmp_path_factory.mktemp("leftover"))
    yield planted
    _unplant(planted)


def _setup(tmp_path, config_path, index=0):
    global_config, experiment = ConfigurationManager().load_full_config(
        str(config_path)
    )
    test = experiment.tests[index]
    event_manager = EventManager()
    host = CaseHost()
    host.logger = logging.getLogger("iut-role-and-readiness-test")
    host.test_name = test.name
    host.test_config = test
    host.services = test.services
    host.global_config = global_config
    host.event_manager = event_manager
    host.emitter_registry = EmitterRegistry(event_manager)
    host.plugin_manager = PluginManager(
        plugin_directories=None,
        event_manager=event_manager,
        global_config=global_config,
    )
    host.service_managers = []
    host.environment_plugin_manager = []
    host.execution_environment_plugins = []
    host.test_experiment_dir = str(tmp_path / "experiment")
    host.setup_services()
    return {manager.service_name: manager for manager in host.service_managers}


def build_pair(tmp_path, server="picoquic", client="picoquic", server_extra=""):
    """Return the managers of an IUT server and an IUT client, by name.

    ``server_extra`` is YAML text placed under the server's service, indented
    by eight spaces.
    """
    config = tmp_path / "pair.yaml"
    config.write_text(
        PAIR.format(
            output_dir=tmp_path / "outputs",
            server=server,
            client=client,
            server_extra=server_extra,
        )
    )
    return _setup(tmp_path, config)


def build_example(tmp_path, relative_path, index=0):
    """Return the managers of a shipped example's test, by name."""
    pytest.importorskip("panther.plugins.services.testers.panther_ivy.panther_ivy")
    return _setup(tmp_path, EXAMPLES / relative_path, index)


def rebuild(manager, **updates):
    """Construct the manager's class again from its config with ``updates`` applied.

    It passes service_config_to_test, service_type, protocol,
    implementation_name and a fresh event_manager. The plugin factory also
    passes emitter_registry, global_config and test_case, which this leaves
    out.
    """
    config = manager.service_config_to_test.model_copy(update=updates)
    return type(manager)(
        service_config_to_test=config,
        service_type=manager.service_type,
        protocol=config.protocol,
        implementation_name=manager.implementation_name,
        event_manager=EventManager(),
    )


def coordination_waits(tmp_path, managers, **settings):
    """Prepare a real compose environment for the managers; return each one's waits.

    The environment's public prepare() injects the coordination waits into each
    service's post-compile commands. ``settings`` are fields of the
    environment's configuration.
    """
    event_manager = EventManager()
    environment = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(**settings),
        output_dir=str(tmp_path / "environment"),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=event_manager,
    )
    environment.services_managers = list(managers.values())
    environment.initialize(None, tmp_path / "environment", event_manager, None)
    environment.prepare()
    return {
        name: "\n".join(
            str(command) for command in manager.run_cmd["post_compile_cmds"]
        )
        for name, manager in managers.items()
    }


def report_a_leftover_after_a_purge(work_dir):
    """Purge and re-import panther's modules, plant leftovers, reset, build a pair.

    Run it in a child Python only: the purge replaces this process's panther
    modules and its logging set-up for good. It plants a leftover trio of the
    file's own classes and one of the re-imported classes, runs the reset a
    test runs before and after it, builds and prepares a pair in between, and
    prints each leftover that was consulted or kept and any precondition that
    failed (the purge, the plant).

    Args:
        work_dir: The directory for the leftovers' homes and the pair's files.

    Returns:
        0 when the classes were re-imported, both trios were planted and no
        leftover was consulted or kept; ``CHILD_FAILED`` otherwise.
    """
    work = Path(work_dir)
    own = _trio(PluginManager)
    for name in [name for name in sys.modules if name.startswith("panther")]:
        del sys.modules[name]
    module = importlib.import_module(PLUGIN_MANAGER_MODULE)
    reimported = _trio(module.PluginManager)
    problems = [
        f"{current.__name__} is the file's own class after the purge"
        for current, known in zip(reimported, own)
        if current is known
    ]
    planted = _plant(work / "leftover")
    if [classes for classes, _, _ in planted] != [own, reimported]:
        problems.append("the plant did not plant both trios")
    for classes, leftovers, _ in planted:
        for singleton_class, leftover in zip(classes, leftovers):
            if singleton_class.get_instance() is not leftover:
                problems.append(
                    f"{_trio_label(classes)} {singleton_class.__name__} was not "
                    "planted"
                )

    around = singletons_reset_around()
    next(around)
    coordination_waits(work, build_pair(work))
    problems += _leftovers_consulted_or_kept(planted)
    for _ in around:
        pass

    for problem in problems:
        print(problem)
    return CHILD_FAILED if problems else 0


class TestALeftoverSingleton:
    """A PluginManager, DockerBuilder or EventManager left behind is not used."""

    def test_building_and_preparing_a_pair_never_consults_or_keeps_it(
        self, tmp_path, leftovers
    ):
        coordination_waits(tmp_path, build_pair(tmp_path))

        assert _leftovers_consulted_or_kept(leftovers) == []


def test_the_reset_after_a_test_leaves_no_leftover(tmp_path):
    around = singletons_reset_around()
    next(around)
    planted = _plant(tmp_path)

    with pytest.raises(StopIteration):
        next(around)

    assert _leftovers_consulted_or_kept(planted) == []


def _names_fresh_singletons(node):
    """Say whether a node binds the name fresh_singletons or passes it as name=.

    pytest keys a fixture by its name, so a function or class of that name, an
    assignment to the name and an import under it each bind it at module level,
    and a call given that name as a literal name= (a decorator or
    pytest.fixture called directly) may register it. Any such call is counted,
    whether or not it registers anything (MagicMock(name=...) registers
    nothing), so that the pin fails loudly on it. Inside a function the forms
    bind only a local name, unless the function declares the name global, and
    inside a class only a class attribute (a fixture there serves the tests of
    that class and its subclasses); they are counted too, for the same reason.

    Args:
        node: A node of the module's syntax tree.

    Returns:
        True when the node binds the name or is a call given it as name=.
    """
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name == "fresh_singletons"
    if isinstance(node, ast.Call):
        return any(
            keyword.arg == "name"
            and isinstance(keyword.value, ast.Constant)
            and keyword.value.value == "fresh_singletons"
            for keyword in node.keywords
        )
    if isinstance(node, ast.Name):
        return isinstance(node.ctx, ast.Store) and node.id == "fresh_singletons"
    if isinstance(node, ast.alias):
        # import a.b binds a, so a dotted name is read by its first part.
        return (node.asname or node.name.partition(".")[0]) == "fresh_singletons"
    return False


def _is_autouse_function_scope_fixture(decorator):
    """Say whether a decorator is pytest.fixture with autouse on, at function scope.

    Args:
        decorator: A decorator of the module's syntax tree.

    Returns:
        True for ``pytest.fixture(autouse=True)``, with or without
        ``scope="function"``, and no other argument.
    """
    if not isinstance(decorator, ast.Call) or decorator.args:
        return False
    if ast.unparse(decorator.func) != "pytest.fixture":
        return False
    keywords = {keyword.arg: keyword.value for keyword in decorator.keywords}
    autouse = keywords.pop("autouse", None)
    scope = keywords.pop("scope", None)
    return (
        not keywords
        and isinstance(autouse, ast.Constant)
        and autouse.value is True
        and (
            scope is None
            or isinstance(scope, ast.Constant)
            and scope.value == "function"
        )
    )


def _fixture_origin(definition):
    """Name where a fixture definition's function was written.

    Args:
        definition: A fixture definition from pytest's record of a test.

    Returns:
        The function's module, qualified name and first line, the line of its
        first decorator when it has one. The file is left out: a bytecode cache
        keeps the path the file was compiled at, which a moved checkout changes.
    """
    function = definition.func
    return (
        function.__module__,
        function.__qualname__,
        function.__code__.co_firstlineno,
    )


def test_every_test_runs_the_reset_before_and_after_it(request):
    # The test above drives the generator by hand; this pins that the autouse
    # fixture is that generator, so it cannot keep the reset before a test and
    # drop the one after it. A second registration of the name may replace the
    # fixture (pytest uses the last one it finds, in dir() order, not source
    # order), so the module must name it once, as the module-level function
    # fresh_singletons. Two reads pin that. The first is the source, in the
    # forms _names_fresh_singletons lists: it fails on a second function of
    # that name and on a form nested in a function or a class, and it checks
    # the decorator and the body. The second is pytest's own record, kept on
    # each test item (a private attribute; no public API exposes it): every
    # test of this module run in the same session as this one must resolve
    # exactly one definition of that name, the function the source read found,
    # matched by its module, qualified name and first line. A definition
    # from a conftest or a plugin, and one a test class or a parametrization
    # of the name gives some tests, fail that read, and so does a function
    # made by exec() or given the copied name at another line; a replacement
    # that carries this module, that name and that first line passes it. A
    # test the session leaves out (with -k, say) is not read, and does not
    # run. The fixture must be autouse at the default function scope; a
    # docstring is not part of its body.
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    registrations = [node for node in ast.walk(tree) if _names_fresh_singletons(node)]
    assert len(registrations) == 1, [ast.unparse(node) for node in registrations]
    [fixture] = registrations
    assert isinstance(fixture, ast.FunctionDef)
    assert fixture in tree.body
    assert fixture.name == "fresh_singletons"
    decorators = [ast.unparse(decorator) for decorator in fixture.decorator_list]
    assert len(decorators) == 1, decorators
    [decorator] = fixture.decorator_list
    assert _is_autouse_function_scope_fixture(decorator), ast.unparse(decorator)
    body = fixture.body
    if ast.get_docstring(fixture) is not None:
        body = body[1:]

    assert [ast.unparse(statement) for statement in body] == [
        "yield from singletons_reset_around()"
    ]
    expected = [(__name__, "fresh_singletons", decorator.lineno)]
    served = {
        item.nodeid: [
            _fixture_origin(definition)
            for definition in item._fixtureinfo.name2fixturedefs.get(
                "fresh_singletons", ()
            )
        ]
        for item in request.session.items
        if getattr(item, "module", None) is request.module
    }
    assert request.node.nodeid in served
    assert {
        nodeid: origins for nodeid, origins in served.items() if origins != expected
    } == {}, expected


def test_the_plant_leaves_no_environment_change(monkeypatch, tmp_path):
    # Each variable starts in a known state: absent and an outer value in turn.
    expected = {
        name: None if index % 2 == 0 else "outer"
        for index, (name, _) in enumerate(DOCKER_BUILDER_ENVIRONMENT)
    }
    for name, value in expected.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    _unplant(_plant(tmp_path))

    # Read into a name, so that a failure does not print the whole environment.
    left = {name: os.environ.get(name) for name in expected}
    assert left == expected


def test_the_restored_variables_are_the_ones_a_builder_writes(tmp_path):
    builder_class = _trio(PluginManager)[1]
    environ_class = type(os.environ)
    write = environ_class.__setitem__
    written = []
    this_thread = threading.get_ident()

    def record(environ, name, value):
        # The patch is on the class, so every thread's write passes through it;
        # only this test's thread's writes are recorded.
        if threading.get_ident() == this_thread:
            written.append(name)
        write(environ, name, value)

    # Every write made on this thread is recorded, whatever its value, so a
    # variable already holding the value the builder writes (one an earlier
    # builder left, say) is still seen. A write the builder made from a thread
    # of its own would not be recorded; the fixtures still restore a listed
    # variable whichever thread writes it, but nothing would restore one
    # outside DOCKER_BUILDER_ENVIRONMENT. The builder's first initialization
    # starts no thread. The builder is built with no config and with a
    # non-empty DOCKER_HOST, as every builder in this file is, so it does not
    # write DOCKER_HOST.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(tmp_path / "home"))
        patch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)
        record_builder_environment(patch)
        patch.setattr(environ_class, "__setitem__", record)
        builder_class.reset_singleton()
        builder_class()
        names = sorted(set(written))

    assert names == sorted(name for name, _ in DOCKER_BUILDER_ENVIRONMENT)


def test_a_leftover_after_a_purge_is_neither_consulted_nor_kept(tmp_path):
    # The purge and re-import run in a child Python, so this worker's modules
    # and logging never change; the child loads this file by its path.
    result = subprocess.run(
        [sys.executable, "-c", CHILD_CODE, __file__, str(tmp_path)],
        cwd=REPO_ROOT,
        env={
            **os.environ,
            "PYTHONPATH": str(REPO_ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    tagged = [
        line.removeprefix(CHILD_PANTHER_FILE_TAG)
        for line in result.stdout.splitlines()
        if line.startswith(CHILD_PANTHER_FILE_TAG)
    ]
    assert len(tagged) == 1, result.stdout
    child_panther = Path(tagged[0])
    assert child_panther.is_absolute(), tagged[0]
    # The child must have checked the panther package this worker tests.
    worker_panther = Path(panther.__file__).resolve().parent
    assert child_panther.resolve().parent == worker_panther


@pytest.mark.parametrize("server", IUTS)
def test_an_iut_server_reads_as_a_server(tmp_path, server):
    manager = build_pair(tmp_path, server=server)[f"{server}_server"]

    assert manager.role == "server"
    assert manager.is_server()
    assert not manager.is_client()


@pytest.mark.parametrize("server", IUTS)
def test_an_iut_server_carries_role_server_in_its_environment(tmp_path, server):
    manager = build_pair(tmp_path, server=server)[f"{server}_server"]

    assert manager.environments["ROLE"] == "server"
    assert manager.environments["IS_CLIENT"] == "0"


@pytest.mark.parametrize("client", IUTS)
def test_an_iut_client_reads_as_a_client(tmp_path, client):
    manager = build_pair(tmp_path, client=client)[f"{client}_client"]

    assert manager.role == "client"
    assert manager.is_client()
    assert not manager.is_server()


@pytest.mark.parametrize("client", IUTS)
def test_an_iut_client_carries_role_client_in_its_environment(tmp_path, client):
    manager = build_pair(tmp_path, client=client)[f"{client}_client"]

    assert manager.environments["ROLE"] == "client"
    assert manager.environments["IS_CLIENT"] == "1"


@pytest.mark.parametrize("server", IUTS)
def test_a_pair_without_a_tester_has_no_ivy_wait(tmp_path, server):
    # Only a tester's compile step writes the Ivy marker, so a pair without a
    # tester would wait for a marker nobody writes. The client still waits for
    # its server, and the server has no coordination command at all. Both keep
    # the volume through which the server's marker reaches the client.
    managers = build_pair(tmp_path, server=server)
    waits = coordination_waits(tmp_path, managers)

    assert "coordination" not in waits[f"{server}_server"]
    assert SERVER_READY in waits["picoquic_client"]
    assert IVY_READY not in waits["picoquic_client"]
    assert IVY_COMPLETE not in waits["picoquic_client"]
    for manager in managers.values():
        assert "coordination:/app/coordination" in manager.volumes


def test_an_iut_client_waits_for_the_ivy_compilation_of_its_tester(tmp_path):
    managers = build_example(tmp_path, "base/experiment_config_example_minimal.yaml")
    waits = coordination_waits(tmp_path, managers)

    client = waits["picoquic_client"]
    assert IVY_READY in client
    assert client.index(IVY_READY) < client.index(SERVER_READY)
    assert IVY_COMPLETE not in client
    assert IVY_READY not in waits["ivy_server"]
    assert f"{IVY_COMPLETE}ivy_server" in waits["ivy_server"]
    # The marker reaches the client only through the volume
    for manager in managers.values():
        assert "coordination:/app/coordination" in manager.volumes


def test_an_iut_server_waits_for_the_ivy_compilation_of_its_tester(tmp_path):
    managers = build_example(
        tmp_path, "protocols/quic/experiment_config_quic_quant.yaml"
    )
    # The IUT comes first: its wait depends on a tester listed after it.
    assert list(managers) == ["quant_server", "ivy_client"]
    waits = coordination_waits(tmp_path, managers)

    server = waits["quant_server"]
    assert IVY_READY in server
    assert server.index(IVY_READY) < server.index(f"{IVY_COMPLETE}quant_server")
    assert SERVER_READY not in server
    assert IVY_READY not in waits["ivy_client"]


@pytest.mark.parametrize("client", IUTS)
def test_an_iut_client_waits_for_the_server_marker(tmp_path, client):
    waits = coordination_waits(tmp_path, build_pair(tmp_path, client=client))

    assert f"ls {SERVER_READY}picoquic_server " in waits[f"{client}_client"]
    assert SERVER_READY not in waits["picoquic_server"]


def run_waits(tmp_path, waits, *markers):
    """Run one service's waits under bash, in a folder that stands for /app.

    Args:
        tmp_path: The test's folder.
        waits: The service's waits.
        markers: The markers that are there before the waits start.

    Returns:
        The exit status and the number of seconds that the waits slept.
    """
    app = tmp_path / "app"
    for folder in ("coordination", "logs", "bin"):
        (app / folder).mkdir(parents=True, exist_ok=True)
    for marker in markers:
        (app / "coordination" / marker).touch()
    slept = app / "slept"
    slept.write_text("")
    sleep = app / "bin" / "sleep"
    sleep.write_text(f"#!/bin/sh\necho $1 >> '{slept}'\n")
    sleep.chmod(0o755)
    ended = subprocess.run(
        ["bash", "-c", waits.replace("/app/", f"{app}/")],
        env={"PATH": f"{app / 'bin'}:{os.defpath}"},
        # bash reads ~/.bashrc when its stdin is a socket
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert ended.stderr == ""
    return ended.returncode, slept.read_text().count("1\n")


def test_a_client_waits_for_the_server_it_targets_and_for_no_other(tmp_path):
    """Another server's marker does not start it, even under a longer name."""
    managers = build_pair(tmp_path)
    server = managers["picoquic_server"]
    for name in ("other", "picoquic_server_2"):
        managers[name] = rebuild(server)
        managers[name].service_name = name
    client = coordination_waits(tmp_path, managers)["picoquic_client"]
    others = ["server_ready_other", "server_ready_picoquic_server_2"]

    assert run_waits(tmp_path, client, *others) == (1, 300)
    assert run_waits(tmp_path, client, "server_ready_picoquic_server") == (0, 0)


@pytest.mark.parametrize("target", ["elsewhere", "peer"])
def test_a_client_whose_target_is_no_server_waits_for_any_server(tmp_path, target):
    """Its target writes no marker, so the wait for that one could not end."""
    managers = build_pair(tmp_path)
    server, client = managers["picoquic_server"], managers["picoquic_client"]
    managers["peer"] = rebuild(server)
    managers["peer"].service_name = managers["peer"].role = "peer"
    client.service_config_to_test.protocol.target = target

    waits = coordination_waits(tmp_path, managers)["picoquic_client"]

    assert f"ls {SERVER_READY}* " in waits
    assert run_waits(tmp_path, waits, "server_ready_picoquic_server") == (0, 0)


@pytest.mark.parametrize(
    "settings, seconds",
    [({}, 300), ({"ivy_compile_wait_seconds": 7}, 7)],
    ids=["default", "set"],
)
def test_the_wait_for_the_ivy_compilation_ends_at_the_configured_limit(
    tmp_path, settings, seconds
):
    """The wait of a client for its server keeps its own limit."""
    managers = build_pair(tmp_path)
    server = managers["picoquic_server"]
    server.is_tester = lambda: True

    waits = coordination_waits(tmp_path, managers, **settings)["picoquic_client"]

    assert run_waits(tmp_path, waits) == (1, seconds)
    assert run_waits(tmp_path, waits, "server_ivy_ready") == (1, 300)
    assert run_waits(tmp_path, waits, "server_ready_picoquic_server") == (0, 0)


def test_the_limit_of_the_wait_is_read_from_the_tests_file(tmp_path):
    """It is a key of the test's network environment, and 0 is refused."""
    config = tmp_path / "pair.yaml"
    text = PAIR.format(
        output_dir=tmp_path / "outputs",
        server="picoquic",
        client="picoquic",
        server_extra="",
    )
    key = "type: docker_compose\n      ivy_compile_wait_seconds: "

    config.write_text(text.replace("type: docker_compose", f"{key}900"))
    _, experiment = ConfigurationManager().load_full_config(str(config))
    environment = experiment.tests[0].network_environment
    assert environment.ivy_compile_wait_seconds == 900

    with pytest.raises(ValueError, match="greater than or equal to 1"):
        DockerComposeConfig(ivy_compile_wait_seconds=0)


@pytest.mark.parametrize(
    ("server", "binary"),
    [("quant", "server"), ("quic_go", "server"), ("lsquic", "http_server")],
)
def test_an_iut_server_names_its_server_binary(tmp_path, server, binary):
    manager = build_pair(tmp_path, server=server)[f"{server}_server"]

    assert manager._get_binary_name() == binary


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (ProtocolRole.SERVER, "server"),
        ("SERVER", "server"),
        ("Client", "client"),
        (None, "client"),
    ],
)
def test_the_role_reads_as_a_lowercase_str(tmp_path, configured, expected):
    manager = build_pair(tmp_path, server="quant")["quant_server"]

    manager.role = configured

    assert type(manager.role) is str
    assert manager.role == expected
    assert manager.is_server() is (expected == "server")
    assert manager.is_client() is (expected == "client")


# quant, aioquic, quiche and quinn carry the IUT mixin without its standard
# initialization, and picoquic calls it.
# A loaded config cannot carry role None: a null or empty role is refused, and
# a missing role is filled as "server" by the config builder. This pins the
# defensive path for a manager built by model_copy or by hand.
@pytest.mark.parametrize("server", ["quant", "picoquic", "aioquic", "quiche", "quinn"])
def test_a_role_of_none_gives_no_role_variables_and_reads_as_a_client(tmp_path, server):
    built = build_pair(tmp_path, server=server)[f"{server}_server"]
    protocol = built.service_config_to_test.protocol.model_copy(update={"role": None})

    manager = rebuild(built, protocol=protocol)

    assert "ROLE" not in manager.environments
    assert "IS_CLIENT" not in manager.environments
    assert manager.role == "client"
    assert manager.is_client()
    assert not manager.is_server()


def test_a_service_without_an_implementation_config_still_gets_role_and_is_client(
    tmp_path,
):
    built = build_pair(tmp_path, server="quant")["quant_server"]

    manager = rebuild(built, implementation=None)

    assert manager.environments == {"ROLE": "server", "IS_CLIENT": "0"}


def test_a_service_without_a_version_config_still_gets_role_and_is_client(
    tmp_path,
):
    built = build_pair(tmp_path, server="quant")["quant_server"]
    implementation = built.service_config_to_test.implementation.model_copy(
        update={"version_config": None}
    )

    manager = rebuild(built, implementation=implementation)

    assert manager.environments == {"ROLE": "server", "IS_CLIENT": "0"}


def test_an_iut_servers_yaml_environment_reaches_its_environment(tmp_path):
    managers = build_pair(
        tmp_path,
        server_extra='        environment:\n          PROBE_KEY: "probe"',
    )

    server = managers["picoquic_server"]
    assert server.service_config_to_test.environment == {"PROBE_KEY": "probe"}
    assert server.environments["PROBE_KEY"] == "probe"
    assert server.environments["ROLE"] == "server"
    assert "PROBE_KEY" not in managers["picoquic_client"].environments


def test_a_service_without_an_implementation_config_gets_its_yaml_environment(
    tmp_path,
):
    built = build_pair(tmp_path, server="quant")["quant_server"]

    manager = rebuild(built, implementation=None, environment={"PROBE_KEY": "probe"})

    assert manager.environments == {
        "PROBE_KEY": "probe",
        "ROLE": "server",
        "IS_CLIENT": "0",
    }


def test_the_quant_example_server_writes_the_marker_its_ivy_client_waits_for(
    tmp_path,
):
    managers = build_example(
        tmp_path, "protocols/quic/experiment_config_quic_quant.yaml"
    )
    waits = coordination_waits(tmp_path, managers)

    assert managers["quant_server"].environments["ROLE"] == "server"
    assert SERVER_READY not in waits["quant_server"]
    assert IVY_READY in waits["quant_server"]
    assert managers["ivy_client"].environments["ROLE"] == "client"
    assert SERVER_READY in waits["ivy_client"]


def test_the_lsquic_example_server_writes_the_marker_its_ivy_client_waits_for(
    tmp_path,
):
    managers = build_example(
        tmp_path, "protocols/quic/experiment_config_quic_lsquic.yaml"
    )
    waits = coordination_waits(tmp_path, managers)

    assert managers["lsquic_server"].environments["ROLE"] == "server"
    assert SERVER_READY not in waits["lsquic_server"]
    assert SERVER_READY in waits["ivy_client"]


def test_an_ivy_server_keeps_role_server(tmp_path):
    # The Ivy tester sets its own ROLE: this guards a value the IUT role
    # change must not move.
    managers = build_example(tmp_path, "base/experiment_config_example_minimal.yaml")

    assert managers["ivy_server"].environments["ROLE"] == "server"


def test_the_minimal_example_picoquic_client_carries_role_client(tmp_path):
    managers = build_example(tmp_path, "base/experiment_config_example_minimal.yaml")

    assert managers["picoquic_client"].environments["ROLE"] == "client"


def test_the_bgp_frr_run_command_and_ivy_tester_keep_their_roles(tmp_path):
    # frr's run command and the Ivy tester set ROLE themselves: this guards
    # values the IUT role change must not move.
    managers = build_example(tmp_path, "protocols/bgp/experiment_config_bgp.yaml")

    assert managers["frr_server"].generate_run_command()["environment"]["ROLE"] == (
        "server"
    )
    assert managers["ivy_tester"].environments["ROLE"] == "client"


def test_the_bgp_frr_service_carries_role_server_in_its_environment(tmp_path):
    managers = build_example(tmp_path, "protocols/bgp/experiment_config_bgp.yaml")

    assert managers["frr_server"].environments["ROLE"] == "server"


def test_the_mvfst_example_ivy_client_keeps_the_alpn_its_config_sets(tmp_path):
    # The example sets TEST_ALPN "hq"; the Ivy version config's own value,
    # "hq-interop", must not win over it.
    managers = build_example(
        tmp_path, "protocols/quic/experiment_config_quic_mvfst.yaml"
    )

    assert managers["ivy_client"].environments["TEST_ALPN"] == "hq"


def test_an_ivy_testers_yaml_environment_keeps_its_values_and_feeds_rootpath(
    tmp_path,
):
    # The tester's YAML already beats IS_CLIENT and its path defaults; its
    # SOURCE_DIR now also feeds the computed ROOTPATH.
    built = build_example(tmp_path, "base/experiment_config_example_minimal.yaml")[
        "ivy_server"
    ]

    manager = rebuild(
        built,
        environment={"IS_CLIENT": "1", "PROOTPATH": "/p", "SOURCE_DIR": "/srv"},
    )

    assert manager.environments["IS_CLIENT"] == "1"
    assert manager.environments["PROOTPATH"] == "/p"
    assert manager.environments["SOURCE_DIR"] == "/srv"
    assert manager.environments["ROOTPATH"] == "/srv"
    assert manager.environments["ROLE"] == "server"


def test_an_ivy_tester_is_warned_only_for_the_yaml_role_it_replaces(tmp_path):
    built = build_example(tmp_path, "base/experiment_config_example_minimal.yaml")[
        "ivy_server"
    ]
    logger = LoggerFactory.get_logger(
        f"{type(built).__module__}.{type(built).__name__}"
    )
    level = logger.level
    logger.setLevel(logging.DEBUG)
    collector = _RecordCollector()
    logger.addHandler(collector)
    try:
        rebuild(
            built,
            environment={"ROLE": "client", "IS_CLIENT": "1", "PROOTPATH": "/p"},
        )
    finally:
        logger.removeHandler(collector)
        logger.setLevel(level)

    warnings = [message for name, message in collector.records if name == "WARNING"]
    assert len(warnings) == 1
    assert "ROLE" in warnings[0]
    assert "IS_CLIENT" not in warnings[0]
    assert "PROOTPATH" not in warnings[0]
    # The capture works: the build logged its lines at DEBUG.
    assert any(name == "DEBUG" for name, _ in collector.records)


class ManagerWithoutPrepare:
    """A stand-in service manager with a service name and no prepare()."""

    service_name = "stand_in_server"


def test_preparing_a_stand_in_manager_without_prepare_names_the_service_and_class():
    host = CaseHost()
    host.logger = logging.getLogger("iut-role-and-readiness-test")
    host.emitter_registry = None
    host.plugin_manager = None
    host.service_managers = [ManagerWithoutPrepare()]

    with pytest.raises(PluginValidationError) as raised:
        host.prepare_services()

    assert "stand_in_server" in str(raised.value)
    assert "ManagerWithoutPrepare" in str(raised.value)


@pytest.mark.parametrize("server", ["aioquic", "quiche", "quinn"])
def test_an_iut_manager_with_both_mixins_has_a_prepare(tmp_path, server):
    # prepare() builds or finds the service's image; preparing a service whose
    # manager lacks it is refused, and a prepare of the manager's own would
    # build no image. The mixin is taken from the manager's class order, as a
    # test that purged panther's modules leaves a re-imported mixin class.
    manager = build_pair(tmp_path, server=server)[f"{server}_server"]
    [docker_mixin] = [
        cls
        for cls in type(manager).__mro__
        if cls.__module__ == DOCKER_MIXIN_MODULE
        and cls.__name__ == "ServiceManagerDockerMixin"
    ]

    assert type(manager).prepare is docker_mixin.prepare
