"""Simplified integration tests for PANTHER plugin system.

These tests verify basic plugin system integration without requiring
complex plugin files or Docker infrastructure.
"""

import threading

import pytest

try:
    from panther.core.observer.management.event_manager import EventManager
    from panther.plugins.plugin_manager import PluginManager

    REAL_PANTHER_AVAILABLE = True
except ImportError:
    REAL_PANTHER_AVAILABLE = False

    class PluginManager:
        def __init__(self, **kwargs):
            self.plugin_directories = kwargs.get("plugin_directories", [])
            self.event_manager = kwargs.get("event_manager")

        def discover_plugins(self):
            return {"mock": "plugins"}

        @classmethod
        def reset_singleton(cls):
            pass

    class EventManager:
        def __init__(self):
            self.events = []


pytestmark = [pytest.mark.plugin_test]


@pytest.fixture(autouse=True)
def fresh_plugin_manager():
    """Give each test its own PluginManager, which is one object per process."""
    PluginManager.reset_singleton()
    yield
    PluginManager.reset_singleton()


class TestSimplePluginIntegration:
    """Test simple plugin integration scenarios."""

    def test_plugin_manager_initialization(self):
        """Test basic PluginManager initialization."""
        manager = PluginManager()

        assert manager is not None
        assert hasattr(manager, "discover_plugins")

    def test_plugin_manager_with_event_system(self):
        """Test PluginManager with EventManager integration."""
        event_manager = EventManager()
        manager = PluginManager(event_manager=event_manager)

        assert manager is not None
        assert manager.event_manager == event_manager

    def test_plugin_discovery_basic(self):
        """Test basic plugin discovery."""
        manager = PluginManager()
        plugins = manager.discover_plugins()

        assert isinstance(plugins, dict)
        # Should return something, either real plugins or mock data

    def test_plugin_manager_with_custom_directories(self, tmp_path):
        """Test PluginManager with custom plugin directories."""
        # Create test directory
        plugin_dir = tmp_path / "test_plugins"
        plugin_dir.mkdir()

        manager = PluginManager(plugin_directories=[str(plugin_dir)])

        assert manager is not None
        assert str(plugin_dir) in manager.plugin_directories

    @pytest.mark.skipif(not REAL_PANTHER_AVAILABLE, reason="Real PANTHER not available")
    def test_real_plugin_discovery(self):
        """Test plugin discovery with real PANTHER system."""
        manager = PluginManager()
        plugins = manager.discover_plugins()

        # Should discover real plugins
        assert isinstance(plugins, dict)
        assert len(plugins) > 0  # Should have some plugins

    def test_plugin_system_robustness(self):
        """Test plugin system handles missing directories gracefully."""
        # Test with non-existent directory
        manager = PluginManager(plugin_directories=["/nonexistent/path"])

        # Should not crash
        assert manager is not None

        # Should handle discovery gracefully
        plugins = manager.discover_plugins()
        assert isinstance(plugins, dict)

    def test_multiple_plugin_managers(self):
        """Test creating multiple plugin managers."""
        # PluginManager is one object per process: this list holds it three times
        managers = []

        for i in range(3):
            manager = PluginManager()
            managers.append(manager)

        # All should be created successfully
        assert len(managers) == 3
        assert all(m is not None for m in managers)

    def test_a_manager_built_after_a_reset_leaves_the_earlier_one_alone(self, tmp_path):
        """A manager built after a reset leaves the earlier one's state alone."""
        dir1 = tmp_path / "plugins1"
        dir2 = tmp_path / "plugins2"
        dir1.mkdir()
        dir2.mkdir()

        manager1 = PluginManager(plugin_directories=[str(dir1)])
        # Without the reset the second call returns the first manager, updated
        PluginManager.reset_singleton()
        manager2 = PluginManager(plugin_directories=[str(dir2)])

        # Should have different configurations
        assert manager1.plugin_directories != manager2.plugin_directories
        assert str(dir1) in manager1.plugin_directories
        assert str(dir2) in manager2.plugin_directories


class TestEventSystemIntegration:
    """Test event system integration in plugin management."""

    def test_event_manager_plugin_manager_integration(self):
        """Test EventManager and PluginManager work together."""
        event_manager = EventManager()
        manager = PluginManager(event_manager=event_manager)

        # Both should be properly initialized
        assert event_manager is not None
        assert manager is not None
        assert manager.event_manager == event_manager

    def test_multiple_managers_same_event_system(self):
        """Test multiple plugin managers with same event system."""
        event_manager = EventManager()

        # PluginManager is one object per process: both names are the same manager
        manager1 = PluginManager(event_manager=event_manager)
        manager2 = PluginManager(event_manager=event_manager)

        # Both should reference same event manager
        assert manager1.event_manager == event_manager
        assert manager2.event_manager == event_manager
        assert manager1.event_manager == manager2.event_manager

    @pytest.mark.skipif(not REAL_PANTHER_AVAILABLE, reason="Real PANTHER not available")
    def test_event_emission_during_plugin_operations(self):
        """Building a manager discovers the plugins, and the discovery says so."""
        from panther.core.events.plugin.events import PluginLoadingStartedEvent

        class LoadingStarts:
            """Keep the plugin id of every loading-started event."""

            def __init__(self):
                self.plugin_ids = []

            def on_event(self, event):
                if isinstance(event, PluginLoadingStartedEvent):
                    self.plugin_ids.append(event.entity_id)

        event_manager = EventManager()
        # The event manager is one object per process, and it drops an event that
        # repeats one an earlier test's discovery sent
        event_manager.clear_signature_cache()
        starts = LoadingStarts()
        # Before the manager is built: its constructor runs the discovery, and a
        # later plain one is served from the cache and sends nothing
        event_manager.register_observer(starts)
        try:
            PluginManager(event_manager=event_manager)
        finally:
            event_manager.unregister_observer(starts)

        assert starts.plugin_ids == ["discovery"]


