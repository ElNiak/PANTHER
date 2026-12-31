"""A plugin discovery that runs and finds no plugin scans the plugin folders once.

The plugin manager and the Docker builder are singletons: the case resets both
before and after it runs. Docker is pointed at a socket that does not exist, and
HOME at a temporary folder, so the Docker builder's ``~/.panther`` is made there.
Both are set through a MonkeyPatch of the fixture's own, so a case's
``monkeypatch.undo()`` leaves them as the fixture set them. The build variables
the builder sets in os.environ get back the values they had before the case.
"""

import os
from pathlib import Path

import pytest

from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.plugins.core.plugin_discovery import PluginDiscovery
from panther.plugins.plugin_manager import PluginManager

#: The build variables a Docker builder sets in os.environ when it is built.
BUILD_VARIABLES = ("DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DOCKER_PY_VERBOSE")
#: A Docker socket that does not exist, so no test reaches a daemon.
DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"


@pytest.fixture(autouse=True)
def fresh_plugin_manager(tmp_path):
    """Give the case its own plugin manager, with no Docker daemon to reach.

    DOCKER_HOST and HOME are set through a MonkeyPatch of their own, not the
    ``monkeypatch`` fixture, so a case's ``monkeypatch.undo()`` leaves both as
    this fixture set them. The fixture is autouse, so it is set up before a
    case's ``monkeypatch`` and torn down after it, whatever order the case
    lists them in: the case's own patches are undone before this fixture puts
    HOME and DOCKER_HOST back.
    """
    home = tmp_path / "home"
    home.mkdir()
    before = {name: os.environ.get(name) for name in BUILD_VARIABLES}
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)
        patcher.setenv("HOME", str(home))
        PluginManager.reset_singleton()
        DockerBuilder.reset_singleton()
        yield
        try:
            PluginManager.reset_singleton()
            DockerBuilder.reset_singleton()
        finally:
            for name, value in before.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


def test_a_discovery_that_found_no_plugin_scans_the_plugin_folders_once(
    fresh_plugin_manager, monkeypatch, tmp_path
):
    """With an empty plugin registry, each discovery scans the plugin folders once.

    The manager discovers once when it is built, and the case's own call
    discovers again; each returns no plugin after a single scan.
    """
    monkeypatch.setattr(
        "panther.plugins.core.plugin_decorators.get_decorated_plugins", lambda: {}
    )
    scans = []
    scan = PluginDiscovery.scan_and_import_plugins

    def counted_scan(self, *args, **kwargs):
        scans.append(self)
        return scan(self, *args, **kwargs)

    monkeypatch.setattr(PluginDiscovery, "scan_and_import_plugins", counted_scan)

    manager = PluginManager(plugin_directories=[str(tmp_path / "plugins")])
    scans_at_construction = len(scans)
    scans.clear()
    discovered = manager.discover_plugins()

    assert discovered == {}
    assert len(scans) == 1
    assert scans_at_construction == 1


def test_a_cases_monkeypatch_undo_keeps_the_temporary_home_and_dead_docker(
    fresh_plugin_manager, monkeypatch, tmp_path
):
    """Undoing the case's own patches keeps the fixture's HOME and DOCKER_HOST."""
    monkeypatch.undo()

    assert Path.home() == tmp_path / "home"
    assert os.environ.get("DOCKER_HOST") == DEAD_DOCKER_HOST
