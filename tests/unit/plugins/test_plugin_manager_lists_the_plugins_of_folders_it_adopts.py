"""The plugin manager lists the plugins of its present folders, without a restart.

The manager is one per process, and a page of the web UI often builds it before a
run hands it the user's own folders. A later construction that changes the folder
list looks into the new folders at once; a plugin added to a known folder, or an
expired list, brings one new scan at the next lookup, however many threads ask.

Each case writes real plugin modules into a temporary folder and counts the scans
of the plugin folders. DockerBuilder is replaced in the plugin manager's module,
so no case reaches a Docker daemon. The plugins a case registers, and the modules
it imports from its temporary folder, are taken out again after it.
"""

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import panther
import panther.plugins.plugin_manager as plugin_manager_module
from panther.config import ConfigurationManager
from panther.plugins.core.plugin_decorators import (
    get_decorated_plugins,
    restore_decorated_plugins,
)
from panther.plugins.core.plugin_discovery import PluginDiscovery
from panther.plugins.core.version_loader import VersionLoader
from panther.plugins.plugin_manager import PluginManager
from panther.webapp.services.plugin_service import PluginService

#: How many threads ask for the plugins at the same moment.
CALLERS = 8

#: Import lines that name, as ``build``, each way to get a manager.
MANAGER_IMPORTS = {
    "plugin manager": (
        "from panther.plugins.plugin_manager import PluginManager as build"
    ),
    "configuration manager": "from panther.config import ConfigurationManager as build",
    "process-wide one": (
        "from panther.config.core.manager import get_config_manager as build"
    ),
}

#: What a child Python runs first; it reaches no Docker daemon either.
CHILD_START = """
import sys
from unittest import mock

import panther.plugins.plugin_manager as plugin_manager_module
from panther.config.core.manager import get_config_manager
from panther.plugins.plugin_manager import PluginManager
from panther.tools.plugins import plugin_creator

plugin_manager_module.DockerBuilder = mock.MagicMock()
"""

PLUGIN_SOURCE = '''
{top}
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType


@register_plugin(PluginType.IUT, name="{name}", supported_protocols=["quic"])
class SampleServiceManager:
    """An IUT that only registers itself."""
'''


def add_plugin(services, name, top=""):
    """Write the QUIC IUT plugin ``name`` under a ``services`` folder.

    Args:
        services: The folder, which must be named ``services``.
        name: The plugin's name, unique in the process.
        top: Lines its module starts with.
    """
    folder = services / "iut" / "quic" / name
    folder.mkdir(parents=True)
    (folder / f"{name}.py").write_text(PLUGIN_SOURCE.format(name=name, top=top))


def build_manager(*folders):
    """Build the plugin manager over ``folders``, with an event manager of its own."""
    return PluginManager(
        plugin_directories=[str(folder) for folder in folders],
        event_manager=MagicMock(),
    )


def experiment_with_server(name):
    """Return the parts of an experiment the plugin check reads.

    Args:
        name: The IUT plugin its one service names.

    Returns:
        An object with one test, whose one service is ``server``.
    """
    server = SimpleNamespace(implementation=SimpleNamespace(name=name, type="iut"))
    return SimpleNamespace(
        tests=[SimpleNamespace(name="one", services={"server": server})],
        get_all_services=lambda: {"one/server": server},
    )


def run_config(name):
    """Return an experiment's configuration whose one service is the IUT ``name``."""
    return {
        "tests": [
            {
                "name": "one",
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "server": {
                        "implementation": {"name": name, "type": "iut"},
                        "protocol": {"name": "quic", "role": "server"},
                    }
                },
            }
        ]
    }


def plugin_errors(manager, name):
    """Return the missing-plugin errors ``manager`` gives a run of the IUT ``name``."""
    result = manager.validate_experiment_config(run_config(name))
    return [error.message for error in result.errors if error.field == "plugins"]


