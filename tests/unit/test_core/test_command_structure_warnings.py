"""ServiceCommandBuilder warns about a single-line command whose structure is unbalanced."""

import logging

import pytest

from panther.config.core.models import ProtocolRole
from panther.core.command_processor.builders import (
    ServiceCommandBuilder,
    service_builder,
)

STRUCTURE = "STRUCTURE WARNING"


@pytest.fixture
def builder_log(caplog):
    """Capture the builder's own WARNING records, whatever its propagation."""
    logger = logging.getLogger(service_builder.__name__)
    logger.addHandler(caplog.handler)
    caplog.set_level(logging.WARNING, logger=service_builder.__name__)
    yield caplog
    logger.removeHandler(caplog.handler)


def structure_warnings(caplog):
    return {r.getMessage() for r in caplog.records if STRUCTURE in r.getMessage()}


def test_an_unbalanced_brace_is_reported_and_the_command_kept(builder_log):
    builder = ServiceCommandBuilder(ProtocolRole.SERVER)

    builder.add_command("ip_to_hex() {")

    assert any(
        "Unbalanced braces" in w for w in structure_warnings(builder_log)
    ), builder_log.records
    assert [c.command for c in builder.build_commands()] == ["ip_to_hex() {"]


def test_a_trailing_backslash_is_reported(builder_log):
    ServiceCommandBuilder(ProtocolRole.CLIENT).add_command("echo start \\")

    assert any(
        "escape character" in w for w in structure_warnings(builder_log)
    ), builder_log.records


def test_a_balanced_command_has_no_structure_warning(builder_log):
    ServiceCommandBuilder(ProtocolRole.SERVER).add_command("echo $(hostname) [ok]")

    assert structure_warnings(builder_log) == set()


def test_a_multiline_block_is_not_structure_checked(builder_log):
    # A quoted regex bracket, as in the strace analysis block, is not a real imbalance.
    block = (
        "if [ -f /app/logs/x.log ]; then\n    grep -E '^[a-z]+\\(' /app/logs/x.log\nfi"
    )

    ServiceCommandBuilder(ProtocolRole.SERVER).add_command(block, is_multiline=True)

    assert structure_warnings(builder_log) == set()


def test_validate_syntax_false_skips_the_check(builder_log):
    ServiceCommandBuilder(ProtocolRole.SERVER).add_command(
        "ip_to_hex() {", validate_syntax=False
    )

    assert structure_warnings(builder_log) == set()
