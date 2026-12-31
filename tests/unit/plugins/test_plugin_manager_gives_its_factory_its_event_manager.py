"""The plugin factory gets the event manager the plugin manager settled on.

A PluginManager built without an event manager takes the process's
EventManager; its PluginFactory must get that same one, not the missing
argument. A PluginManager built with an event manager keeps it, and its
PluginFactory must get that one, not the process's. DockerBuilder and
EventManager are replaced in the plugin manager's module, so the cases reach
neither a Docker daemon nor the process's event manager.
"""

from unittest.mock import MagicMock, patch

import pytest

import panther.plugins.plugin_manager as plugin_manager_module
from panther.plugins.plugin_manager import PluginManager


@pytest.fixture(autouse=True)
def fresh_plugin_manager():
    """Give each case a singleton that no other case built."""
    PluginManager.reset_singleton()
    yield
    PluginManager.reset_singleton()


def test_a_manager_built_without_an_event_manager_shares_its_own(tmp_path):
    """The factory's event manager is the one the manager took for itself."""
    process_events = MagicMock(name="process event manager")
    event_manager_class = MagicMock(name="EventManager")
    event_manager_class.get_instance.return_value = process_events
    docker_builder = MagicMock(name="DockerBuilder")

    with (
        patch.object(plugin_manager_module, "DockerBuilder", docker_builder),
        patch.object(plugin_manager_module, "EventManager", event_manager_class),
    ):
        manager = PluginManager(
            plugin_directories=[str(tmp_path)],
            enable_cache=False,
        )

    assert manager.event_manager is process_events
    assert manager.plugin_factory.event_manager is process_events


def test_a_manager_built_with_an_event_manager_gives_its_factory_that_one(tmp_path):
    """The factory gets the event manager the caller gave, not the process's."""
    process_events = MagicMock(name="process event manager")
    event_manager_class = MagicMock(name="EventManager")
    event_manager_class.get_instance.return_value = process_events
    given_events = MagicMock(name="given event manager")
    docker_builder = MagicMock(name="DockerBuilder")

    with (
        patch.object(plugin_manager_module, "DockerBuilder", docker_builder),
        patch.object(plugin_manager_module, "EventManager", event_manager_class),
    ):
        manager = PluginManager(
            plugin_directories=[str(tmp_path)],
            event_manager=given_events,
            enable_cache=False,
        )

    assert manager.event_manager is given_events
    assert manager.plugin_factory.event_manager is given_events