def plugins_listed_in_a_child(script, *args):
    """Run ``script`` in a child Python and return the plugin names it prints.

    A manager that waits for itself would hold its lock for ever, so the child
    has a time limit and the case that hangs keeps no other from building one.

    Args:
        script: What the child runs after ``CHILD_START``.
        *args: The script's arguments.

    Returns:
        The names, as a set.
    """
    # The child must import this same PANTHER tree, not an editable install
    root = str(Path(panther.__file__).resolve().parents[1])
    completed = subprocess.run(
        [sys.executable, "-c", CHILD_START + script, *map(str, args)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": root},
        timeout=20,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    return set(completed.stdout.splitlines()[-1].split())


@pytest.fixture
def installed(monkeypatch):
    """Make PANTHER take itself for an installed package, not a checkout."""
    monkeypatch.setattr(
        "panther.tools.plugins.plugin_creator.is_development_mode", lambda: False
    )


@pytest.fixture(autouse=True)
def fresh_plugin_manager(monkeypatch, tmp_path):
    """Give the case a plugin manager, a HOME and plugins of its own."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(plugin_manager_module, "DockerBuilder", MagicMock())
    PluginManager.reset_singleton()
    yield
    PluginManager.reset_singleton()
    restore_decorated_plugins(
        {
            plugin_id: (cls, manifest)
            for plugin_id, (cls, manifest) in get_decorated_plugins().items()
            if not Path(manifest.file_path or "").is_relative_to(tmp_path)
        }
    )
    for name, module in list(sys.modules.items()):
        module_file = getattr(module, "__file__", None)
        if isinstance(module_file, str) and Path(module_file).is_relative_to(tmp_path):
            del sys.modules[name]


@pytest.fixture
def scans(monkeypatch):
    """Return the list of the scans made: each the folders it looked into."""
    scan = PluginDiscovery.scan_and_import_plugins
    made = []

    def counted_scan(self):
        made.append(list(self.plugin_directories))
        return scan(self)

    monkeypatch.setattr(PluginDiscovery, "scan_and_import_plugins", counted_scan)
    return made


def test_a_folder_adopted_later_is_scanned_at_once(tmp_path, scans):
    """The adopted folder's plugin validates before anybody lists the plugins."""
    first, second = tmp_path / "one" / "services", tmp_path / "two" / "services"
    add_plugin(first, "adopt_first_sample")
    add_plugin(second, "adopt_second_sample")
    manager = build_manager(first)
    scans.clear()

    PluginManager(plugin_directories=[str(first), str(second)])

    assert scans == [[str(first), str(second)]]
    experiment = experiment_with_server("adopt_second_sample")
    assert manager.validate_experiment_plugins(experiment) == (True, [])
    assert {"adopt_first_sample", "adopt_second_sample"} <= set(
        manager.discover_plugins()
    )
    assert len(scans) == 1


def test_a_construction_that_changes_no_folder_scans_nothing(tmp_path, scans):
    """The same folder list, or none, leaves the plugin list as it is."""
    services = tmp_path / "services"
    add_plugin(services, "same_list_sample")
    build_manager(services)
    scans.clear()

    PluginManager(plugin_directories=[str(services)])
    PluginManager()

    assert scans == []


def test_an_adopted_folder_that_refuses_entry_leaves_the_others_scanned(
    tmp_path, monkeypatch
):
    """The scan warns of the folder it cannot enter and goes on to the next."""
    first, closed = tmp_path / "one" / "services", tmp_path / "closed" / "services"
    last = tmp_path / "last" / "services"
    add_plugin(first, "refusal_first_sample")
    add_plugin(closed, "refusal_closed_sample")
    add_plugin(last, "refusal_last_sample")
    manager = build_manager(first)
    exists = Path.exists

    def exists_or_refuse(self):
        if self.parent == closed:
            raise PermissionError(13, "Permission denied", str(self))
        return exists(self)

    monkeypatch.setattr(Path, "exists", exists_or_refuse)
    warnings = []
    handler = logging.Handler(logging.WARNING)
    handler.emit = lambda record: warnings.append(record.getMessage())
    logger = manager.plugin_discovery.logger
    logger.addHandler(handler)

    try:
        PluginManager(plugin_directories=[str(first), str(closed), str(last)])
        listed = set(manager.discover_plugins())
    finally:
        logger.removeHandler(handler)

    refused = [line for line in warnings if str(closed) in line]
    assert len(refused) == 1
    assert "Permission denied" in refused[0]
    assert {"refusal_first_sample", "refusal_last_sample"} <= listed
    assert "refusal_closed_sample" not in listed


@pytest.mark.parametrize("build", MANAGER_IMPORTS.values(), ids=MANAGER_IMPORTS)
def test_an_adopted_plugin_may_build_a_manager_as_it_is_imported(tmp_path, build):
    """The construction that adopts its folder ends, and lists the plugin."""
    first, second = tmp_path / "one" / "services", tmp_path / "two" / "services"
    add_plugin(first, "builder_first_sample")
    add_plugin(second, "builder_second_sample", top=f"{build}\nbuild()")

    listed = plugins_listed_in_a_child(
        """
manager = PluginManager(plugin_directories=sys.argv[1:2])
PluginManager(plugin_directories=sys.argv[1:])
print(*manager.discover_plugins())
""",
        first,
        second,
    )

    assert {"builder_first_sample", "builder_second_sample"} <= listed


def test_a_home_plugin_may_ask_for_the_configuration_manager_it_is_loaded_for(
    tmp_path,
):
    """The first load of a run ends, though a plugin it imports asks for the same."""
    add_plugin(
        tmp_path / "home" / ".panther" / "plugins" / "services",
        "asking_home_sample",
        top=MANAGER_IMPORTS["process-wide one"] + "\nbuild()",
    )

    listed = plugins_listed_in_a_child(
        """
plugin_creator.is_development_mode = lambda: False
PluginManager()
manager = get_config_manager()
assert manager is get_config_manager()
print(*manager.discover_plugins())
"""
    )

    assert "asking_home_sample" in listed


def test_a_lookup_during_an_adoption_gets_the_adopted_plugin(tmp_path, monkeypatch):
    """A lookup made while the new folder is scanned waits for what is found."""
    first, second = tmp_path / "one" / "services", tmp_path / "two" / "services"
    add_plugin(first, "during_first_sample")
    add_plugin(second, "during_second_sample")
    manager = build_manager(first)
    scan = PluginDiscovery.scan_and_import_plugins
    scanning, go_on = threading.Event(), threading.Event()

    def held_scan(self):
        scanning.set()
        go_on.wait(timeout=30)
        return scan(self)

    monkeypatch.setattr(PluginDiscovery, "scan_and_import_plugins", held_scan)
    listed = []
    adopter = threading.Thread(
        target=lambda: PluginManager(plugin_directories=[str(first), str(second)]),
        daemon=True,
    )
    reader = threading.Thread(
        target=lambda: listed.append(set(manager.discover_plugins())), daemon=True
    )

    adopter.start()
    assert scanning.wait(timeout=10)
    reader.start()
    # A lookup that is served the old list ends here; one that waits does not
    reader.join(timeout=1)
    go_on.set()
    for thread in (adopter, reader):
        thread.join(timeout=30)

    assert len(listed) == 1
    assert "during_second_sample" in listed[0]


def test_a_lookup_as_the_folder_list_changes_hides_no_plugin(tmp_path, monkeypatch):
    """A lookup made between the two stores of a new folder list misses nothing.

    The manager and its discovery each hold the list. A lookup that read the main
    files of the new list and scanned the folders of the old one would record the
    new plugin as seen without importing it.
    """
    first, second = tmp_path / "one" / "services", tmp_path / "two" / "services"
    add_plugin(first, "between_first_sample")
    add_plugin(second, "between_second_sample")
    manager = build_manager(first)

    def look_up_then_store(self, folders):
        manager.discover_plugins()
        vars(self)["plugin_directories"] = folders

    monkeypatch.setattr(
        PluginDiscovery,
        "plugin_directories",
        property(lambda self: vars(self)["plugin_directories"], look_up_then_store),
        raising=False,
    )

    PluginManager(plugin_directories=[str(first), str(second)])

    assert "between_second_sample" in manager.discover_plugins()


def test_a_listed_plugin_validates_while_another_thread_discovers(
    tmp_path, monkeypatch
):
    """The new list is served only once the catalog can validate its plugins."""
    services = tmp_path / "services"
    add_plugin(services, "filled_first_sample")
    manager = build_manager(services)
    add_plugin(services, "filled_second_sample")
    make_manifest = plugin_manager_module.PluginManifest
    filling, go_on = threading.Event(), threading.Event()

    def held_manifest(**fields):
        filling.set()
        go_on.wait(timeout=30)
        return make_manifest(**fields)

    monkeypatch.setattr(plugin_manager_module, "PluginManifest", held_manifest)
    seen = []

    def list_then_validate():
        listed = "filled_second_sample" in manager.discover_plugins()
        experiment = experiment_with_server("filled_second_sample")
        seen.append((listed, manager.validate_experiment_plugins(experiment)))

    discoverer = threading.Thread(target=manager.discover_plugins, daemon=True)
    reader = threading.Thread(target=list_then_validate, daemon=True)

    discoverer.start()
    assert filling.wait(timeout=10)
    reader.start()
    # A reader that is served the new list too early ends here
    reader.join(timeout=1)
    go_on.set()
    for thread in (discoverer, reader):
        thread.join(timeout=30)

    assert seen == [(True, (True, []))]


def test_a_plugin_added_while_an_experiment_validates_refuses_no_run(tmp_path):
    """The catalog may grow, in another thread, while a check reads it."""
    services = tmp_path / "services"
    add_plugin(services, "steady_sample")
    manager = build_manager(services)
    catalog = manager.plugin_catalog.catalog

    class ReadAsAnotherIsAdded:
        """A manifest that is read as another thread's lookup adds a plugin."""

        @property
        def name(self):
            catalog["iut:added_meanwhile"] = SimpleNamespace(name="added_meanwhile")
            return "read_meanwhile"

    catalog["iut:read_meanwhile"] = ReadAsAnotherIsAdded()

    checked = manager.validate_experiment_plugins(
        experiment_with_server("steady_sample")
    )

    assert "iut:added_meanwhile" in catalog
    assert checked == (True, [])


def test_a_plugin_added_later_is_listed_after_one_scan(tmp_path, scans):
    """Reading the statistics first does not use the change up."""
    services = tmp_path / "services"
    add_plugin(services, "added_first_sample")
    manager = build_manager(services)
    scans.clear()
    add_plugin(services, "added_second_sample")

    manager.get_statistics()

    assert "added_second_sample" in manager.discover_plugins()
    assert "added_second_sample" in manager.discover_plugins()
    assert len(scans) == 1


def test_an_expired_list_is_scanned_again_once(tmp_path, scans, monkeypatch):
    """The first lookup past the time-to-live scans, and the next one does not."""
    services = tmp_path / "services"
    add_plugin(services, "expired_sample")
    manager = build_manager(services)
    scans.clear()
    later = time.time() + 3601
    monkeypatch.setattr(
        plugin_manager_module, "time", SimpleNamespace(time=lambda: later)
    )

    manager.discover_plugins()
    manager.discover_plugins()

    assert len(scans) == 1


def test_one_scan_serves_the_threads_that_ask_together(tmp_path, scans, monkeypatch):
    """After one added plugin, eight threads get it from a single scan.

    The scan is slowed, so all the threads have asked before the first ends.
    """
    services = tmp_path / "services"
    add_plugin(services, "together_first_sample")
    manager = build_manager(services)
    scans.clear()
    counted_scan = PluginDiscovery.scan_and_import_plugins

    def slow_scan(self):
        time.sleep(0.3)
        return counted_scan(self)

    monkeypatch.setattr(PluginDiscovery, "scan_and_import_plugins", slow_scan)
    add_plugin(services, "together_second_sample")
    together = threading.Barrier(CALLERS)
    listed = []

    def ask():
        together.wait(timeout=30)
        listed.append(set(manager.discover_plugins()))

    threads = [threading.Thread(target=ask, daemon=True) for _ in range(CALLERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert len(listed) == CALLERS
    assert all("together_second_sample" in names for names in listed)
    assert len(scans) == 1


def test_a_clear_during_a_discovery_loses_no_plugin(tmp_path, monkeypatch):
    """A discovery lists every plugin even if the list is cleared as it is filled."""
    services = tmp_path / "services"
    names = [f"cleared_sample_{number}" for number in range(4)]
    for name in names:
        add_plugin(services, name)
    discovery = PluginDiscovery(plugin_directories=[str(services)])
    whole = set(discovery.discover_plugins(force_refresh=True))
    load_versions = VersionLoader.discover_and_load_versions
    asked = []

    def clear_at_the_third(self, *args, **kwargs):
        asked.append(args)
        if len(asked) == 3:
            discovery.clear_cache()
        return load_versions(self, *args, **kwargs)

    monkeypatch.setattr(VersionLoader, "discover_and_load_versions", clear_at_the_third)

    found = discovery.discover_plugins(force_refresh=True)

    assert len(asked) >= 3
    assert set(names) <= whole
    assert set(found) == whole


def test_a_run_after_a_page_finds_the_users_own_plugin(tmp_path, installed, scans):
    """A plugin under ``~/.panther/plugins`` is found after a page listed plugins.

    The page builds the manager with the shipped folders; the run's configuration
    manager then adds those of the user's home, as on an installed PANTHER.
    """
    name = "home_after_page_sample"
    add_plugin(tmp_path / "home" / ".panther" / "plugins" / "services", name)
    assert name not in {plugin.name for plugin in PluginService().list_plugins()}
    scans.clear()

    assert plugin_errors(ConfigurationManager(), name) == []
    assert name in {plugin.name for plugin in PluginService().list_plugins()}
    assert len(scans) == 1


@pytest.mark.parametrize("protocol", ["quic", None])
def test_a_home_folder_that_refuses_entry_leaves_the_versions_unknown(
    tmp_path, installed, monkeypatch, protocol
):
    """Asking for versions warns of the folder; it does not raise."""
    closed = tmp_path / "home" / ".panther" / "plugins" / "services"
    versions_folder = closed / "services" / "iut" / "quic" / "sample" / "versions"
    versions_folder.mkdir(parents=True)
    (versions_folder / "home_version.yaml").touch()
    manager = ConfigurationManager(enable_cache=False)
    assert manager.discover_available_versions(protocol) == {"quic": ["home_version"]}
    exists = Path.exists

    def exists_or_refuse(self):
        if self.parent == closed:
            raise PermissionError(13, "Permission denied", str(self))
        return exists(self)

    monkeypatch.setattr(Path, "exists", exists_or_refuse)
    warnings = []
    handler = logging.Handler(logging.WARNING)
    handler.emit = lambda record: warnings.append(record.getMessage())
    manager.logger.addHandler(handler)

    try:
        versions = manager.discover_available_versions(protocol)
    finally:
        manager.logger.removeHandler(handler)

    assert versions == {}
    assert len(warnings) == 1
    assert str(closed) in warnings[0]


def test_a_run_finds_the_first_plugin_a_user_ever_makes(tmp_path, installed):
    """The home folder it lies in may be younger than the configuration manager.

    A server has one configuration manager, so its folder list is the first run's.
    """
    name = "first_home_sample"
    manager = ConfigurationManager()
    assert plugin_errors(manager, name) != []

    add_plugin(tmp_path / "home" / ".panther" / "plugins" / "services", name)

    assert plugin_errors(manager, name) == []
