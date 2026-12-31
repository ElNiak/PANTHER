"""An execution environment wraps the services it selects.

Without a services list, every debugging and profiling environment wraps the
IUTs only and iterations wraps every service. A services list names the
services an environment wraps, testers included. The environments are set up
through setup_environment with the real command builder; a service is wrapped
when its pre-run commands write its wrapper file.
"""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from panther.config.core.components.builders import ExperimentBuilder
from panther.config.core.models import ProtocolRole
from panther.config.core.models.environment import ExecutionEnvironmentConfig
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.service import ImplementationConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.core.plugin_decorators import get_config_model, get_plugin_by_name
from panther.plugins.environments.execution_environment.gdb.config_schema import (
    GdbConfig,
)
from panther.plugins.environments.execution_environment.gdb.gdb import GdbEnvironment
from panther.plugins.environments.execution_environment.gperf_cpu.config_schema import (
    GperfCpuConfig,
)
from panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu import (
    GperfCpuEnvironment,
)
from panther.plugins.environments.execution_environment.gperf_heap.config_schema import (
    GperfHeapConfig,
)
from panther.plugins.environments.execution_environment.gperf_heap.gperf_heap import (
    GperfHeapEnvironment,
)
from panther.plugins.environments.execution_environment.helgrind.config_schema import (
    HelgrindConfig,
)
from panther.plugins.environments.execution_environment.helgrind.helgrind import (
    HelgrindEnvironment,
)
from panther.plugins.environments.execution_environment.iterations.config_schema import (
    IterationsConfig,
)
from panther.plugins.environments.execution_environment.iterations.iterations import (
    IterationsEnvironment,
)
from panther.plugins.environments.execution_environment.memcheck.config_schema import (
    MemcheckConfig,
)
from panther.plugins.environments.execution_environment.memcheck.memcheck import (
    MemcheckEnvironment,
)
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)

IUT = "picoquic_server"
TESTER = "ivy_client"
TIMESTAMP = "ts1"

#: Every environment that wraps IUTs only when no services list is set.
IUT_ONLY_ENVIRONMENTS = [
    ("gdb", GdbEnvironment, GdbConfig),
    ("memcheck", MemcheckEnvironment, MemcheckConfig),
    ("helgrind", HelgrindEnvironment, HelgrindConfig),
    ("strace", StraceEnvironment, StraceConfig),
    ("gperf_cpu", GperfCpuEnvironment, GperfCpuConfig),
    ("gperf_heap", GperfHeapEnvironment, GperfHeapConfig),
]
IUT_ONLY_IDS = [name for name, _, _ in IUT_ONLY_ENVIRONMENTS]


def _service(name, implementation, role):
    """Return a service manager with the attributes the environments read."""
    return SimpleNamespace(
        service_name=name,
        role=role,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=implementation),
    )


def _iut(**implementation):
    return _service(
        IUT,
        ImplementationConfig(name="picoquic", type="iut", **implementation),
        ProtocolRole.SERVER,
    )


def _tester():
    # Written as the shipped configs write it.
    return _service(
        TESTER,
        ImplementationConfig(name="panther_ivy", type="TESTERS"),
        ProtocolRole.CLIENT,
    )


def _environment(name, environment_class, config, tmp_path):
    return environment_class(
        config, str(tmp_path), "execution_environment", name, EventManager()
    )


def _set_up(env, services, caplog):
    """Set the environment up for the services and return its INFO messages.

    An environment's logger does not propagate, so caplog's handler is attached
    to it for the setup only, with the logger at INFO.
    """
    level = env.logger.level
    env.logger.setLevel(logging.INFO)
    env.logger.addHandler(caplog.handler)
    try:
        env.setup_environment(
            services_managers=services,
            test_config=MagicMock(spec=TestConfig),
            global_config=GlobalConfig(),
            timestamp=TIMESTAMP,
            plugin_manager=MagicMock(),
        )
    finally:
        env.logger.removeHandler(caplog.handler)
        env.logger.setLevel(level)
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.INFO and "does not wrap" in record.getMessage()
    ]


def _wrapped(service):
    """Say whether a pre-run command of the service writes its wrapper file."""
    write = f"cat > /app/logs/{service.service_name}_exec_env_wrappers.txt"
    return any(write in command for command in service.run_cmd["pre_run_cmds"])


@pytest.mark.parametrize(
    "name, environment_class, config_class", IUT_ONLY_ENVIRONMENTS, ids=IUT_ONLY_IDS
)
def test_without_a_services_list_the_environment_wraps_the_iut_and_not_the_tester(
    tmp_path, caplog, name, environment_class, config_class
):
    env = _environment(name, environment_class, config_class(), tmp_path)
    iut, tester = _iut(), _tester()

    skipped = _set_up(env, [iut, tester], caplog)

    assert _wrapped(iut)
    assert not _wrapped(tester)
    assert skipped == [
        f"The {name} environment does not wrap tester {TESTER}: without a "
        "services list it wraps IUTs only; list it, with the IUTs to keep, in "
        "its services list to wrap it"
    ]


