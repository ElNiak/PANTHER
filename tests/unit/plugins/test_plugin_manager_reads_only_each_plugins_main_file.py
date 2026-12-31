"""The plugin manager checks its plugin list against each plugin's main file only.

A plugin's main file is ``<plugin>/<plugin>.py``, the one file discovery imports.
On each lookup the manager compares the modification time of every main file with
the time it had at the last fresh discovery; it reads no other file below the
plugin folders, and the list lives for the manager's ``cache_ttl``.

Most cases build a manager over a real plugin tree in a temporary folder, with a
registry of one plugin, and count the fresh discoveries the manager reports.
The tree's files are two days old unless a case dates them otherwise.
DockerBuilder is replaced in the plugin manager's module, so no case reaches a
Docker daemon.
"""

import contextlib
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import panther.plugins.plugin_manager as plugin_manager_module
from panther.plugins.core.plugin_discovery import PluginDiscovery
from panther.plugins.core.plugin_loader_utils import PluginManagerUtils
from panther.plugins.core.structures.plugin_manifest import PluginManifest
from panther.plugins.core.structures.plugin_type import PluginType
from panther.plugins.plugin_manager import PluginManager

TWO_DAYS = 2 * 24 * 3600

#: For each folder name discovery tells apart: the main files it imports from
#: such a folder, in its order, and files it must leave alone. A folder of any
#: other name holds the whole plugin tree, whose ``protocols`` is read one level
#: deep, while a folder named ``protocols`` is read two levels deep.
TREES = {
    "testers": (["one/one.py"], ["_two/_two.py", "one/deep/deep.py"]),
    "network_environment": (["one/one.py"], ["mixins/mixins.py"]),
    "execution_environment": (["one/one.py"], ["base/base.py"]),
    "iut": (["quic/one/one.py"], ["quic/one/helper.py", "utils/one/one.py"]),
    "protocols": (["peer_to_peer/bgp/bgp.py"], ["peer_to_peer/tests/tests.py"]),
    "environments": (
        ["network_environment/one/one.py"],
        ["network_environment/one/helper.py"],
    ),
    "services": (
        ["iut/quic/one/one.py", "testers/two/two.py"],
        ["base/three/three.py"],
    ),
    "plugins": (
        [
            "protocols/bgp/bgp.py",
            "services/iut/quic/one/one.py",
            "services/testers/two/two.py",
            "environments/network_environment/three/three.py",
        ],
        ["protocols/peer_to_peer/mqtt/mqtt.py", "one/one.py"],
    ),
}


def write_module(path, age=TWO_DAYS):
    """Write an empty Python module.

    Args:
        path: The file to write; its folders are made.
        age: How many seconds ago the file was last modified.

    Returns:
        The file's path.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    set_age(path, age)
    return path


def set_age(path, age):
    """Date a file's last modification ``age`` seconds ago."""
    modified = time.time() - age
    os.utime(path, (modified, modified))


def fresh_discoveries(manager):
    """Return how many fresh discoveries the manager has made, after a lookup."""
    manager.discover_plugins()
    return manager.get_statistics()["discovery_count"]


@pytest.fixture(autouse=True)
def one_plugin_registered(monkeypatch, tmp_path):
    """Give each case a singleton of its own, no Docker, and a one-plugin registry.

    The modules a case imports from its temporary folder leave ``sys.modules``
    after it.
    """
    manifest = PluginManifest(
        name="registered",
        version="1.0.0",
        type=PluginType.SERVICE,
        description="The one registered plugin",
    )
    monkeypatch.setattr(
        "panther.plugins.core.plugin_decorators.get_decorated_plugins",
        lambda: {"registered": (object, manifest)},
    )
    imported_before = set(sys.modules)
    PluginManager.reset_singleton()
    with patch.object(plugin_manager_module, "DockerBuilder", MagicMock()):
        yield
    PluginManager.reset_singleton()
    for name in set(sys.modules) - imported_before:
        module_file = getattr(sys.modules[name], "__file__", None)
        if module_file and Path(module_file).is_relative_to(tmp_path):
            del sys.modules[name]


@pytest.fixture
def testers(tmp_path):
    """Return a testers folder that holds the plugin ``sample`` and a helper."""
    folder = tmp_path / "testers"
    write_module(folder / "sample" / "sample.py")
    write_module(folder / "sample" / "deep" / "helper.py")
    return folder


@pytest.fixture
def loaded(monkeypatch):
    """Return the list of the files discovery imports, which are not run."""
    files = []
    monkeypatch.setattr(
        PluginManagerUtils,
        "load_module_from_file",
        lambda file_path, module_name=None: files.append(file_path),
    )
    return files


