"""The subplugins ``create plugin`` writes import, and their classes can be built.

``panther create plugin --with-subplugins``, ``--template advanced`` and
``panther create subplugin`` render the subplugin templates under
``panther/tools/plugins/<type>s/tutorials/template/<subplugin>/``. Each
rendered subplugin package must import, its class must subclass the interface
its kind of plugin implements, and calling the class with its arguments (for
a service or an environment, those of PANTHER's plugin factory) must give an
object that holds them. A method that the interface leaves abstract, and that
the plugin's author still has to write, raises an error that names it, and a
generated tester's own checks never pass.

The rendered files are also checked as text: class names without underscores,
no unused import, lines of at most 88 columns and a final newline.

The tests write each plugin under ``tmp_path``, which is also the working
folder, and import its subplugin package from there. They never import the
plugin's own ``<name>.py``, which registers a plugin class, and they drop every
generated module from ``sys.modules`` afterwards.
"""

import ast
import importlib
import inspect
import sys

import pytest

from panther.config.core.models import (
    ExecutionEnvironmentConfig,
    GlobalConfig,
    ImplementationConfig,
    NetworkEnvironmentConfig,
    ProtocolConfig,
    ServiceConfig,
)
from panther.core.events.service.events import ServiceStartedEvent
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment import (
    execution_environment_interface,
)
from panther.plugins.environments.network_environment import (
    network_environment_interface,
)
from panther.plugins.protocols.protocol_interface import IProtocolManager
from panther.plugins.services.iut.implementation_interface import IImplementationManager
from panther.plugins.services.testers.tester_interface import ITesterManager
from panther.tools.plugins import plugin_creator

#: (plugin type, kind, subplugin, the interface its class implements)
SUBPLUGIN_CASES = [
    ("service", "iut", "iut", IImplementationManager),
    ("service", "iut", "tester", ITesterManager),
    (
        "environment",
        "network_environment",
        "network_environment",
        network_environment_interface.INetworkEnvironment,
    ),
    (
        "environment",
        "network_environment",
        "execution_environment",
        execution_environment_interface.IExecutionEnvironment,
    ),
    ("protocol", "client_server", "client", IProtocolManager),
    ("protocol", "client_server", "server", IProtocolManager),
    ("protocol", "client_server", "peer_to_peer", IProtocolManager),
]

SERVICE_CASES = SUBPLUGIN_CASES[:2]
ENVIRONMENT_CASES = SUBPLUGIN_CASES[2:4]
PROTOCOL_CASES = SUBPLUGIN_CASES[4:]

#: The plugin name ``panther create plugin --help`` gives as its example.
EXAMPLE_NAME = "my_quic_impl"


def _cases(cases):
    """Parametrize a test over ``cases``, named after their subplugin."""
    return pytest.mark.parametrize(
        ("plugin_type", "kind", "subplugin_type", "interface"),
        cases,
        ids=[case[2] for case in cases],
    )


@pytest.fixture
def generated_name():
    """Give a plugin name, and forget every module imported under it."""
    holder = {}
    yield holder
    name = holder.get("name")
    if name:
        for module_name in list(sys.modules):
            if module_name == name or module_name.startswith(name + "."):
                del sys.modules[module_name]


