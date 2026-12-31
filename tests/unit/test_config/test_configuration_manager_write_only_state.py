"""ConfigurationManager keeps no write-only state.

Validation results reach callers through the validate_* return values; the
manager keeps no write-only dictionary of them. The manager takes no metrics
collector: a load keeps its duration, which panther run records on its own
collector.
"""

from types import SimpleNamespace

import pytest

from panther.config import ConfigurationManager
from panther.config.core.mixins import config_loading
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.plugins.plugin_manager import PluginManager

TWO_SERVICE_YAML = """tests:
  - name: t1
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: server
      client:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: client
          target: server
"""


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.fixture(autouse=True)
def fresh_singletons():
    """Leave no process-wide PluginManager or DockerBuilder behind this file."""
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()
    yield
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()


def test_a_loaded_manager_has_no_validation_results(tmp_path):
    config_file = tmp_path / "experiment.yaml"
    config_file.write_text(TWO_SERVICE_YAML)
    manager = ConfigurationManager()

    manager.load_full_config(str(config_file))

    with pytest.raises(AttributeError):
        manager.validation_results


def test_the_manager_takes_no_metrics_collector():
    with pytest.raises(TypeError):
        ConfigurationManager(metrics_collector=None)


def test_a_load_keeps_its_duration(tmp_path, monkeypatch):
    config_file = tmp_path / "experiment.yaml"
    config_file.write_text(TWO_SERVICE_YAML)
    manager = ConfigurationManager()

    clock = iter([10.0, 12.5])
    monkeypatch.setattr(
        config_loading, "time", SimpleNamespace(perf_counter=lambda: next(clock))
    )

    manager.load_full_config(str(config_file))

    assert manager.config_load_durations == [2.5]


def test_a_refused_load_keeps_no_duration(tmp_path):
    config_file = tmp_path / "experiment.yaml"
    config_file.write_text("logging:\n  level: BOGUS\n" + TWO_SERVICE_YAML)
    manager = ConfigurationManager()

    with pytest.raises(ValueError):
        manager.load_full_config(str(config_file))

    assert manager.config_load_durations == []
