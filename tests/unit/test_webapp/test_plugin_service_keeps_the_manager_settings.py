"""PluginService reuses an initialized PluginManager without changing its settings.

The manager is one per process: enable_cache and cache_ttl are the same for
every caller.  The dashboard and plugins pages build a new PluginService on
every render, and the topology page shares one, which asks the manager on its
first render in a process and on every render while discovery fails.  None of
those listings may change the settings another caller chose.  With no manager
built yet, listing plugins builds one with the default settings.
"""

import importlib
from types import SimpleNamespace

import pytest

from panther.webapp.services.plugin_service import PluginService

PLUGIN = object()


@pytest.fixture(autouse=True)
def asked(monkeypatch):
    """Reset the manager singleton; record each manager asked to discover.

    The manager class is looked up here, not bound at file top, so it is the
    class ``list_plugins`` imports even after a test that dropped panther's
    modules from ``sys.modules``.
    """
    manager_class = importlib.import_module(
        "panther.plugins.plugin_manager"
    ).PluginManager
    manager_class.reset_singleton()
    managers = []

    def discover_plugins(self):
        managers.append(self)
        return {"p": PLUGIN}

    monkeypatch.setattr(manager_class, "discover_plugins", discover_plugins)
    yield SimpleNamespace(manager_class=manager_class, managers=managers)
    manager_class.reset_singleton()


def test_listing_plugins_keeps_the_settings_of_an_initialized_manager(asked):
    manager = asked.manager_class(enable_cache=False, cache_ttl=60)
    asked.managers.clear()  # building a manager runs a discovery of its own

    plugins = PluginService().list_plugins()

    assert plugins == [PLUGIN]
    assert len(asked.managers) == 1
    assert asked.managers[0] is manager
    assert manager.enable_cache is False
    assert manager.cache_ttl == 60


def test_listing_plugins_with_no_manager_builds_one_with_the_defaults(asked):
    plugins = PluginService().list_plugins()

    assert plugins == [PLUGIN]
    manager = asked.managers[-1]
    assert all(each is manager for each in asked.managers)
    assert isinstance(manager, asked.manager_class)
    assert manager.enable_cache is True
    assert manager.cache_ttl == 3600
