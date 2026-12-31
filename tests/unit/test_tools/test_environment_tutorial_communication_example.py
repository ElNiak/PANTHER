"""The environment tutorial's communication example runs as it is written.

The tutorial's integration step writes ``communication_example.py``, whose two
environment plugins share data through PANTHER's event manager. The file is
imported, its class is built, its demo is run, and the linters read it. The event
manager only logs an error an observer raises, and drops an exact copy of an
event it has seen, so the demo is judged by what each plugin holds at its end,
by the manager's error count, and by a second run in the same process.
"""

import importlib.util
import inspect
import os
import subprocess
import sys

import pytest

from panther.config.core.models import EnvironmentConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.environment_interface import IEnvironmentPlugin
from panther.tools.plugins.environments.tutorials.tutorial import (
    EnvironmentPluginTutorial,
)


@pytest.fixture
def example_path(tmp_path):
    """Write the integration examples and return the communication one's path."""
    EnvironmentPluginTutorial(output_dir=tmp_path / "out").integration_tutorial()
    return tmp_path / "out" / "integration_example" / "communication_example.py"


@pytest.fixture
def example(example_path):
    """Import the generated example."""
    spec = importlib.util.spec_from_file_location("communication_example", example_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def event_manager():
    """Give the case an event manager of its own."""
    EventManager.reset_instance()
    yield EventManager.get_instance()
    EventManager.reset_instance()


def shared_by_both():
    """Return what each plugin of the demo holds at its end."""
    return {
        "kind_of_example_network": "network_environment",
        "kind_of_example_profiler": "execution_environment",
        "service_test_service": {
            "service_name": "test_service",
            "environment": "example_network",
            "endpoint": None,
            "ports": ["80:8080", "443:8443"],
            "deployment_details": {},
        },
        "latest_analysis": {"cpu_usage": 85.3, "memory_usage": 512},
    }


def test_the_class_is_built_as_the_environment_interface_asks(
    example, event_manager, tmp_path
):
    """The class has no abstract method left and takes the interface's arguments."""
    plugin_class = example.CommunicatingEnvironment

    environment = plugin_class(
        env_config_to_test=EnvironmentConfig(type="probe"),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="probe",
        event_manager=event_manager,
    )

    assert isinstance(environment, IEnvironmentPlugin)
    assert list(inspect.signature(plugin_class).parameters) == list(
        inspect.signature(IEnvironmentPlugin).parameters
    )


def test_both_plugins_of_the_demo_hold_what_each_shared(
    example, event_manager, tmp_path, monkeypatch
):
    """Each plugin holds both plugins' data, no observer failed, no file is written."""
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.chdir(empty)

    held = example.demonstrate_plugin_communication()

    assert held == {
        "example_network": shared_by_both(),
        "example_profiler": shared_by_both(),
    }
    assert event_manager.metrics["errors"] == 0
    assert list(empty.iterdir()) == []


def test_the_demo_leaves_no_observer_registered(example, event_manager):
    """Tearing the plugins down unregisters each one's observer."""
    example.demonstrate_plugin_communication()

    assert not [
        entry for entries in event_manager.observers.values() for entry in entries
    ]
    assert event_manager.global_observers == []


def test_a_second_run_in_one_process_shares_the_same(example, event_manager):
    """The second run's events are not dropped as copies of the first run's."""
    first = example.demonstrate_plugin_communication()

    assert example.demonstrate_plugin_communication() == first


def test_the_file_run_as_a_script_prints_what_each_plugin_holds(example_path):
    """``python communication_example.py`` ends well and names the shared data."""
    result = subprocess.run(
        [sys.executable, str(example_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    for line in ("example_network holds:", "example_profiler holds:"):
        assert line in result.stdout
    assert result.stdout.count("  latest_analysis: {'cpu_usage': 85.3") == 2


@pytest.mark.parametrize(
    "check",
    [
        ("flake8", "--isolated"),
        ("black", "--check"),
        ("isort", "--check-only", "--profile", "black"),
    ],
    ids=["flake8", "black", "isort"],
)
def test_the_linters_find_nothing_in_the_file(example_path, check, tmp_path):
    """The example is clean under flake8's own defaults and the project's format."""
    # The linters come with the optional lint extra
    pytest.importorskip(check[0])

    result = subprocess.run(
        [sys.executable, "-m", *check, str(example_path)],
        # black keeps a cache, by default in the user's home folder
        env={**os.environ, "BLACK_CACHE_DIR": str(tmp_path / "cache")},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stdout + result.stderr
