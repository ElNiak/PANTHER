"""gdb's teardown puts back the core-size limit its setup lifted.

With enable_core_dumps, gdb's setup lifts PANTHER's own core-size limit; the
test case's teardown, which calls each environment's teardown_environment,
puts the replaced limit back, so a later test in the same process starts from
it. Where the hard limit cannot be raised, the lift is that of the soft limit to
the hard one. The process's real limit is never touched: resource.getrlimit and
resource.setrlimit read and write a fake limit, installed after the folder's
fixture that turns setrlimit into a no-op.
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

START = (0, resource.RLIM_INFINITY)
LIFTED = (resource.RLIM_INFINITY, resource.RLIM_INFINITY)
# A finite hard limit, and the soft limit raised to it.
FINITE = (0, 1024)
SOFT_LIFTED = (1024, 1024)


class FakeCoreLimit:
    """A core-size limit that setrlimit writes and getrlimit reads.

    With privileged False it refuses, as the kernel does without
    CAP_SYS_RESOURCE, a hard limit above the current one; with refuse True it
    refuses every limit.
    """

    def __init__(self):
        self.current = START
        self.set_calls = []
        self.privileged = True
        self.refuse = False

    def getrlimit(self, which):
        assert which == resource.RLIMIT_CORE
        return self.current

    def setrlimit(self, which, limits):
        assert which == resource.RLIMIT_CORE
        self.set_calls.append(tuple(limits))
        # RLIM_INFINITY is -1 on Linux, so the hard limits are ranked here.
        [asked, held] = [
            float("inf") if hard == resource.RLIM_INFINITY else hard
            for hard in (limits[1], self.current[1])
        ]
        if self.refuse or (asked > held and not self.privileged):
            raise ValueError("not allowed to raise maximum limit")
        self.current = tuple(limits)


@pytest.fixture(autouse=True)
def core_limit(monkeypatch):
    """Replace the process's core-size limit with a fake one."""
    fake = FakeCoreLimit()
    monkeypatch.setattr(resource, "getrlimit", fake.getrlimit)
    monkeypatch.setattr(resource, "setrlimit", fake.setrlimit)
    return fake


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Leave no environment subscribed to the process-wide event manager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


def _set_up(env, service_name="server"):
    """Set the gdb environment up for one IUT service, as compose does."""
    service = SimpleNamespace(
        service_name=service_name,
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
    )
    env.setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp="ts1",
        plugin_manager=MagicMock(),
    )


def _environment(tmp_path, enable_core_dumps):
    """Return a gdb environment that is not set up yet."""
    return GdbEnvironment(
        GdbConfig(enable_core_dumps=enable_core_dumps),
        str(tmp_path),
        "execution_environment",
        "gdb",
        EventManager(),
    )


def _gdb(tmp_path, enable_core_dumps):
    """Return a gdb environment set up for one IUT service."""
    env = _environment(tmp_path, enable_core_dumps)
    _set_up(env)
    return env


def test_teardown_puts_back_the_core_limit_the_setup_lifted(
    tmp_path, core_limit, caplog
):
    env = _gdb(tmp_path, enable_core_dumps=True)
    assert core_limit.current == LIFTED
    # The environment's logger does not propagate, so caplog's handler is
    # attached to it for the teardown only; caplog puts its level back. If the
    # logger propagated, the setup's records would reach caplog through the
    # root logger, so they are cleared first, and a teardown record that
    # reaches the handler twice, through this logger and through the root
    # logger, is counted once.
    caplog.set_level(logging.DEBUG, logger=env.logger.name)
    caplog.clear()
    env.logger.addHandler(caplog.handler)
    try:
        env.teardown_environment()
    finally:
        env.logger.removeHandler(caplog.handler)

    records = {id(record): record for record in caplog.records}.values()
    assert core_limit.current == START
    assert core_limit.set_calls == [LIFTED, START]
    assert [
        (record.levelno, record.getMessage())
        for record in records
        if record.name == env.logger.name
    ] == [(logging.DEBUG, f"Restored the core dump size limit to {START}")]


def test_teardown_puts_back_a_finite_hard_limit_too(tmp_path, core_limit):
    # A process allowed to raise its hard limit (root, or CAP_SYS_RESOURCE)
    # lifts a finite hard limit too; teardown puts both values back.
    core_limit.current = (0, 1024)
    env = _gdb(tmp_path, enable_core_dumps=True)
    assert core_limit.current == LIFTED

    env.teardown_environment()

    assert core_limit.current == (0, 1024)
    assert core_limit.set_calls == [LIFTED, (0, 1024)]


def test_a_later_setup_without_core_dumps_starts_from_the_original_limit(
    tmp_path, core_limit
):
    _gdb(tmp_path / "first", enable_core_dumps=True).teardown_environment()

    _gdb(tmp_path / "second", enable_core_dumps=False)

    assert core_limit.current == START


@pytest.mark.parametrize("first_torn_down", [0, 1])
def test_two_gdb_environments_in_one_test_end_at_the_original_limit(
    tmp_path, core_limit, first_torn_down
):
    envs = [
        _gdb(tmp_path / "a", enable_core_dumps=True),
        _gdb(tmp_path / "b", enable_core_dumps=True),
    ]

    envs[first_torn_down].teardown_environment()
    envs[1 - first_torn_down].teardown_environment()

    assert core_limit.current == START
    # The environment that found the limit lifted sets nothing at teardown.
    assert core_limit.set_calls == [LIFTED, LIFTED, START]