@pytest.fixture
def unreadable(monkeypatch):
    """Return a set of paths whose ``exists`` raises PermissionError."""
    paths = set()
    exists = Path.exists

    def exists_or_refuse(self):
        if self in paths:
            raise PermissionError(13, "Permission denied", str(self))
        return exists(self)

    monkeypatch.setattr(Path, "exists", exists_or_refuse)
    return paths


@pytest.fixture
def unlistable(monkeypatch):
    """Return a set of folders whose ``iterdir`` raises PermissionError."""
    folders = set()
    iterdir = Path.iterdir

    def list_or_refuse(self):
        if self in folders:
            raise PermissionError(13, "Permission denied", str(self))
        return iterdir(self)

    monkeypatch.setattr(Path, "iterdir", list_or_refuse)
    return folders


def build_manager(*folders, **settings):
    """Build the plugin manager over ``folders``, with any other ``settings``."""
    return PluginManager(
        plugin_directories=[str(folder) for folder in folders],
        event_manager=MagicMock(),
        **settings,
    )


@contextlib.contextmanager
def lines_logged(discovery, start):
    """Yield the list of the lines a discovery logs, at any level, from here on.

    Args:
        discovery: The PluginDiscovery whose logger is read.
        start: Only lines that begin with this text are kept.

    Yields:
        The ``(level name, line)`` pairs, filled as they are logged.
    """
    lines = []

    def keep(record):
        if record.getMessage().startswith(start):
            lines.append((record.levelname, record.getMessage()))

    handler = logging.Handler()
    handler.emit = keep
    logger = discovery.logger
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield lines
    finally:
        logger.setLevel(level)
        logger.removeHandler(handler)


def modules_read_by_a_lookup(manager, root, monkeypatch):
    """Return the Python files under ``root`` whose times a lookup reads.

    Args:
        manager: The built plugin manager.
        root: The folder to report on.
        monkeypatch: The case's MonkeyPatch.

    Returns:
        The files, each once.
    """
    stat = Path.stat
    read = []

    def recorded_stat(self, *args, **kwargs):
        read.append(self)
        return stat(self, *args, **kwargs)

    with monkeypatch.context() as patcher:
        patcher.setattr(Path, "stat", recorded_stat)
        manager.discover_plugins()
    return {
        path
        for path in read
        if path.suffix == ".py" and path.is_relative_to(root) and path.is_file()
    }


def test_a_lookup_reads_no_file_below_a_plugin_but_its_main_file(testers, monkeypatch):
    """A lookup reads the time of ``sample.py`` and not of the helper below it."""
    manager = build_manager(testers)

    read = modules_read_by_a_lookup(manager, testers, monkeypatch)

    assert read == {testers / "sample" / "sample.py"}


@pytest.mark.parametrize("folder_name", list(TREES))
def test_a_lookup_reads_the_files_discovery_imports(
    folder_name, tmp_path, loaded, monkeypatch
):
    """For each folder name, a lookup reads just the files discovery imported."""
    main_files, others = TREES[folder_name]
    folder = tmp_path / "tree" / folder_name
    for name in [*main_files, *others]:
        write_module(folder / name)
    manager = build_manager(folder)
    imported = list(loaded)

    read = modules_read_by_a_lookup(manager, folder, monkeypatch)

    assert imported == [folder / name for name in main_files]
    assert read == set(imported)


def test_an_edit_below_a_plugin_starts_no_discovery(testers):
    """An edited helper module leaves the plugin list as it is."""
    manager = build_manager(testers)
    before = fresh_discoveries(manager)

    set_age(testers / "sample" / "deep" / "helper.py", 0)

    assert fresh_discoveries(manager) == before


@pytest.mark.parametrize("age", [0, 2 * TWO_DAYS], ids=["new", "older than the rest"])
def test_a_plugin_added_to_a_known_folder_starts_one_discovery(testers, age):
    """A plugin added after the build is noticed, whatever date its file has."""
    manager = build_manager(testers)
    before = fresh_discoveries(manager)

    write_module(testers / "added" / "added.py", age=age)

    assert fresh_discoveries(manager) == before + 1


@pytest.mark.parametrize("age", [0, 2 * TWO_DAYS], ids=["later", "earlier"])
def test_a_main_file_with_another_date_starts_one_discovery(testers, age):
    """A main file whose date moved, forward or back, is a change."""
    manager = build_manager(testers)
    before = fresh_discoveries(manager)

    set_age(testers / "sample" / "sample.py", age)

    assert fresh_discoveries(manager) == before + 1


