"""Setup runs the environment's update_environment once, after its own setup.

An environment is set up through setup_environment with the real command
builder. update_environment then runs in PANTHER's own process, after the
plugin-specific setup has run, with the references the setup stored and the
services the environment selects and accepts (not every given service); when
it selects and accepts none of them, it is not called. A plugin-specific setup
that raises, or a shared setup that raises before it, ends the setup before
update_environment, and an update_environment that raises leaves the
plugin-specific setup's commands in place.
"""

import logging
import resource
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.gdb.config_schema import (
    GdbConfig,
)
from panther.plugins.environments.execution_environment.gdb.gdb import GdbEnvironment
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)

SERVICE = "server"
TIMESTAMP = "ts1"


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Leave no environment subscribed to the process-wide event manager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


def _service(implementation=None):
    """Return a service manager with the attributes the environments read."""
    return SimpleNamespace(
        service_name=SERVICE,
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(
            implementation=implementation or SimpleNamespace()
        ),
    )


def _set_up(env, services):
    """Set the environment up for the services and return the references given."""
    references = {
        "test_config": MagicMock(spec=TestConfig),
        "global_config": GlobalConfig(),
        "plugin_manager": MagicMock(),
    }
    env.setup_environment(services_managers=services, timestamp=TIMESTAMP, **references)
    return references


def _record_update_environment(monkeypatch, environment_class):
    """Replace the class's update_environment with a recorder of its calls."""
    calls = []

    def recorder(self, **kwargs):
        calls.append((self, kwargs))

    monkeypatch.setattr(environment_class, "update_environment", recorder)
    return calls


def _strace(tmp_path):
    return StraceEnvironment(
        StraceConfig(), str(tmp_path), "execution_environment", "strace", EventManager()
    )


def test_setup_runs_update_environment_once_with_the_setup_references(
    tmp_path, monkeypatch
):
    calls = _record_update_environment(monkeypatch, StraceEnvironment)
    env = _strace(tmp_path)
    service = _service()

    references = _set_up(env, [service])

    assert len(calls) == 1
    called_on, kwargs = calls[0]
    assert called_on is env
    assert sorted(kwargs) == [
        "execution_environment",
        "global_config",
        "plugin_manager",
        "services_managers",
        "test_config",
    ]
    assert kwargs["execution_environment"] == [env]
    assert kwargs["services_managers"] == [service]
    assert kwargs["test_config"] is references["test_config"]
    assert kwargs["global_config"] is references["global_config"]
    assert kwargs["plugin_manager"] is references["plugin_manager"]


def test_setup_skips_update_environment_when_no_service_is_wrapped(
    tmp_path, monkeypatch
):
    # Without a services list an environment wraps IUTs only, so a lone
    # tester leaves it nothing to wrap.
    calls = _record_update_environment(monkeypatch, StraceEnvironment)
    env = _strace(tmp_path)
    tester = _service(SimpleNamespace(type="testers"))

    _set_up(env, [tester])

    assert calls == []


def test_setup_gives_update_environment_only_the_services_it_wraps(
    tmp_path, monkeypatch
):
    # Without a services list strace wraps IUTs only: of an IUT and a tester,
    # update_environment receives the IUT alone.
    calls = _record_update_environment(monkeypatch, StraceEnvironment)
    env = _strace(tmp_path)
    iut = _service()
    tester = _service(SimpleNamespace(type="testers"))
    tester.service_name = "client"

    _set_up(env, [iut, tester])

    assert len(calls) == 1
    assert calls[0][1]["services_managers"] == [iut]