def test_one_environment_set_up_for_two_services_ends_at_the_original_limit(
    tmp_path, core_limit
):
    # The network environment sets an execution environment up once per
    # service; the second setup finds the limit already lifted, and the
    # environment keeps the limit from before the first.
    env = _gdb(tmp_path, enable_core_dumps=True)
    _set_up(env, service_name="client")

    env.teardown_environment()

    assert core_limit.current == START


def test_teardown_after_a_setup_without_core_dumps_sets_nothing(tmp_path, core_limit):
    _gdb(tmp_path, enable_core_dumps=False).teardown_environment()

    assert core_limit.set_calls == []
    assert core_limit.current == START


def test_a_hard_limit_that_cannot_be_raised_gets_the_soft_one_lifted_to_it(
    tmp_path, core_limit
):
    core_limit.current = FINITE
    core_limit.privileged = False
    env = _gdb(tmp_path, enable_core_dumps=True)
    assert core_limit.current == SOFT_LIFTED

    env.teardown_environment()

    assert core_limit.set_calls == [LIFTED, SOFT_LIFTED, FINITE]
    assert core_limit.current == FINITE


@pytest.mark.parametrize("first_torn_down", [0, 1])
def test_two_environments_and_two_services_put_back_a_finite_hard_limit_once(
    tmp_path, core_limit, first_torn_down
):
    core_limit.current = FINITE
    core_limit.privileged = False
    envs = [
        _gdb(tmp_path / "a", enable_core_dumps=True),
        _gdb(tmp_path / "b", enable_core_dumps=True),
    ]
    for env in envs:
        _set_up(env, service_name="client")
    assert core_limit.current == SOFT_LIFTED
    core_limit.set_calls.clear()

    envs[first_torn_down].teardown_environment()
    envs[1 - first_torn_down].teardown_environment()

    assert core_limit.set_calls == [FINITE]
    assert core_limit.current == FINITE


def test_a_soft_limit_already_at_the_hard_one_stays_after_the_teardown(
    tmp_path, core_limit
):
    core_limit.current = SOFT_LIFTED
    core_limit.privileged = False
    env = _gdb(tmp_path, enable_core_dumps=True)

    env.teardown_environment()

    assert core_limit.set_calls == [LIFTED, SOFT_LIFTED]
    assert core_limit.current == SOFT_LIFTED


def test_teardown_leaves_a_limit_changed_since_the_soft_limits_lift(
    tmp_path, core_limit
):
    core_limit.current = FINITE
    core_limit.privileged = False
    env = _gdb(tmp_path, enable_core_dumps=True)
    core_limit.current = (512, 1024)

    env.teardown_environment()

    assert core_limit.set_calls == [LIFTED, SOFT_LIFTED]
    assert core_limit.current == (512, 1024)


def test_teardown_after_two_refused_lifts_sets_nothing_more(tmp_path, core_limit):
    core_limit.current = FINITE
    core_limit.refuse = True
    env = _gdb(tmp_path, enable_core_dumps=True)

    env.teardown_environment()

    assert core_limit.set_calls == [LIFTED, SOFT_LIFTED]
    assert core_limit.current == FINITE


def test_two_refused_lifts_keep_no_limit_to_put_back(tmp_path, core_limit):
    core_limit.current = FINITE
    core_limit.refuse = True
    env = _gdb(tmp_path, enable_core_dumps=True)
    # Something else lifts the limit before the teardown.
    core_limit.refuse = False
    core_limit.current = SOFT_LIFTED

    env.teardown_environment()

    assert core_limit.set_calls == [LIFTED, SOFT_LIFTED]
    assert core_limit.current == SOFT_LIFTED


@pytest.mark.parametrize(
    "start, privileged",
    [
        pytest.param(START, True, id="unlimited"),
        pytest.param(FINITE, False, id="soft-limit-only"),
    ],
)
def test_ctrl_c_while_the_lift_is_logged_leaves_the_limit_to_put_back(
    tmp_path, core_limit, monkeypatch, start, privileged
):
    core_limit.current = start
    core_limit.privileged = privileged
    env = _environment(tmp_path, enable_core_dumps=True)
    logged = env.logger.debug

    def interrupted(message, *args, **kwargs):
        if core_limit.current != start:
            raise KeyboardInterrupt
        logged(message, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(env.logger, "debug", interrupted)
        with pytest.raises(KeyboardInterrupt):
            _set_up(env)
    assert core_limit.current != start

    env.teardown_environment()

    assert core_limit.current == start


def test_a_setup_after_the_teardown_puts_back_its_own_lift(tmp_path, core_limit):
    core_limit.current = FINITE
    core_limit.privileged = False
    env = _gdb(tmp_path, enable_core_dumps=True)
    env.teardown_environment()
    core_limit.current = (0, 512)
    _set_up(env)
    assert core_limit.current == (512, 512)

    env.teardown_environment()

    assert core_limit.current == (0, 512)


def test_a_second_teardown_puts_nothing_back(tmp_path, core_limit):
    env = _gdb(tmp_path, enable_core_dumps=True)
    env.teardown_environment()
    # Something else lifts the limit after the first teardown.
    core_limit.current = LIFTED

    env.teardown_environment()

    assert core_limit.set_calls == [LIFTED, START]
    assert core_limit.current == LIFTED


def test_teardown_leaves_a_limit_changed_since_the_lift(tmp_path, core_limit):
    env = _gdb(tmp_path, enable_core_dumps=True)
    core_limit.current = (1024, resource.RLIM_INFINITY)

    env.teardown_environment()

    assert core_limit.current == (1024, resource.RLIM_INFINITY)
    assert core_limit.set_calls == [LIFTED]