def test_a_main_file_saved_again_within_one_second_starts_one_discovery(testers):
    """Two dates half a second apart are two dates."""
    main_file = testers / "sample" / "sample.py"
    first = int(time.time() - 60) * 10**9
    os.utime(main_file, ns=(first, first))
    manager = build_manager(testers)
    before = fresh_discoveries(manager)

    os.utime(main_file, ns=(first + 500_000_000, first + 500_000_000))

    assert fresh_discoveries(manager) == before + 1


def test_a_build_discovers_once(testers):
    """Building the manager, and the lookups after it, make one discovery."""
    assert fresh_discoveries(build_manager(testers)) == 1


def test_a_plugin_that_is_gone_starts_no_discovery(testers):
    """A main file removed after the build leaves the plugin list as it is."""
    other = write_module(testers / "other" / "other.py")
    manager = build_manager(testers)
    before = fresh_discoveries(manager)

    other.unlink()

    assert fresh_discoveries(manager) == before


def test_an_adopted_folder_with_a_new_plugin_starts_one_discovery(testers, tmp_path):
    """A folder a later construction adds is looked into once."""
    manager = build_manager(testers)
    before = fresh_discoveries(manager)
    adopted = tmp_path / "adopted" / "testers"
    write_module(adopted / "added" / "added.py", age=0)

    build_manager(testers, adopted)

    assert fresh_discoveries(manager) == before + 1


def test_a_main_file_edited_during_the_discovery_is_noticed(testers, monkeypatch):
    """A main file dated anew while the first discovery imports it is a change.

    The build's own second lookup, made to preload the plugins, notices it.
    """
    edited = []

    def edit_once(file_path, module_name=None):
        if not edited:
            edited.append(file_path)
            set_age(file_path, 0)

    monkeypatch.setattr(PluginManagerUtils, "load_module_from_file", edit_once)

    manager = build_manager(testers)

    assert edited == [testers / "sample" / "sample.py"]
    assert fresh_discoveries(manager) == 2


@pytest.mark.parametrize(
    ("cache_ttl", "age", "discoveries"),
    [(3600, 1000, 0), (3600, 3601, 1), (60, 30, 0), (60, 61, 1)],
    ids=["within an hour", "past an hour", "within a minute", "past a minute"],
)
def test_the_list_lives_for_cache_ttl_after_an_edit(
    testers, monkeypatch, cache_ttl, age, discoveries
):
    """After an edit the list lives for ``cache_ttl``, no less and no longer."""
    manager = build_manager(testers, cache_ttl=cache_ttl)
    set_age(testers / "sample" / "sample.py", 0)
    before = fresh_discoveries(manager)

    monkeypatch.setattr(
        plugin_manager_module,
        "time",
        SimpleNamespace(time=lambda: time.time() + age),
    )

    assert fresh_discoveries(manager) == before + discoveries


def test_an_unreadable_plugin_ends_the_listing_of_its_own_folder_only(
    tmp_path, loaded, unreadable
):
    """Discovery keeps the plugins listed before an unreadable one, and goes on.

    The plugins after it in the same protocol folder are not imported; those of
    the other protocol folder are. Lookups go on without a new discovery.
    """
    iut = tmp_path / "iut"
    for name in ("quic/one", "quic/two", "quic/three", "minip/four"):
        write_module(iut / name / f"{Path(name).name}.py")
    listed = [folder / f"{folder.name}.py" for folder in (iut / "quic").iterdir()]
    unreadable.add(listed[1])

    manager = build_manager(iut)

    assert set(loaded) == {listed[0], iut / "minip" / "four" / "four.py"}
    assert fresh_discoveries(manager) == 1


def test_a_plugin_that_becomes_readable_starts_one_discovery(testers, unreadable):
    """A plugin whose folder the last discovery could not enter is noticed later.

    It is noticed at the first lookup that can enter the folder.
    """
    main_file = testers / "sample" / "sample.py"
    unreadable.add(main_file)
    manager = build_manager(testers)
    before = fresh_discoveries(manager)

    unreadable.clear()

    assert fresh_discoveries(manager) == before + 1


def test_a_folder_that_becomes_unreadable_leaves_the_others_checked(
    testers, tmp_path, unreadable
):
    """A lookup outlives a folder it can no longer read and checks the next one."""
    services = tmp_path / "services"
    write_module(services / "testers" / "two" / "two.py")
    manager = build_manager(services, testers)
    before = fresh_discoveries(manager)

    unreadable.add(services / "testers")
    after_the_loss = fresh_discoveries(manager)
    set_age(testers / "sample" / "sample.py", 0)

    assert after_the_loss == before
    assert fresh_discoveries(manager) == before + 1