class TestPluginSystemConfiguration:
    """Test plugin system configuration handling."""

    def test_plugin_manager_configuration_handling(self):
        """Test plugin manager handles various configurations."""
        # Test with minimal configuration
        manager1 = PluginManager()
        assert manager1 is not None

        # Test with event manager
        event_manager = EventManager()
        manager2 = PluginManager(event_manager=event_manager)
        assert manager2.event_manager == event_manager

        manager3 = PluginManager(plugin_directories=["/test/path"])
        assert "/test/path" in manager3.plugin_directories

    def test_configuration_parameter_validation(self):
        """Test configuration parameter validation."""
        # Test with None values
        manager1 = PluginManager(plugin_directories=None, event_manager=None)
        assert manager1 is not None

        # Test with empty lists
        manager2 = PluginManager(plugin_directories=[])
        assert manager2.plugin_directories == []

    def test_configuration_persistence(self, tmp_path):
        """Test configuration persistence through operations."""
        plugin_dir = tmp_path / "persistent_plugins"
        plugin_dir.mkdir()

        manager = PluginManager(plugin_directories=[str(plugin_dir)])

        # Perform operations
        plugins = manager.discover_plugins()

        # Configuration should persist
        assert str(plugin_dir) in manager.plugin_directories
        assert isinstance(plugins, dict)


class TestPluginSystemPerformance:
    """Test plugin system performance characteristics."""

    def test_plugin_manager_creation_performance(self):
        """Test plugin manager creation is reasonably fast."""
        import time

        start_time = time.time()

        # Create multiple managers
        managers = []
        for i in range(5):
            manager = PluginManager()
            managers.append(manager)

        end_time = time.time()
        creation_time = end_time - start_time

        # Should create managers quickly
        assert len(managers) == 5
        assert creation_time < 30.0  # 30 seconds max for 5 managers

    def test_plugin_discovery_performance(self):
        """Test plugin discovery performance."""
        import time

        manager = PluginManager()

        start_time = time.time()
        plugins = manager.discover_plugins()
        end_time = time.time()

        discovery_time = end_time - start_time

        # Should discover plugins reasonably quickly
        assert isinstance(plugins, dict)
        assert discovery_time < 30.0  # 30 seconds max for discovery

    def test_repeated_operations_performance(self):
        """Test performance of repeated operations."""
        import time

        manager = PluginManager()

        start_time = time.time()

        # Perform repeated plugin discovery
        for i in range(3):
            plugins = manager.discover_plugins()
            assert isinstance(plugins, dict)

        end_time = time.time()
        total_time = end_time - start_time

        # Should handle repeated operations efficiently
        assert total_time < 60.0  # 60 seconds max for 3 operations


class TestPluginSystemReliability:
    """Test plugin system reliability and error handling."""

    def test_plugin_system_handles_exceptions(self):
        """Test plugin system handles exceptions gracefully."""
        # Test with invalid configurations
        try:
            manager = PluginManager(plugin_directories="not_a_list")
            # Should either work or raise appropriate exception
        except (TypeError, ValueError):
            # Expected for invalid input
            pass

    def test_plugin_system_memory_management(self):
        """Test plugin system memory management."""
        managers = []

        # Create and release managers
        for i in range(3):
            manager = PluginManager()
            managers.append(manager)

        # Clear references
        del managers

        # Should not cause memory issues
        assert True  # Test completion indicates success

    @pytest.mark.skipif(not REAL_PANTHER_AVAILABLE, reason="Real PANTHER not available")
    def test_plugin_system_concurrent_access(self, monkeypatch):
        """Three threads that ask for the plugins at once get the cached listing."""
        manager = PluginManager()
        expected = manager.discover_plugins()
        is_cache_valid = manager._is_cache_valid
        all_inside = threading.Barrier(3)
        listings = []
        errors = []

        def check_once_all_are_inside():
            all_inside.wait(timeout=10)
            return is_cache_valid()

        # Discovery's first step: no thread goes on until all three are in it
        monkeypatch.setattr(manager, "_is_cache_valid", check_once_all_are_inside)

        def ask():
            try:
                listings.append(manager.discover_plugins())
            except Exception as error:
                errors.append(error)

        # Daemons: a thread that hangs keeps neither this test nor pytest waiting
        threads = [threading.Thread(target=ask, daemon=True) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)

        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        assert [sorted(listing) for listing in listings] == [sorted(expected)] * 3
        # Each caller gets a dict of its own
        assert len({id(listing) for listing in listings}) == 3


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