@pytest.mark.parametrize(
    "name, environment_class, config_class", IUT_ONLY_ENVIRONMENTS, ids=IUT_ONLY_IDS
)
def test_a_services_list_naming_the_tester_wraps_it_and_not_the_iut(
    tmp_path, caplog, name, environment_class, config_class
):
    env = _environment(
        name, environment_class, config_class(services=[TESTER]), tmp_path
    )
    iut, tester = _iut(), _tester()

    skipped = _set_up(env, [iut, tester], caplog)

    assert _wrapped(tester)
    assert not _wrapped(iut)
    assert skipped == [
        f"The {name} environment does not wrap service {IUT}: its services list "
        "does not name it"
    ]


def test_iterations_wraps_the_iut_and_the_tester(tmp_path, caplog):
    env = _environment(
        "iterations",
        IterationsEnvironment,
        IterationsConfig(iterations=2),
        tmp_path,
    )
    iut, tester = _iut(), _tester()

    skipped = _set_up(env, [iut, tester], caplog)

    assert _wrapped(iut)
    assert _wrapped(tester)
    assert skipped == []


def test_iterations_with_a_services_list_wraps_only_the_listed_service(
    tmp_path, caplog
):
    env = _environment(
        "iterations",
        IterationsEnvironment,
        IterationsConfig(iterations=2, services=[IUT]),
        tmp_path,
    )
    iut, tester = _iut(), _tester()

    _set_up(env, [iut, tester], caplog)

    assert _wrapped(iut)
    assert not _wrapped(tester)


@pytest.mark.parametrize("spelling", ["TESTERS", "Testers"])
def test_a_tester_type_in_capitals_on_an_unvalidated_config_is_not_wrapped(
    tmp_path, caplog, spelling
):
    # A hand-built implementation keeps the type as written; the loader would
    # have lowercased it.
    env = _environment("strace", StraceEnvironment, StraceConfig(), tmp_path)
    tester = _service(TESTER, SimpleNamespace(type=spelling), ProtocolRole.CLIENT)

    skipped = _set_up(env, [tester], caplog)

    assert not _wrapped(tester)
    assert len(skipped) == 1


class _StraceThatCannotWrapTheTester(StraceEnvironment):
    """A strace whose hook refuses the tester and whose setup never asks it."""

    def is_service_compatible(self, service):
        return service.service_name != TESTER


def test_setup_leaves_out_a_selected_service_the_environment_cannot_wrap(
    tmp_path, caplog
):
    env = _environment(
        "strace",
        _StraceThatCannotWrapTheTester,
        StraceConfig(services=[IUT, TESTER]),
        tmp_path,
    )
    iut, tester = _iut(), _tester()

    skipped = _set_up(env, [iut, tester], caplog)

    assert _wrapped(iut)
    assert not _wrapped(tester)
    # The selection logged nothing: both services are listed.
    assert skipped == []


def test_a_service_set_up_alone_and_not_listed_is_skipped_without_error(
    tmp_path, caplog
):
    # Docker Compose sets an environment up once per service, so a call can
    # hold none of the listed services.
    env = _environment(
        "strace", StraceEnvironment, StraceConfig(services=[IUT]), tmp_path
    )
    tester = _tester()

    skipped = _set_up(env, [tester], caplog)

    assert not _wrapped(tester)
    assert skipped == [
        f"The strace environment does not wrap service {TESTER}: its services "
        "list does not name it"
    ]


@pytest.mark.parametrize(
    "name, environment_class, config_class",
    [
        ("gperf_cpu", GperfCpuEnvironment, GperfCpuConfig),
        ("gperf_heap", GperfHeapEnvironment, GperfHeapConfig),
    ],
    ids=["gperf_cpu", "gperf_heap"],
)
def test_a_listed_service_whose_implementation_turns_gperf_off_is_not_profiled(
    tmp_path, caplog, name, environment_class, config_class
):
    env = _environment(name, environment_class, config_class(services=[IUT]), tmp_path)
    iut = _iut(gperf_compatible=False)

    _set_up(env, [iut], caplog)

    assert not _wrapped(iut)


def _loaded_test(entry, *, before=(), **iut_implementation):
    """Return the test the experiment builder makes with one environment entry.

    ``before`` lists the entries written ahead of it. Each other keyword is one
    more field of the IUT's implementation section.
    """
    experiment = ExperimentBuilder().build(
        {
            "tests": [
                {
                    "name": "test1",
                    "network_environment": {"type": "docker_compose"},
                    "execution_environment": [*before, entry],
                    "services": {
                        IUT: {
                            "implementation": {
                                "name": "picoquic",
                                "type": "iut",
                                **iut_implementation,
                            },
                            "protocol": {
                                "name": "quic",
                                "version": "rfc9000",
                                "role": "server",
                            },
                        },
                        TESTER: {
                            "implementation": {
                                "name": "panther_ivy",
                                "type": "TESTERS",
                            },
                            "protocol": {
                                "name": "quic",
                                "version": "rfc9000",
                                "role": "client",
                                "target": IUT,
                            },
                        },
                    },
                }
            ]
        }
    )
    return experiment.tests[0]


