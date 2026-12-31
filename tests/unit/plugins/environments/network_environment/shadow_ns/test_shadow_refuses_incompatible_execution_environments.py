"""Shadow refuses the execution environments its incompatibility list names.

ShadowNsEnvironment.prepare_environment raises a ConfigurationException that
names each declared execution environment ShadowNSConfig.incompatibility
lists, before it prepares anything or warns that it ignores enable_ipv6 or a
service's network.mtu. An environment the list does not name, or no
execution_environment at all, passes prepare_environment; a declared one is
still refused when Shadow generates its configuration, by the refusal every
declared environment meets there.
"""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.core.exceptions.fast_fail import ConfigurationException
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu import (
    GperfCpuEnvironment,
)
from panther.plugins.environments.execution_environment.gperf_heap.gperf_heap import (
    GperfHeapEnvironment,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)
from panther.plugins.environments.network_environment.base_network_environment import (
    BaseNetworkEnvironment,
)
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    ShadowNSConfig,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_ns import (
    ShadowNsEnvironment,
)


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Give each test its own process-wide EventManager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


def execution_environment(sub_type):
    """A stand-in execution environment, named for its type, that records setups."""
    env = MagicMock(name=sub_type)
    env.env_sub_type = sub_type
    return env


class RecordingHandler(logging.Handler):
    """Keeps every record a PANTHER logger emits (they do not propagate)."""

    def __init__(self):
        """Record from DEBUG up."""
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        """Keep the record."""
        self.records.append(record)

    def warnings(self):
        """Return the message of every WARNING record kept."""
        return [r.getMessage() for r in self.records if r.levelno == logging.WARNING]


def mtu_service(name, mtu):
    """A service manager whose network section sets an MTU."""
    return SimpleNamespace(
        service_name=name,
        service_config_to_test=SimpleNamespace(network=SimpleNamespace(mtu=mtu)),
    )


def shadow(tmp_path, config, declared, services=()):
    """A Shadow environment updated with the declared execution environments.

    A declared of None hands update_environment None, not a list.
    """
    env = ShadowNsEnvironment(
        config, str(tmp_path), "network_environment", "shadow_ns", EventManager()
    )
    env.update_environment(
        execution_environment=(
            None
            if declared is None
            else [execution_environment(name) for name in declared]
        ),
        global_config=None,
        plugin_manager=MagicMock(),
        services_managers=list(services),
        test_config=SimpleNamespace(name="declares execution environments"),
    )
    # As setup_environment leaves it before it calls prepare_environment
    env.output_dir = tmp_path
    return env


def warnings_while(env, call):
    """Run call with a recording handler on env's logger; return its warnings."""
    handler = RecordingHandler()
    env.logger.addHandler(handler)
    try:
        call()
    finally:
        env.logger.removeHandler(handler)
    return handler.warnings()


def refusal(env):
    """Call prepare_environment, which must raise; return the exception."""
    with patch.object(BaseNetworkEnvironment, "prepare") as base_prepare:
        with pytest.raises(ConfigurationException) as raised:
            env.prepare_environment()
    base_prepare.assert_not_called()
    return raised.value


@pytest.mark.parametrize("listed", ["strace", "gperf_cpu", "gperf_heap"])
def test_prepare_refuses_each_environment_the_default_list_names(tmp_path, listed):
    refused = refusal(shadow(tmp_path, ShadowNSConfig(), [listed]))

    message = str(refused)
    assert f"declares execution environments {listed}, " in message
    assert "the shadow_ns network environment lists as incompatible" in message
    assert "(incompatibility: strace, gperf_cpu, gperf_heap)" in message
    assert refused.context["field"] == "execution_environment"


def test_prepare_names_every_listed_environment_and_no_other(tmp_path):
    env = shadow(tmp_path, ShadowNSConfig(), ["strace", "memcheck", "gperf_heap"])

    message = str(refusal(env))

    assert "declares execution environments strace, gperf_heap, " in message
    assert "memcheck" not in message


def test_prepare_refuses_an_environment_a_custom_list_names(tmp_path):
    env = shadow(tmp_path, ShadowNSConfig(incompatibility=["gdb"]), ["gdb"])

    message = str(refusal(env))

    assert "declares execution environments gdb, " in message
    assert "(incompatibility: gdb)" in message


def test_an_unlisted_environment_passes_prepare_and_meets_the_generic_refusal(
    tmp_path,
):
    env = ShadowNsEnvironment(
        ShadowNSConfig(),
        str(tmp_path),
        "network_environment",
        "shadow_ns",
        EventManager(),
    )
    memcheck = execution_environment("memcheck")

    with pytest.raises(ConfigurationException) as raised:
        env.setup_environment(
            services_managers=[],
            test_config=SimpleNamespace(name="declares memcheck"),
            global_config=None,
            timestamp="run_timestamp",
            plugin_manager=MagicMock(),
            execution_environment=[memcheck],
        )

    message = str(raised.value)
    assert "declares execution environments memcheck, " in message
    assert "cannot apply" in message
    assert "incompatib" not in message
    assert (env.output_dir / "shadow-data").is_dir()
    memcheck.setup_environment.assert_not_called()


def test_with_nothing_declared_prepare_never_reads_the_list(tmp_path):
    env = shadow(tmp_path, ShadowNSConfig(), [])
    env.env_config_to_test = SimpleNamespace(enable_ipv6=False)

    with patch.object(BaseNetworkEnvironment, "prepare"):
        env.prepare_environment()


def test_prepare_passes_a_test_whose_execution_environment_is_none(tmp_path):
    env = shadow(tmp_path, ShadowNSConfig(), None)
    assert env.execution_environment is None

    with patch.object(BaseNetworkEnvironment, "prepare") as base_prepare:
        env.prepare_environment()
    base_prepare.assert_called_once_with()


def test_the_refusal_fires_before_the_ipv6_and_mtu_warnings(tmp_path):
    config = ShadowNSConfig(enable_ipv6=True)
    services = [mtu_service("server", 1400)]
    ipv6_warning = (
        "enable_ipv6 is ignored by the shadow_ns environment: "
        "only docker_compose enables IPv6"
    )
    mtu_warning = (
        "network.mtu (1400) of service server is ignored by the shadow_ns "
        "environment: only docker_compose sets a service MTU"
    )

    # With nothing declared, the same configuration logs both warnings.
    unrefused = shadow(tmp_path, config, [], services)
    with patch.object(BaseNetworkEnvironment, "prepare"):
        logged = warnings_while(unrefused, unrefused.prepare_environment)
    assert ipv6_warning in logged
    assert mtu_warning in logged

    refused = shadow(tmp_path, config, ["strace"], services)
    logged = warnings_while(refused, lambda: refusal(refused))
    assert not [
        warning
        for warning in logged
        if "enable_ipv6" in warning or "network.mtu" in warning
    ]


def test_the_default_list_names_the_real_execution_environment_plugins():
    assert ShadowNSConfig().incompatibility == [
        plugin.get_plugin_manifest().name
        for plugin in (StraceEnvironment, GperfCpuEnvironment, GperfHeapEnvironment)
    ]