class PreRunCountingStrace(StraceEnvironment):
    """A strace environment whose update_environment records the setup's work.

    Each call records how many pre-run commands every service it receives
    already holds.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pre_run_counts = []

    def update_environment(self, **kwargs):
        self.pre_run_counts.append(
            [len(s.run_cmd["pre_run_cmds"]) for s in kwargs["services_managers"]]
        )


def test_update_environment_runs_after_the_plugin_specific_setup(tmp_path):
    env = PreRunCountingStrace(
        StraceConfig(), str(tmp_path), "execution_environment", "strace", EventManager()
    )
    service = _service()

    _set_up(env, [service])

    # The strace wrapper's pre-run commands were already in place.
    assert len(env.pre_run_counts) == 1
    (counts,) = env.pre_run_counts
    assert len(counts) == 1
    assert counts[0] > 0


def test_a_failing_plugin_specific_setup_ends_the_setup_before_update_environment(
    tmp_path, monkeypatch
):
    # A syscall name that leaves a quote open fails the command validation of
    # strace's own setup.
    calls = _record_update_environment(monkeypatch, StraceEnvironment)
    env = StraceEnvironment(
        StraceConfig(excluded_syscalls=["read'"]),
        str(tmp_path),
        "execution_environment",
        "strace",
        EventManager(),
    )

    with pytest.raises(ValueError, match="Command validation failed"):
        _set_up(env, [_service()])

    assert calls == []


class SharedSetupRefusingStrace(StraceEnvironment):
    """A strace environment whose shared setup raises."""

    def setup_execution_environment(self, *args, **kwargs):
        raise RuntimeError("shared setup refused")


def test_a_failing_shared_setup_ends_the_setup_before_update_environment(
    tmp_path, monkeypatch
):
    calls = _record_update_environment(monkeypatch, StraceEnvironment)
    env = SharedSetupRefusingStrace(
        StraceConfig(), str(tmp_path), "execution_environment", "strace", EventManager()
    )
    service = _service()

    with pytest.raises(RuntimeError, match="shared setup refused"):
        _set_up(env, [service])

    assert calls == []
    assert service.run_cmd["pre_run_cmds"] == []


class RefusingStrace(StraceEnvironment):
    """A strace environment whose update_environment raises."""

    def update_environment(self, **kwargs):
        raise RuntimeError("update refused")


def test_a_failing_update_environment_leaves_the_setups_commands_in_place(
    tmp_path, monkeypatch
):
    # A setup whose update_environment returns gives the commands and the
    # environment entry to compare with.
    _record_update_environment(monkeypatch, StraceEnvironment)
    completed = _service()
    _set_up(_strace(tmp_path), [completed])
    env = RefusingStrace(
        StraceConfig(), str(tmp_path), "execution_environment", "strace", EventManager()
    )
    service = _service()

    with pytest.raises(RuntimeError, match="update refused"):
        _set_up(env, [service])

    assert service.run_cmd["pre_run_cmds"] != []
    assert service.run_cmd == completed.run_cmd
    assert service.environments == completed.environments == {"STRACE": True}


@pytest.mark.parametrize(
    "enable_core_dumps, expected_calls",
    [
        (True, [(resource.RLIMIT_CORE, (resource.RLIM_INFINITY,) * 2)]),
        (False, []),
    ],
)
def test_gdb_setup_lifts_panthers_own_core_limit_only_with_enable_core_dumps(
    tmp_path, monkeypatch, caplog, enable_core_dumps, expected_calls
):
    # The process's real limit is never touched: setrlimit is a recorder.
    calls = []
    monkeypatch.setattr(resource, "setrlimit", lambda *args: calls.append(args))
    env = GdbEnvironment(
        GdbConfig(enable_core_dumps=enable_core_dumps),
        str(tmp_path),
        "execution_environment",
        "gdb",
        EventManager(),
    )
    # An environment's logger does not propagate, so caplog's handler is
    # attached to it for the setup only. A record is counted once even if it
    # reaches the handler twice, through this logger and through the root
    # logger, as it would if the logger propagated.
    caplog.set_level(logging.DEBUG, logger=env.logger.name)
    env.logger.addHandler(caplog.handler)
    try:
        _set_up(env, [_service()])
    finally:
        env.logger.removeHandler(caplog.handler)

    records = {id(record): record for record in caplog.records}.values()
    assert calls == expected_calls
    assert [
        record.getMessage()
        for record in records
        if record.getMessage() == "Updated environment for GDB debugging execution"
    ] == ["Updated environment for GDB debugging execution"]


def _record_setrlimit(monkeypatch):
    """Replace resource.setrlimit with a recorder; the real limit is untouched."""
    calls = []
    monkeypatch.setattr(resource, "setrlimit", lambda *args: calls.append(args))
    return calls


def _ulimit_lines(service):
    """Return the pre-run commands' lines that set the core-size limit."""
    return [
        line
        for command in service.run_cmd["pre_run_cmds"]
        for line in str(command).splitlines()
        if "ulimit" in line
    ]


def test_gdb_setup_without_the_enable_core_dumps_field_lifts_nothing(
    tmp_path, monkeypatch
):
    # A config object without the field (such as one the plugin factory
    # passes on when it finds no schema) reads as off everywhere: the setup
    # shell writes 'ulimit -c 0', and PANTHER's own limit is left alone.
    calls = _record_setrlimit(monkeypatch)
    fields = dict(GdbConfig())
    del fields["enable_core_dumps"]
    env = GdbEnvironment(
        SimpleNamespace(**fields),
        str(tmp_path),
        "execution_environment",
        "gdb",
        EventManager(),
    )
    service = _service()

    _set_up(env, [service])

    assert calls == []
    assert _ulimit_lines(service) == ["ulimit -c 0"]


def test_gdb_setup_with_the_default_config_lifts_the_core_limit_once(
    tmp_path, monkeypatch
):
    calls = _record_setrlimit(monkeypatch)
    env = GdbEnvironment(
        GdbConfig(), str(tmp_path), "execution_environment", "gdb", EventManager()
    )

    _set_up(env, [_service()])

    assert calls == [
        (resource.RLIMIT_CORE, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))
    ]
