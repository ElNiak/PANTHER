"""IvyCommandMixin passes a ShellCommand to the command builder with its metadata.

A phase's command list may hold ShellCommand objects as well as strings. Each
one must reach the processed output with its description, timeout, environment
and working directory, with the phase's criticality, and with the type the
builder detects from its text; without a builder, the phase falls back to the
commands' raw text.
"""

import logging

import pytest

from panther.config.core.models import ProtocolRole
from panther.core.command_processor.models.shell_command import (
    CommandMetadata,
    ShellCommand,
)

icm = pytest.importorskip(
    "panther.plugins.services.testers.panther_ivy.ivy_command_mixin",
    reason="panther_ivy submodule not available",
)

LOGGER_NAME = "test.ivy_command_mixin.shell_command_metadata"


class Host(icm.IvyCommandMixin):
    """A server-role service that mixes in IvyCommandMixin."""

    role = ProtocolRole.SERVER

    def __init__(self):
        """Give the mixin a named logger before it builds its command builder."""
        self.logger = logging.getLogger(LOGGER_NAME)
        super().__init__()


class FailingBuilder:
    """A command builder whose reset raises the error the mixin falls back on."""

    def reset(self):
        """Raise as a builder that cannot start would."""
        raise TypeError("builder cannot start")


@pytest.fixture
def host(caplog):
    """Return a Host whose logger feeds caplog directly."""
    logger = logging.getLogger(LOGGER_NAME)
    old_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(caplog.handler)
    try:
        yield Host()
    finally:
        logger.removeHandler(caplog.handler)
        logger.setLevel(old_level)


def only_metadata(processed):
    """Return the metadata of the single processed command."""
    assert len(processed) == 1
    return processed[0]["metadata"]


def test_a_compile_command_keeps_its_metadata_and_becomes_critical(host):
    metadata = CommandMetadata(
        description="make x",
        timeout=7,
        environment={"A": "1"},
        working_directory="/app",
        is_critical=False,
    )
    command = ShellCommand("mkdir -p /app/x", metadata=metadata)

    meta = only_metadata(host.phase_command_processed([command], "compile"))

    assert meta["description"] == "make x"
    assert meta["timeout"] == 7
    assert meta["environment"] == {"A": "1"}
    assert meta["working_directory"] == "/app"
    assert meta["is_critical"] is True


def test_a_command_keeps_the_types_its_caller_set(host):
    # The text implies none of the three
    metadata = CommandMetadata(
        is_multiline=True,
        is_function_call=True,
        is_environment_variable_assignment=True,
    )
    command = ShellCommand("mkdir -p /app/x", metadata=metadata)

    meta = only_metadata(host.phase_command_processed([command], "compile"))

    assert meta["is_multiline"] is True
    assert meta["is_function_call"] is True
    assert meta["is_environment_variable_assignment"] is True


@pytest.mark.parametrize("gate", ["is_function_definition", "is_variable_assignment"])
def test_a_type_that_the_text_is_not_does_not_stop_the_detection(host, gate):
    metadata = CommandMetadata(**{gate: True})
    command = ShellCommand("mkdir -p /a && ls /a", metadata=metadata)

    meta = only_metadata(host.phase_command_processed([command], "compile"))

    assert meta[gate] is False
    assert "&&" in meta["control_operators"]


def test_an_echo_in_the_compile_phase_is_not_critical(host):
    meta = only_metadata(
        host.phase_command_processed([ShellCommand("echo hi")], "compile")
    )

    assert meta["is_critical"] is False


def test_an_export_stays_a_shell_builtin_and_a_variable_assignment(host):
    meta = only_metadata(
        host.phase_command_processed([ShellCommand("export A=1")], "post-run")
    )

    assert meta["is_shell_builtin"] is True
    assert meta["is_variable_assignment"] is True


def test_an_assignment_chained_with_and_keeps_its_control_operators(host):
    meta = only_metadata(
        host.phase_command_processed([ShellCommand("A=1 && mkdir -p /a")], "compile")
    )

    assert meta["has_control_operators"] is True
    assert "&&" in meta["control_operators"]


def test_processing_a_shell_command_logs_no_failure(host, caplog):
    host.phase_command_processed([ShellCommand("mkdir -p /app/x")], "compile")

    messages = [record.getMessage() for record in caplog.records]
    assert messages
    assert not [m for m in messages if "Command processing failed" in m]


def test_without_a_builder_a_shell_command_falls_back_to_its_text(host):
    host.command_builder = None

    processed = host.phase_command_processed(
        [ShellCommand("mkdir -p /app/x"), " echo hi "], "post-run"
    )

    assert processed == ["mkdir -p /app/x", "echo hi"]


def test_after_a_builder_error_a_shell_command_falls_back_to_its_text(host):
    host.command_builder = FailingBuilder()

    processed = host.phase_command_processed(
        [ShellCommand("mkdir -p /app/x"), " echo hi "], "post-run"
    )

    assert processed == ["mkdir -p /app/x", "echo hi"]
