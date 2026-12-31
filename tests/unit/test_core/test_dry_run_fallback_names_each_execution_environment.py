"""A dry run of a test case without its own dry run lists the test's environments.

The experiment manager's dry run asks each test case for its own dry run. A
test case without one gets the manager's basic listing instead, in the words of
OutputAnalyzer's environment analysis: the test's name, the network environment's
type, then how many execution environments are configured and one line per
environment. An environment is listed by its name attribute, by its type when
it has no name attribute, or as "unnamed" when it has neither; a name set to
None or empty is printed as it is. A test with no execution environment reads
"None configured". The test's configuration is saved in its directory either
way.
"""

import logging
from types import SimpleNamespace

import pytest

from panther.config.core.models.experiment import ExperimentConfig, TestConfig

SERVICES = {
    "server": {
        "timeout": 60,
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
    }
}

NETWORK_LINE = "    🌐 Network Environment: docker_compose"
NONE_CONFIGURED = "    ⚙️  Execution Environment: None configured"
ENTRY_PREFIX = "      - "


def _count_line(count):
    return f"    ⚙️  Execution Environments: {count} configured"


class _Collected(logging.Handler):
    """Keep the message of every record the logger hands it."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())

    def naming(self, text):
        """Return the messages that contain ``text``."""
        return [m for m in self.messages if text in m]

    def entries(self):
        """Return the messages that list one execution environment each."""
        return [m for m in self.messages if m.startswith(ENTRY_PREFIX)]


class _CaseWithoutDryRun:
    """A test case with a real config and directory, and no perform_dry_run."""

    def __init__(self, config, test_dir):
        self.test_config = config
        self.test_experiment_dir = test_dir


@pytest.fixture
def manager(real_experiment_manager):
    """Return the fixture's dry-run manager, cleaned up after the test."""
    yield real_experiment_manager
    real_experiment_manager.cleanup()


@pytest.fixture
def collected(manager):
    """Collect what the manager's logger writes; PANTHER loggers do not propagate."""
    handler = _Collected()
    manager.logger.addHandler(handler)
    yield handler
    manager.logger.removeHandler(handler)


def _run(manager, tmp_path, config):
    test_dir = tmp_path / "t"
    # Unchecked: a test's config need not be a TestConfig here
    manager.experiment_config = ExperimentConfig.model_construct(tests=[config])
    manager.test_cases = [_CaseWithoutDryRun(config, test_dir)]
    return manager.run_tests(), test_dir


def _dry_run(manager, tmp_path, **environments):
    config = TestConfig(name="listing", services=SERVICES, **environments)
    return _run(manager, tmp_path, config)


def test_lists_the_network_type_and_each_execution_environment(
    manager, collected, tmp_path
):
    result, test_dir = _dry_run(
        manager,
        tmp_path,
        network_environment={"type": "docker_compose"},
        execution_environment=[{"type": "strace"}, {"type": "gperf_cpu"}],
    )

    assert result is True
    assert collected.naming("Test Name") == ["    📝 Test Name: listing"]
    assert collected.naming("Network Environment") == [NETWORK_LINE]
    assert collected.naming("Execution Environment") == [_count_line(2)]
    assert collected.entries() == ["      - strace", "      - gperf_cpu"]
    assert (test_dir / "test_config.yaml").is_file()


def test_a_named_execution_environment_is_listed_by_its_name(
    manager, collected, tmp_path
):
    result, _ = _dry_run(
        manager,
        tmp_path,
        network_environment={"type": "docker_compose"},
        execution_environment=[{"type": "strace", "name": "syscalls"}],
    )

    assert result is True
    assert collected.naming("Execution Environment") == [_count_line(1)]
    assert collected.entries() == ["      - syscalls"]
    assert "      - strace" not in collected.messages


@pytest.mark.parametrize(
    ("name", "line"),
    [(None, "      - None"), ("", "      - ")],
    ids=["none", "empty"],
)
def test_a_name_set_to_none_or_empty_is_printed_as_it_is(
    manager, collected, tmp_path, name, line
):
    result, _ = _dry_run(
        manager,
        tmp_path,
        network_environment={"type": "docker_compose"},
        execution_environment=[{"type": "strace", "name": name}],
    )

    assert result is True
    assert collected.naming("Execution Environment") == [_count_line(1)]
    assert collected.entries() == [line]


@pytest.mark.parametrize(
    "entry",
    [{"type": "gdb", "name": "dbg"}, SimpleNamespace()],
    ids=["mapping", "neither-name-nor-type"],
)
def test_an_entry_without_name_or_type_attributes_is_listed_as_unnamed(
    manager, collected, tmp_path, entry
):
    """A config that is not a TestConfig can hold entries that are not models.

    A TestConfig built or assigned through validation turns a mapping into a
    model and refuses an entry without a type. A dict's keys are not
    attributes, so it is listed as "unnamed", as OutputAnalyzer's environment
    analysis lists it, and the dry run still succeeds.
    """
    config = SimpleNamespace(
        name="listing",
        network_environment=SimpleNamespace(type="docker_compose"),
        execution_environment=[entry],
    )

    result, _ = _run(manager, tmp_path, config)

    assert result is True
    assert collected.naming("Execution Environment") == [_count_line(1)]
    assert collected.entries() == ["      - unnamed"]


def test_a_network_environment_with_a_name_is_listed_by_its_type(
    manager, collected, tmp_path
):
    result, _ = _dry_run(
        manager,
        tmp_path,
        network_environment={"type": "docker_compose", "name": "bridge"},
    )

    assert result is True
    assert collected.naming("Network Environment") == [NETWORK_LINE]


def test_a_test_without_execution_environment_reads_none_configured(
    manager, collected, tmp_path
):
    result, test_dir = _dry_run(
        manager, tmp_path, network_environment={"type": "docker_compose"}
    )

    assert result is True
    assert collected.naming("Network Environment") == [NETWORK_LINE]
    assert collected.naming("Execution Environments:") == []
    assert collected.naming("Execution Environment") == [NONE_CONFIGURED]
    assert collected.entries() == []
    assert (test_dir / "test_config.yaml").is_file()
