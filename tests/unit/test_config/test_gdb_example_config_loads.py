"""The gdb example experiment config loads through load_full_config.

It needs no Docker daemon: ConfigurationManager still opens a Docker client,
and a missing daemon is only logged.
"""

from pathlib import Path

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.plugins.environments.execution_environment.gdb.config_schema import (
    GdbConfig,
)

GDB_EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "experiment-config"
    / "examples"
    / "execution_environment"
    / "gdb.yaml"
)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _load_the_example():
    _, experiment = ConfigurationManager().load_full_config(str(GDB_EXAMPLE))
    [test] = experiment.tests
    return test


def test_the_gdb_entry_reads_its_settings_from_its_own_top_level():
    test = _load_the_example()

    [entry] = test.execution_environment
    assert entry.type == "gdb"
    assert entry.gdb_binary == "/usr/bin/gdb"
    assert entry.enable_core_dumps is True
    assert entry.auto_backtrace is True
    assert "plugin_config" not in entry.model_dump()

    # The values above are also GdbConfig's defaults, so read the yaml itself: the
    # settings sit at the entry's own top level, GdbConfig reads each of them as a
    # field set from the file (not a default it falls back to), and the loaded
    # entry keeps their values.
    data = yaml.safe_load(GDB_EXAMPLE.read_text())
    raw = data["tests"][0]["execution_environment"][0]
    settings = {"gdb_binary", "enable_core_dumps", "auto_backtrace"}
    assert settings <= raw.keys()
    assert "plugin_config" not in raw
    assert settings <= GdbConfig(**raw).model_fields_set
    for key in settings:
        assert getattr(entry, key) == raw[key]


def test_the_example_pairs_a_picoquic_server_with_an_ivy_client():
    test = _load_the_example()

    assert sorted(test.services) == ["ivy_client", "picoquic_server"]
    server = test.services["picoquic_server"]
    client = test.services["ivy_client"]
    assert server.implementation.name == "picoquic"
    assert server.protocol.role == "server"
    assert client.implementation.name == "panther_ivy"
    assert client.test == "quic_server_test_stream"
    assert client.protocol.role == "client"
    assert client.protocol.target == "picoquic_server"
    assert test.network_environment.type == "docker_compose"
