"""Tests for config schema registry: PluginManifest.config_model and auto-discovery."""

from unittest.mock import patch

import pytest

from panther.config.core.base import BaseConfig
from panther.config.core.models.service import ServiceConfig
from panther.plugins.core.plugin_decorators import (
    _discover_sibling_config_model,
    clear_decorated_plugins,
    get_all_config_models,
    get_config_model,
    get_decorated_plugins,
    get_plugin_by_name,
    register_plugin,
    restore_decorated_plugins,
)
from panther.plugins.core.structures.plugin_manifest import PluginManifest
from panther.plugins.core.structures.plugin_type import PluginType


class TestPluginManifestConfigModel:
    """Test that PluginManifest supports config_model field."""

    def test_config_model_defaults_to_none(self):
        manifest = PluginManifest(name="test", version="1.0.0", type=PluginType.IUT)
        assert manifest.config_model is None

    def test_config_model_can_be_set(self):
        class FakeConfig(BaseConfig):
            type: str = "iut"

        manifest = PluginManifest(name="test", version="1.0.0", type=PluginType.IUT)
        manifest.config_model = FakeConfig
        assert manifest.config_model is FakeConfig

    def test_config_model_not_in_to_dict(self):
        """config_model is runtime-only and should NOT appear in serialized dict."""
        manifest = PluginManifest(name="test", version="1.0.0", type=PluginType.IUT)
        d = manifest.to_dict()
        assert "config_model" not in d


class TestDiscoverSiblingConfigModel:
    """Test _discover_sibling_config_model auto-discovery."""

    def test_returns_none_when_no_config_schema_module(self):
        """If the sibling config_schema module doesn't exist, returns None."""

        class FakeClass:
            __module__ = "some.fake.module"

        result = _discover_sibling_config_model(FakeClass)
        assert result is None

    def test_returns_none_for_module_without_dots(self):
        """Module name without dots should return None (no package)."""

        class FakeClass:
            __module__ = "standalone"

        result = _discover_sibling_config_model(FakeClass)
        assert result is None

    def test_discovers_config_class_from_real_plugin(self):
        """Test discovery using a real plugin module."""
        try:
            from panther.plugins.services.iut.quic.picoquic.config_schema import (
                PicoquicConfig,
            )
            from panther.plugins.services.iut.quic.picoquic.picoquic_service_manager import (
                PicoquicServiceManager,
            )

            result = _discover_sibling_config_model(PicoquicServiceManager)
            assert result is PicoquicConfig
        except ImportError:
            pytest.skip("Picoquic plugin not available")

    def test_skips_base_plugin_config(self):
        """Should not return BaseConfig itself."""
        import types

        fake_module = types.ModuleType("fake.config_schema")
        fake_module.BaseConfig = BaseConfig

        class FakeClass:
            __module__ = "fake.manager"

        with patch("importlib.import_module", return_value=fake_module):
            result = _discover_sibling_config_model(FakeClass)
            assert result is None


class TestRegistryLookupFunctions:
    """Test get_config_model and get_all_config_models."""

    @pytest.fixture(autouse=True)
    def _clean_registry(self):
        """Empty the global registry for each test, then restore what it held.

        Clearing without restoring left later tests in the same process with no
        registered plugin, so a load found no plugin's config model.
        """
        saved = get_decorated_plugins()
        clear_decorated_plugins()
        yield
        restore_decorated_plugins(saved)

    def test_get_config_model_returns_none_for_unknown(self):
        assert get_config_model("nonexistent_plugin") is None

    def test_get_all_config_models_empty_registry(self):
        assert get_all_config_models() == {}

    def test_register_plugin_populates_config_model(self):
        """Verify @register_plugin populates manifest.config_model via auto-discovery."""

        class FakeConfig(ServiceConfig):
            type: str = "iut"

        with patch(
            "panther.plugins.core.plugin_decorators._discover_sibling_config_model",
            return_value=FakeConfig,
        ):

            @register_plugin(plugin_type=PluginType.IUT, name="test_plugin")
            class TestManager:
                pass

        result = get_config_model("test_plugin")
        assert result is FakeConfig

    def test_get_all_config_models_returns_populated_entries(self):
        class FakeConfig(ServiceConfig):
            type: str = "iut"

        with patch(
            "panther.plugins.core.plugin_decorators._discover_sibling_config_model",
            return_value=FakeConfig,
        ):

            @register_plugin(plugin_type=PluginType.IUT, name="test_plugin_2")
            class TestManager2:
                pass

        models = get_all_config_models()
        assert "test_plugin_2" in models
        assert models["test_plugin_2"] is FakeConfig

    def test_restore_puts_back_exactly_the_snapshot(self):
        """Restoring replaces the registry's entries.

        An entry added since the snapshot goes, one replaced since gets its
        snapshot value back, and one removed since comes back. The registry
        copies the snapshot's entries, so clearing it leaves the caller's
        snapshot whole.
        """

        @register_plugin(plugin_type=PluginType.IUT, name="kept_plugin")
        class KeptManager:
            pass

        snapshot = get_decorated_plugins()
        expected = dict(snapshot)

        @register_plugin(plugin_type=PluginType.IUT, name="later_plugin")
        class LaterManager:
            pass

        @register_plugin(plugin_type=PluginType.IUT, name="kept_plugin")
        class ReplacingManager:
            pass

        assert get_plugin_by_name("kept_plugin")[0] is ReplacingManager

        restore_decorated_plugins(snapshot)
        assert get_decorated_plugins() == expected
        assert get_plugin_by_name("kept_plugin")[0] is KeptManager

        clear_decorated_plugins()
        assert snapshot == expected, "the restore aliased the caller's snapshot"
        restore_decorated_plugins(snapshot)
        assert get_decorated_plugins() == expected


class TestDiscoverySiblingEdgeCases:
    """Test _discover_sibling_config_model edge cases (I3, I4)."""

    def test_returns_none_for_dotless_module(self):
        """Module without dots should be handled gracefully (I4)."""

        class FakeClass:
            __module__ = "standalone"

        result = _discover_sibling_config_model(FakeClass)
        assert result is None

    def test_skips_intermediate_base_classes(self):
        """Should skip known base classes like ServiceConfig (I3).

        Uses attribute name 'AAAServiceConfig' to ensure it sorts
        before the concrete class, exposing the bug if base filtering is missing.
        """
        import types

        class MyConcreteConfig(ServiceConfig):
            """The real config class."""

            type: str = "iut"

        fake_module = types.ModuleType("fake.config_schema")
        # Name sorts before MyConcreteConfig — without base_names filter,
        # ServiceConfig would be returned first
        fake_module.AAAServiceConfig = ServiceConfig
        fake_module.MyConcreteConfig = MyConcreteConfig

        class FakeClass:
            __module__ = "fake.manager"

        with patch("importlib.import_module", return_value=fake_module):
            result = _discover_sibling_config_model(FakeClass)
            assert result is MyConcreteConfig
