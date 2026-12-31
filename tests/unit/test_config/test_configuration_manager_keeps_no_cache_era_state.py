"""ConfigurationManager caches no configuration and keeps no per-load state.

The manager once mixed in a configuration cache and kept every loaded
experiment.  Its only cache flag now reaches plugin discovery in the
process-wide PluginManager, and a load keeps just the current experiment.
"""

import gc
import weakref

import pytest

from panther.config import ConfigurationManager
from panther.plugins.plugin_manager import PluginManager

# A change-detector on purpose: a returning caching mixin turns it red, and so
# does any other change to the manager's bases or to their own bases.
MRO_NAMES = [
    "ConfigurationManager",
    "ConfigLoadingMixin",
    "ValidationOperationsMixin",
    "LoggerMixin",
    "FeatureLoggerMixin",
    "ErrorHandlerMixin",
    "object",
]


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.fixture(autouse=True)
def fresh_plugin_manager():
    """Give each test its own PluginManager, so its cache flag stays here."""
    PluginManager.reset_singleton()
    yield
    PluginManager.reset_singleton()


def _service(**protocol):
    return {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", **protocol},
    }


def _experiment(name):
    return {
        "tests": [
            {
                "name": name,
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "server": _service(role="server"),
                    "client": _service(role="client", target="server"),
                },
            }
        ]
    }


def test_the_manager_mixes_in_no_caching_class():
    names = [cls.__name__ for cls in ConfigurationManager.__mro__]

    assert names == MRO_NAMES


def test_a_second_load_lets_the_first_experiment_go():
    manager = ConfigurationManager()
    first = manager.load_experiment_config(_experiment("t1"), validate=True)
    attributes = set(vars(manager))
    first_ref = weakref.ref(first)
    del first

    second = manager.load_experiment_config(_experiment("t2"), validate=True)
    gc.collect()

    assert first_ref() is None
    assert manager.current_experiment_config is second
    assert set(vars(manager)) == attributes


def test_the_repr_names_the_plugin_discovery_cache():
    manager = ConfigurationManager(enable_cache=False)

    assert repr(manager) == (
        "ConfigurationManager(plugin_cache=disabled, auto_fix=enabled)"
    )