@pytest.fixture
def create_plugin(tmp_path, monkeypatch):
    """Create a plugin with every subplugin of its type under ``tmp_path``."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)

    def create(plugin_type, kind, name):
        created = plugin_creator.create_plugin(
            plugin_type,
            name,
            in_development_mode=True,
            create_subplugins=True,
            output_dir=str(tmp_path),
            kind=kind,
        )
        assert created is True
        return tmp_path / name

    return create


@pytest.fixture
def subplugin_class(tmp_path, monkeypatch, generated_name, create_plugin):
    """Create a plugin, import one of its subplugins and return its class."""

    def load(plugin_type, kind, subplugin_type):
        name = f"generated_{subplugin_type}"
        generated_name["name"] = name
        create_plugin(plugin_type, kind, name)

        monkeypatch.syspath_prepend(str(tmp_path))
        package = importlib.import_module(f"{name}.{subplugin_type}")
        importlib.import_module(f"{name}.{subplugin_type}.config_schema")

        prefix = f"{name}.{subplugin_type}."
        classes = [
            member
            for _, member in inspect.getmembers(package, inspect.isclass)
            if member.__module__.startswith(prefix)
        ]
        assert len(classes) == 1, classes
        return classes[0]

    return load


def _service_arguments(subplugin_type):
    """Return the keyword arguments the plugin factory gives a service manager."""
    service_type = {"iut": "iut", "tester": "testers"}[subplugin_type]
    protocol = ProtocolConfig(name="quic", version="rfc9000", role="server")
    return {
        "service_config_to_test": ServiceConfig(
            name="my_service",
            implementation=ImplementationConfig(name="my_impl", type=service_type),
            protocol=protocol,
        ),
        "service_type": service_type,
        "protocol": protocol,
        "implementation_name": "my_impl",
        "event_manager": EventManager(),
        "emitter_registry": object(),
        "global_config": GlobalConfig(),
        "test_case": object(),
    }


def _an_event():
    return ServiceStartedEvent(service_id="a_service", service_name="a_service")


@_cases(SUBPLUGIN_CASES)
def test_generated_subplugin_imports_its_interface(
    subplugin_class, plugin_type, kind, subplugin_type, interface
):
    """A generated subplugin imports, and its class subclasses the interface."""
    assert issubclass(subplugin_class(plugin_type, kind, subplugin_type), interface)


@_cases(SERVICE_CASES)
def test_a_generated_service_holds_the_arguments_it_is_built_with(
    subplugin_class, plugin_type, kind, subplugin_type, interface
):
    """The class takes what the plugin factory gives a service manager."""
    given = _service_arguments(subplugin_type)

    manager = subplugin_class(plugin_type, kind, subplugin_type)(**given)

    assert manager.service_name == "my_service"
    assert manager.service_protocol is given.pop("protocol")
    for name, value in given.items():
        assert getattr(manager, name) is value, name
    assert manager.is_tester() is (subplugin_type == "tester")
    assert manager.name == f"generated_{subplugin_type}_{subplugin_type}"
    assert manager.handle_event(_an_event()) is None


def test_a_generated_tester_names_each_result_method_still_to_write(subplugin_class):
    """The interface's result methods raise; the collected outputs are kept."""
    # No event manager: with one, the interface's run_tests stops at a call of
    # emit_event, a method its event emitter does not have.
    given = {**_service_arguments("tester"), "event_manager": None}
    tester = subplugin_class("service", "iut", "tester")(**given)
    outputs = {"trace": {"strace": "/logs/trace.out"}}

    tester.set_collected_outputs(outputs)

    assert tester.collected_outputs == outputs
    with pytest.raises(NotImplementedError, match="analyze_outputs"):
        tester.analyze_outputs()
    with pytest.raises(NotImplementedError, match="get_test_results"):
        tester.get_test_results()
    # The interface's own run_tests, which a tester without an override runs
    with pytest.raises(NotImplementedError, match="_do_run_tests"):
        ITesterManager.run_tests(tester)


def test_a_generated_testers_own_checks_do_not_pass(subplugin_class):
    """The template's own run_tests records its unwritten checks as failed."""
    tester = subplugin_class("service", "iut", "tester")(**_service_arguments("tester"))
    tester.setup({"target": "my_service"})

    assert tester.run_tests() is False

    results = {case["name"]: case for case in tester.get_results()}
    assert sorted(results) == ["basic_functionality", "connectivity_test"]
    assert [case["passed"] for case in results.values()] == [False, False]
    assert "_test_connectivity" in results["connectivity_test"]["error"]
    assert "_test_basic_functionality" in results["basic_functionality"]["error"]


@_cases(ENVIRONMENT_CASES)
def test_a_generated_environment_holds_the_arguments_it_is_built_with(
    tmp_path, subplugin_class, plugin_type, kind, subplugin_type, interface
):
    """The class takes every keyword the plugin factory gives an environment."""
    config = {
        "network_environment": NetworkEnvironmentConfig,
        "execution_environment": ExecutionEnvironmentConfig,
    }[subplugin_type](type="my_env")
    given = {
        "env_config_to_test": config,
        "output_dir": str(tmp_path / "out"),
        "env_type": subplugin_type,
        "env_sub_type": "my_env",
        "event_manager": EventManager(),
        "target_platform": "linux/arm64",
    }

    environment = subplugin_class(plugin_type, kind, subplugin_type)(**given)

    for name, value in given.items():
        assert getattr(environment, name) is value, name
    assert environment.is_network_environment() is (
        subplugin_type == "network_environment"
    )
    assert environment.handle_event(_an_event()) is None


@_cases(ENVIRONMENT_CASES)
def test_a_generated_environment_names_each_method_still_to_write(
    tmp_path, subplugin_class, plugin_type, kind, subplugin_type, interface
):
    """Each abstract method takes its interface's arguments, then raises."""
    environment = subplugin_class(plugin_type, kind, subplugin_type)(
        None, str(tmp_path / "out"), subplugin_type, "my_env", EventManager()
    )
    to_write = sorted(interface.__abstractmethods__ - {"handle_event"})

    for method in to_write:
        parameters = inspect.signature(getattr(interface, method)).parameters
        arguments = {name: None for name in parameters if name != "self"}
        with pytest.raises(NotImplementedError, match=rf"\b{method}\b"):
            getattr(environment, method)(**arguments)


