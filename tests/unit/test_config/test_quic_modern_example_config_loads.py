"""The modern QUIC example config loads through load_full_config.

It needs no Docker daemon: ConfigurationManager still opens a Docker client,
and a missing daemon is only logged.
"""

import re
import shlex
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

import panther
from panther.config import ConfigurationManager
from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig as ExperimentTestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.service import ServiceConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.memcheck.config_schema import (
    MemcheckConfig,
)
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)

QUIC_MODERN = (
    Path(__file__).resolve().parents[3]
    / "experiment-config"
    / "protocols"
    / "quic"
    / "experiment_config_quic_modern.yaml"
)
# The panther_ivy submodule's config schema, in the package the loader imports;
# a checkout without the submodule has an empty panther_ivy folder.
IVY_SCHEMA = (
    Path(panther.__file__).resolve().parent
    / "plugins"
    / "services"
    / "testers"
    / "panther_ivy"
    / "config_schema.py"
)
PLUGIN_MODELS = {"strace": StraceConfig, "memcheck": MemcheckConfig}
STRACE_TEST = "picoquic Server and quinn Client under strace"
# The background monitor's keys the strace test's network_environment sets.
MONITORING_KEYS = {
    "enable_background_monitoring": True,
    "monitoring_interval_seconds": 10,
    "failure_threshold_count": 2,
}
SERVICE = "server"
TIMESTAMP = "ts1"
LOG_FILE = f"/app/logs/{SERVICE}_strace_log_{TIMESTAMP}.log"
WRAPPER_WRITE = re.compile(
    r"cat > /app/logs/" + SERVICE + r"_exec_env_wrappers\.txt << 'EOF'\n(.*?)\nEOF",
    re.S,
)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _raw_entries():
    """Yield each test's execution-environment entries as the file writes them."""
    data = yaml.safe_load(QUIC_MODERN.read_text())
    for test in data["tests"]:
        yield test["name"], test["execution_environment"]


def test_the_file_loads_with_one_execution_environment_per_test():
    _, experiment = ConfigurationManager().load_full_config(str(QUIC_MODERN))

    loaded = {
        test.name: [entry.type for entry in test.execution_environment]
        for test in experiment.tests
    }
    assert loaded == {
        "picoquic Server and quinn Client under strace": ["strace"],
        "quic-go Server and Ivy Client under memcheck": ["memcheck"],
    }


def test_no_plugin_config_block_is_left_and_the_monitoring_keys_are_loaded():
    # Nothing reads a plugin_config block: the loader keeps it as an unread extra.
    # The file sets the background monitor's keys at network_environment's top
    # level, where the network environment's model declares them.
    data = yaml.safe_load(QUIC_MODERN.read_text())
    for test in data["tests"]:
        assert "plugin_config" not in test["network_environment"], test["name"]
        for name, service in test["services"].items():
            assert "plugin_config" not in service, (test["name"], name)
    # The file writes all three keys, the two whose values equal the loaded
    # defaults included, so the loaded values below are the file's own.
    # The types are compared too: the loader takes 1 for True and 10.0 for 10,
    # so the loaded values below cannot tell them apart.
    raw_network = {test["name"]: test["network_environment"] for test in data["tests"]}[
        STRACE_TEST
    ]
    assert {
        key: (type(raw_network.get(key)), raw_network.get(key))
        for key in MONITORING_KEYS
    } == {key: (type(value), value) for key, value in MONITORING_KEYS.items()}

    _, experiment = ConfigurationManager().load_full_config(str(QUIC_MODERN))

    extras = {
        test.name: {
            "network": sorted(test.network_environment.model_extra or {}),
            "services": {
                name: sorted(service.model_extra or {})
                for name, service in test.services.items()
            },
        }
        for test in experiment.tests
    }
    for test_name, extra in extras.items():
        assert "plugin_config" not in extra["network"], test_name
        for name, keys in extra["services"].items():
            assert "plugin_config" not in keys, (test_name, name)
    assert [sorted(extra["services"]) for extra in extras.values()] == [
        ["picoquic_server", "quinn_client"],
        ["ivy_client", "quic_go_server"],
    ]
    # The three IUT plugins live in this repository, so each loads as its own
    # model, whose only extra is 'name'. So must the Ivy client when the
    # panther_ivy submodule's config schema is checked out: a schema that is
    # there but fails to import would otherwise fall back to the generic
    # service model without a sound. Without the submodule the Ivy client
    # loads as the generic service model, which keeps more keys as extras.
    services = {
        name: service
        for test in experiment.tests
        for name, service in test.services.items()
    }
    ivy_model = type(services["ivy_client"])
    expected = {
        "picoquic_server": ["name"],
        "quinn_client": ["name"],
        "quic_go_server": ["name"],
    }
    if IVY_SCHEMA.is_file():
        assert (ivy_model.__module__, ivy_model.__name__) == (
            "panther.plugins.services.testers.panther_ivy.config_schema",
            "PantherIvyConfig",
        ), ivy_model
        expected["ivy_client"] = ["name"]
    else:
        assert ivy_model is ServiceConfig, ivy_model
    assert {
        name: keys
        for extra in extras.values()
        for name, keys in extra["services"].items()
        if name in expected
    } == expected
    network = {test.name: test for test in experiment.tests}[
        STRACE_TEST
    ].network_environment
    assert network.failure_threshold_count == 2
    assert network.enable_background_monitoring is True
    assert network.monitoring_interval_seconds == 10


