"""A later manager changes only the plugin cache settings it names.

The plugin manager is one per process, and every configuration manager builds on
it. A caller that names neither ``enable_cache`` nor ``cache_ttl`` gets the
defaults when it is the first, and otherwise leaves both as they are.

DockerBuilder is replaced in the plugin manager's module, so no case reaches a
Docker daemon.
"""

import contextlib
import importlib.util
import threading
from unittest.mock import MagicMock

import pytest

import panther.config.core.manager as config_manager_module
import panther.plugins.plugin_manager as plugin_manager_module
from panther.config import ConfigurationManager
from panther.plugins.plugin_manager import PluginManager


@pytest.fixture(autouse=True)
def fresh_plugin_manager(monkeypatch, tmp_path):
    """Give the case a plugin manager and a HOME of its own."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(plugin_manager_module, "DockerBuilder", MagicMock())
    PluginManager.reset_singleton()
    yield
    PluginManager.reset_singleton()


def cache_settings(manager):
    """Return the cache settings of the manager and of its discovery, in turn."""
    return [
        (part.enable_cache, part.cache_ttl)
        for part in (manager, manager.plugin_discovery)
    ]


def test_the_first_manager_gets_the_defaults():
    """Built with no cache setting, the manager caches for an hour."""
    assert cache_settings(PluginManager()) == [(True, 3600)] * 2


@pytest.mark.parametrize("later", [PluginManager, ConfigurationManager])
def test_a_manager_that_names_no_setting_keeps_both(later):
    """Neither manager, built bare, resets what an earlier caller chose."""
    manager = PluginManager(enable_cache=False, cache_ttl=60)

    later()

    assert cache_settings(manager) == [(False, 60)] * 2


def test_a_manager_that_names_one_setting_keeps_the_other():
    """Each setting a later caller names is taken, and the other one stays."""
    manager = PluginManager(enable_cache=False, cache_ttl=60)

    ConfigurationManager(enable_cache=True)
    after_the_first = cache_settings(manager)
    PluginManager(cache_ttl=120)

    assert after_the_first == [(True, 60)] * 2
    assert cache_settings(manager) == [(True, 120)] * 2


def test_the_repr_gives_the_shared_managers_setting():
    """A configuration manager's repr follows a later change of the setting."""
    manager = ConfigurationManager()
    shown = [repr(manager)]
    PluginManager(enable_cache=False)
    shown.append(repr(manager))
    PluginManager(enable_cache=True)
    shown.append(repr(manager))
    manager.plugin_discovery = None
    shown.append(repr(manager))

    assert shown == [
        f"ConfigurationManager(plugin_cache={setting}, auto_fix=enabled)"
        for setting in ("enabled", "disabled", "enabled", "disabled")
    ]


def test_two_first_calls_get_one_configuration_manager():
    """Threads that ask for the global manager together get the same one.

    The module is loaded a second time under another name, so the process's own
    global manager stays as it is. Its manager class is replaced by one that lets
    the threads build together and end one after the other. The wait for the
    other build is short: that thread may be waiting for this one.
    """
    spec = importlib.util.spec_from_file_location(
        "panther.config.core.manager_loaded_again", config_manager_module.__file__
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    both_build, one_answered = threading.Barrier(2), threading.Event()

    class SlowManager:
        def __init__(self):
            with contextlib.suppress(threading.BrokenBarrierError):
                if both_build.wait(timeout=1):
                    one_answered.wait(timeout=30)

    module.ConfigurationManager = SlowManager
    together = threading.Barrier(2)
    got = []

    def ask():
        together.wait(timeout=30)
        got.append(module.get_config_manager())
        one_answered.set()

    threads = [threading.Thread(target=ask, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(got) == 2
    assert got[0] is got[1]
    assert module.get_config_manager() is got[0]
