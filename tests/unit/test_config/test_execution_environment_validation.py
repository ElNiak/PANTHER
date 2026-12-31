"""Each execution environment entry is validated through its plugin's config class."""

import pytest
import yaml
from pydantic import ValidationError

from panther.config import ConfigurationManager
from panther.plugins.core.plugin_decorators import get_config_model

SERVICES = {
    "server": {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
        "ports": ["4443:4443"],
    },
    "client": {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {
            "name": "quic",
            "version": "rfc9000",
            "role": "client",
            "target": "server",
        },
    },
}


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _write(tmp_path, execution_environment, network_environment=None):
    test = {
        "name": "t1",
        "network_environment": network_environment or {"type": "docker_compose"},
        "execution_environment": execution_environment,
        "services": SERVICES,
        "steps": {"wait": 5},
    }
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump({"tests": [test]}))
    return path


def _load(path):
    _, experiment = ConfigurationManager().load_full_config(str(path))
    return experiment.tests[0]


def test_a_strace_entry_gains_its_class_defaults_and_keeps_given_values(tmp_path):
    path = _write(tmp_path, [{"type": "strace", "trace_network_syscalls": True}])

    entry = _load(path).execution_environment[0]

    assert entry.type == "strace"
    assert entry.strace_binary == "/usr/bin/strace"
    assert entry.excluded_syscalls == []
    assert entry.trace_network_syscalls is True


def test_a_wrong_typed_field_fails_the_run_load(tmp_path):
    path = _write(tmp_path, [{"type": "strace", "excluded_syscalls": 5}])

    with pytest.raises(ValidationError, match="excluded_syscalls"):
        ConfigurationManager().load_full_config(str(path))


def test_a_wrong_typed_field_fails_config_validation(tmp_path):
    path = _write(tmp_path, [{"type": "strace", "excluded_syscalls": 5}])
    manager = ConfigurationManager(experiment_file=str(path))

    with pytest.raises(ValidationError, match="excluded_syscalls"):
        manager.load_and_validate_experiment_config()


def test_a_wrong_typed_network_environment_field_fails_the_same_way(tmp_path):
    path = _write(
        tmp_path,
        [{"type": "strace"}],
        network_environment={"type": "docker_compose", "deploy_timeout": "soon"},
    )

    with pytest.raises(ValidationError, match="deploy_timeout"):
        ConfigurationManager().load_full_config(str(path))


def test_a_gdb_entry_rebuilds_into_its_class_as_the_plugin_factory_does(tmp_path):
    path = _write(tmp_path, [{"type": "gdb"}])

    entry = _load(path).execution_environment[0]
    config_class = get_config_model("gdb", "execution_environment")
    rebuilt = config_class(**entry.model_dump())

    assert rebuilt.output_format == "detailed"
    assert rebuilt.gdb_binary == "/usr/bin/gdb"


def test_a_gdb_entry_adds_symbols_and_no_optimization_level_by_default(tmp_path):
    entry = _load(_write(tmp_path, [{"type": "gdb"}])).execution_environment[0]
    rebuilt = get_config_model("gdb", "execution_environment")(**entry.model_dump())

    assert (entry.debug_symbols, entry.optimization_level) == (True, None)
    assert (rebuilt.debug_symbols, rebuilt.optimization_level) == (True, None)


@pytest.mark.parametrize("level", [None, "O0", "O1", "O2", "O3", "Os", "Og"])
def test_a_gdb_optimization_level_is_null_or_one_of_six(tmp_path, level):
    path = _write(tmp_path, [{"type": "gdb", "optimization_level": level}])

    entry = _load(path).execution_environment[0]

    assert entry.optimization_level == level


@pytest.mark.parametrize("level", ["O9", "-O0", "O0 -fno-inline", ""])
def test_another_gdb_optimization_level_fails_the_load(tmp_path, level):
    path = _write(tmp_path, [{"type": "gdb", "optimization_level": level}])

    with pytest.raises(ValidationError, match="optimization_level"):
        ConfigurationManager().load_full_config(str(path))


def test_an_unregistered_type_is_kept_as_given(tmp_path):
    path = _write(tmp_path, [{"type": "no_such_env", "depth": 3}])

    entry = _load(path).execution_environment[0]

    assert entry.type == "no_such_env"
    assert entry.depth == 3