@_cases(PROTOCOL_CASES)
def test_a_generated_protocol_needs_no_configuration_file(
    subplugin_class, plugin_type, kind, subplugin_type, interface
):
    """The service type defaults to the plugin's name, and no file is read."""
    protocol_class = subplugin_class(plugin_type, kind, subplugin_type)
    name = f"generated_{subplugin_type}"

    default = protocol_class()
    named = protocol_class(service_type="quic")

    folder = "panther/plugins/protocols"
    assert default.service_config_to_test_path == f"{folder}/{name}/"
    assert named.service_config_to_test_path == f"{folder}/quic/"
    assert default.service_config_to_test == {}
    assert default.handle_event(_an_event()) is None
    # The interface's method is enough
    assert "handle_event" not in vars(protocol_class)


def _subplugin_files(plugin_dir, plugin_type):
    """Return the Python files of a plugin's subplugin folders."""
    folders = plugin_creator.PLUGIN_HIERARCHY[f"{plugin_type}s"]
    files = [path for folder in folders for path in (plugin_dir / folder).glob("*.py")]
    assert len(files) == 3 * len(folders), files
    return files


@pytest.mark.parametrize(
    ("plugin_type", "class_names"),
    [
        ("service", ["MyQuicImplIut", "MyQuicImplTester"]),
        (
            "environment",
            ["MyQuicImplExecutionEnvironment", "MyQuicImplNetworkEnvironment"],
        ),
        (
            "protocol",
            ["MyQuicImplClient", "MyQuicImplPeerToPeer", "MyQuicImplServer"],
        ),
    ],
)
def test_a_subplugin_class_name_has_no_underscore(
    create_plugin, plugin_type, class_names
):
    kind = plugin_creator.PLUGIN_KINDS[plugin_type][0]
    plugin_dir = create_plugin(plugin_type, kind, EXAMPLE_NAME)

    found = [
        node.name
        for path in _subplugin_files(plugin_dir, plugin_type)
        for node in ast.parse(path.read_text()).body
        if isinstance(node, ast.ClassDef)
    ]

    assert sorted(found) == class_names


@pytest.mark.parametrize("plugin_type", list(plugin_creator.PLUGIN_KINDS))
def test_a_rendered_file_ends_with_a_newline(create_plugin, plugin_type):
    """The plugin's own files too, not only its subplugins'."""
    kind = plugin_creator.PLUGIN_KINDS[plugin_type][0]
    plugin_dir = create_plugin(plugin_type, kind, EXAMPLE_NAME)
    files = [plugin_dir / f"{EXAMPLE_NAME}.py", plugin_dir / "__init__.py"]
    files += _subplugin_files(plugin_dir, plugin_type)

    endings = {path: path.read_text()[-2:] for path in files}

    assert [
        path
        for path, ending in endings.items()
        if not ending.endswith("\n") or ending == "\n\n"
    ] == []


@pytest.mark.parametrize("plugin_type", list(plugin_creator.PLUGIN_KINDS))
def test_a_subplugin_line_has_at_most_88_columns(create_plugin, plugin_type):
    kind = plugin_creator.PLUGIN_KINDS[plugin_type][0]
    plugin_dir = create_plugin(plugin_type, kind, EXAMPLE_NAME)

    long_lines = [
        f"{path.relative_to(plugin_dir)}:{number}: {line}"
        for path in _subplugin_files(plugin_dir, plugin_type)
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if len(line) > 88
    ]

    assert long_lines == []


@pytest.mark.parametrize("plugin_type", list(plugin_creator.PLUGIN_KINDS))
def test_a_subplugin_uses_or_exports_every_name_it_imports(create_plugin, plugin_type):
    kind = plugin_creator.PLUGIN_KINDS[plugin_type][0]
    plugin_dir = create_plugin(plugin_type, kind, EXAMPLE_NAME)

    unused = []
    for path in _subplugin_files(plugin_dir, plugin_type):
        nodes = list(ast.walk(ast.parse(path.read_text())))
        used = {node.id for node in nodes if isinstance(node, ast.Name)}
        for node in nodes:
            if isinstance(node, ast.Assign):
                if ast.unparse(node.targets[0]) == "__all__":
                    used.update(ast.literal_eval(node.value))
        unused += [
            f"{path.relative_to(plugin_dir)}: {alias.name}"
            for node in nodes
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
            if (alias.asname or alias.name) not in used
        ]

    assert unused == []


@pytest.mark.parametrize("plugin_type", list(plugin_creator.PLUGIN_KINDS))
def test_a_plugins_package_docstring_is_about_one_plugin(create_plugin, plugin_type):
    """The docstring is copied into each new plugin, so it fits any of them."""
    kind = plugin_creator.PLUGIN_KINDS[plugin_type][0]
    plugin_dir = create_plugin(plugin_type, kind, EXAMPLE_NAME)

    docstring = ast.get_docstring(ast.parse((plugin_dir / "__init__.py").read_text()))

    assert docstring.splitlines()[0] == f"A PANTHER {plugin_type} plugin."