@pytest.mark.parametrize(
    "entry, wrapped",
    [
        ({"type": "gdb"}, [IUT]),
        ({"type": "gdb", "services": [TESTER]}, [TESTER]),
    ],
    ids=["no-list", "list"],
)
def test_a_loaded_config_selects_the_services_it_names(
    tmp_path, caplog, entry, wrapped
):
    test = _loaded_test(entry)
    [loaded] = test.execution_environment
    assert getattr(loaded, "services", None) == entry.get("services")
    # Each service manager carries the service config the builder made.
    services = [_service(name, None, None) for name in (IUT, TESTER)]
    for service in services:
        service.service_config_to_test = test.services[service.service_name]

    # The plugin factory builds the plugin's own config from the entry's fields.
    env = _environment(
        "gdb", GdbEnvironment, GdbConfig(**loaded.model_dump()), tmp_path
    )

    _set_up(env, services, caplog)

    assert [s.service_name for s in services if _wrapped(s)] == wrapped


@pytest.mark.parametrize(
    "debug_compatible, wrapped",
    [(False, []), (True, [IUT])],
    ids=["off", "on-control"],
)
def test_gdb_skips_a_selected_service_whose_config_turns_debugging_off(
    tmp_path, caplog, debug_compatible, wrapped
):
    test = _loaded_test({"type": "gdb"}, debug_compatible=debug_compatible)
    [loaded] = test.execution_environment
    services = [_service(name, None, None) for name in (IUT, TESTER)]
    for service in services:
        service.service_config_to_test = test.services[service.service_name]
    env = _environment(
        "gdb", GdbEnvironment, GdbConfig(**loaded.model_dump()), tmp_path
    )

    _set_up(env, services, caplog)

    # The IUT is the only service gdb selects; its config turns gdb off, or,
    # as a control, sets debug_compatible to true and keeps it on.
    assert [s.service_name for s in services if _wrapped(s)] == wrapped
    assert "debug_compatible" in ImplementationConfig.model_fields


@pytest.mark.parametrize(
    "names",
    [None, [TESTER], [IUT, TESTER]],
    ids=["no-list", "tester", "both"],
)
def test_the_test_config_reads_what_each_environment_wraps(tmp_path, caplog, names):
    pytest.importorskip("nicegui", reason="NiceGUI (the web extra) is not installed")
    from panther.webapp.components.forms.plugin_forms import list_available_plugins

    # Loading repeats each environment's selection for the iterations order
    # check: listed after an iterations entry that runs three times and wraps
    # one service, an entry loads only if it wraps that service too. A second
    # iterations entry is refused as a repeated type whatever it wraps, so
    # iterations is read through environment_wrapping, which reads the same
    # selection. Compare that reading with what each registered environment
    # wraps once set up.
    types = [
        plugin["name"]
        for plugin in list_available_plugins(plugin_type="execution_environment")
    ]
    assert {"iterations", "memcheck", "strace", "gdb"} <= set(types)
    by_the_test_config, by_the_environment = {}, {}
    for name in types:
        entry = {"type": name}
        if name == "iterations":
            entry["iterations"] = 3  # it wraps only when it runs more than once
        if names is not None:
            entry["services"] = names
        test = _loaded_test(entry)
        by_the_test_config[name] = []
        for service_name in (IUT, TESTER):
            if name == "iterations":
                if test.environment_wrapping(service_name) is not None:
                    by_the_test_config[name].append(service_name)
                continue
            looped = {"type": "iterations", "iterations": 3, "services": [service_name]}
            try:
                _loaded_test(entry, before=[looped])
            except ValidationError:
                continue
            by_the_test_config[name].append(service_name)
        [loaded] = test.execution_environment
        environment_class = get_plugin_by_name(name, "execution_environment")[0]
        config_class = get_config_model(name, "execution_environment")
        env = _environment(
            name, environment_class, config_class(**loaded.model_dump()), tmp_path
        )
        services = [_service(service, None, None) for service in (IUT, TESTER)]
        for service in services:
            service.service_config_to_test = test.services[service.service_name]

        _set_up(env, services, caplog)

        by_the_environment[name] = [s.service_name for s in services if _wrapped(s)]

    assert by_the_test_config == by_the_environment


@pytest.mark.parametrize(
    "name, environment_class, config_class",
    [*IUT_ONLY_ENVIRONMENTS, ("iterations", IterationsEnvironment, IterationsConfig)],
    ids=[*IUT_ONLY_IDS, "iterations"],
)
def test_the_load_checks_flag_map_names_the_flag_each_environment_reads(
    tmp_path, name, environment_class, config_class
):
    # Loading (ExecutionEnvironmentConfig.compatibility_flags) and the
    # overview read this map; the environments read the flag in their hook.
    env = _environment(name, environment_class, config_class(), tmp_path)
    turned_off_by = [
        flag
        for flag in ("debug_compatible", "gperf_compatible", "shadow_compatible")
        if not env.is_service_compatible(_iut(**{flag: False}))
    ]

    expected = ExecutionEnvironmentConfig.compatibility_flags.get(name)
    assert turned_off_by == ([expected] if expected else [])