def test_a_folder_of_protocols_that_cannot_be_listed_leaves_the_others_scanned(
    testers, tmp_path, loaded, unlistable
):
    """An ``iut`` folder that refuses its listing does not stop the build."""
    iut = tmp_path / "iut"
    write_module(iut / "quic" / "one" / "one.py")
    unlistable.add(iut)

    manager = build_manager(iut, testers)

    assert loaded == [testers / "sample" / "sample.py"]
    assert fresh_discoveries(manager) == 1


def test_a_plugin_that_goes_as_it_is_listed_leaves_the_list_as_it_is(
    testers, monkeypatch
):
    """A main file removed between its listing and its reading starts no discovery."""
    other = write_module(testers / "other" / "other.py")
    manager = build_manager(testers)
    before = fresh_discoveries(manager)
    exists = Path.exists

    def exists_then_goes(self):
        found = exists(self)
        if self == other:
            other.unlink(missing_ok=True)
        return found

    monkeypatch.setattr(Path, "exists", exists_then_goes)

    assert set(manager.discover_plugins()) == {"registered"}
    assert fresh_discoveries(manager) == before


def test_a_scan_names_the_plugin_folder_it_cannot_enter(tmp_path, unreadable):
    """The scan logs the protocol folder and the error; a lookup logs neither."""
    quic = tmp_path / "iut" / "quic"
    main_file = write_module(quic / "one" / "one.py")
    unreadable.add(main_file)
    manager = build_manager(tmp_path / "iut")

    with lines_logged(manager.plugin_discovery, "Error scanning") as lines:
        manager.discover_plugins()
        from_a_lookup = list(lines)
        manager.refresh_plugins()
        from_the_scan = list(lines)
        manager.discover_plugins()

    refusal = f"[Errno 13] Permission denied: '{main_file}'"
    assert from_a_lookup == []
    assert from_the_scan == [
        ("DEBUG", f"Error scanning plugin type directory {quic}: {refusal}")
    ]
    assert lines == from_the_scan


def test_a_scan_names_the_folder_of_protocols_it_cannot_list(tmp_path, unlistable):
    """The scan logs the ``iut`` folder and the error; a lookup logs neither."""
    iut = tmp_path / "iut"
    write_module(iut / "quic" / "one" / "one.py")
    unlistable.add(iut)
    manager = build_manager(iut)

    with lines_logged(manager.plugin_discovery, "Error scanning") as lines:
        manager.discover_plugins()
        from_a_lookup = list(lines)
        manager.refresh_plugins()

    refusal = f"[Errno 13] Permission denied: '{iut}'"
    assert from_a_lookup == []
    assert lines == [("DEBUG", f"Error scanning nested directory {iut}: {refusal}")]


def test_a_scan_names_the_external_folder_it_cannot_list(tmp_path, unlistable):
    """An external folder that refuses its listing is named with the error."""
    external = tmp_path / "external"
    write_module(external / "one" / "one.py")
    unlistable.add(external)
    discovery = PluginDiscovery(plugin_directories=[])

    with lines_logged(discovery, "Error scanning") as lines:
        discovery.scan_external_plugins([str(external)])

    refusal = f"[Errno 13] Permission denied: '{external}'"
    assert lines == [
        ("DEBUG", f"Error scanning plugin type directory {external}: {refusal}")
    ]


def test_a_missing_testers_folder_is_warned_of_by_the_scan_only(tmp_path):
    """The warning comes once per scan of the folders, and never from a lookup."""
    services = tmp_path / "services"
    write_module(services / "iut" / "quic" / "one" / "one.py")
    manager = build_manager(services)

    with lines_logged(manager.plugin_discovery, "Testers directory") as lines:
        manager.discover_plugins()
        from_a_lookup = list(lines)
        manager.refresh_plugins()

    assert from_a_lookup == []
    assert lines == [
        ("WARNING", f"Testers directory not found: {services / 'testers'}")
    ]


def test_an_external_folder_of_plugins_is_scanned(tmp_path, loaded):
    """An external folder's plugins are imported by the same naming rule."""
    external = tmp_path / "external"
    main_file = write_module(external / "one" / "one.py")
    write_module(external / "_two" / "_two.py")
    write_module(external / "one" / "helper.py")

    PluginDiscovery(plugin_directories=[]).scan_external_plugins([str(external)])

    assert loaded == [main_file]