def test_every_execution_environment_key_is_a_field_of_its_plugins_own_model():
    # The loaded entry is a generic ExecutionEnvironmentConfig that keeps unknown keys
    # as extras, so read the yaml itself and build each plugin's own model from it:
    # every key the file writes must be a declared field of the plugin's own model.
    # The wrapper tests below read what strace makes of them.
    seen = []
    for test_name, entries in _raw_entries():
        assert isinstance(entries, list), test_name
        for entry in entries:
            assert "plugin_config" not in entry, test_name
            model = PLUGIN_MODELS[entry["type"]]
            config = model(**entry)
            keys = set(entry)
            assert keys <= set(model.model_fields), (test_name, keys)
            assert not config.model_extra, (test_name, config.model_extra)
            assert keys <= config.model_fields_set, (test_name, keys)
            for key in keys - {"type"}:
                assert getattr(config, key) == entry[key], (test_name, key)
            seen.append(entry["type"])
    assert seen == ["strace", "memcheck"]


def test_the_strace_and_memcheck_settings_are_the_ones_the_file_means():
    entries = dict(_raw_entries())
    [strace] = entries["picoquic Server and quinn Client under strace"]
    [memcheck] = entries["quic-go Server and Ivy Client under memcheck"]

    strace_config = StraceConfig(**strace)
    assert strace_config.trace_network_syscalls is True
    assert strace_config.trace_all_syscalls is False
    assert strace_config.string_limit == 64

    memcheck_config = MemcheckConfig(**memcheck)
    assert memcheck_config.leak_check == "full"
    assert memcheck_config.show_reachable == "no"
    assert memcheck_config.track_origins is True


# Copied from _strace_options in
# tests/unit/plugins/environments/execution_environment/strace/test_strace.py;
# change both together.
def _strace_wrapper_options(entry, tmp_path):
    """Set strace up for one service from an entry, through setup_environment.

    Returns the options between the output file and the "--" of the wrapper the
    pre-run commands write to the service's wrapper file, split as a shell would.
    """
    env = StraceEnvironment(
        entry,
        str(tmp_path),
        "execution_environment",
        "strace",
        EventManager(),
        target_platform="linux/arm64",
    )
    service = SimpleNamespace(
        service_name=SERVICE,
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
    )
    env.setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=ExperimentTestConfig),
        global_config=GlobalConfig(),
        timestamp=TIMESTAMP,
        plugin_manager=MagicMock(),
    )
    [wrapper] = [
        match.group(1)
        for command in service.run_cmd["pre_run_cmds"]
        for match in WRAPPER_WRITE.finditer(command)
    ]
    argv = shlex.split(wrapper)
    assert argv[:3] == ["/usr/bin/strace", "-o", LOG_FILE]
    assert argv[-2:] == ["--", "$@"]
    return argv[3:-2]


def test_the_loaded_strace_entry_traces_the_network_class_and_read_write(tmp_path):
    # Feed the plugin the entry the loader returns, not a model built from the yaml,
    # so the keys must reach strace through the runtime's own path.
    _, experiment = ConfigurationManager().load_full_config(str(QUIC_MODERN))
    [entry] = {test.name: test for test in experiment.tests}[
        STRACE_TEST
    ].execution_environment
    assert entry.type == "strace"

    options = _strace_wrapper_options(entry, tmp_path)

    assert options[-4:] == [
        "-s",
        "64",
        "-e",
        "trace=network,read,write,send,recv,connect,bind,listen,accept",
    ]


def test_the_loaded_strace_entry_prints_verbose_structures(tmp_path):
    # The file sets output_format verbose, which passes strace's -v: each
    # started program's environment is printed, values cut at the string limit.
    _, experiment = ConfigurationManager().load_full_config(str(QUIC_MODERN))
    [entry] = {test.name: test for test in experiment.tests}[
        STRACE_TEST
    ].execution_environment

    options = _strace_wrapper_options(entry, tmp_path)

    assert entry.output_format == "verbose"
    assert options == [
        "-v",
        "-tt",
        "-yy",
        "-f",
        "-s",
        "64",
        "-e",
        "trace=network,read,write,send,recv,connect,bind,listen,accept",
    ]
