"""Strace's setup leaves the core-size limit and the kernel's core pattern alone.

A traced service keeps the core-size limit its container starts with, or the
one another environment's own flag sets, so strace's pre-run setup raises no
limit and writes no core pattern with sudo. The environment is set up through
setup_environment with the real command builder, and the pre-run commands it
generates are read back as text; none of them is run.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)

SERVICE = "server"
TIMESTAMP = "ts1"


def _pre_run_text(tmp_path):
    """Set strace up for one service and return its pre-run commands as one text."""
    env = StraceEnvironment(
        StraceConfig(), str(tmp_path), "execution_environment", "strace", EventManager()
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
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp=TIMESTAMP,
        plugin_manager=MagicMock(),
    )
    return "\n".join(service.run_cmd["pre_run_cmds"])


def test_strace_setup_sets_no_core_limit_and_no_core_pattern(tmp_path):
    text = _pre_run_text(tmp_path)

    # The availability check is in the text, so the absences below read it.
    assert "strace found at: /usr/bin/strace" in text
    # No word of a core-size or core-pattern change in any spelling: ulimit,
    # prlimit, RLIMIT_CORE, a core_pattern write or a core file name.
    lowered = text.lower()
    assert "limit" not in lowered
    assert "core" not in lowered
    assert "sudo" not in text
