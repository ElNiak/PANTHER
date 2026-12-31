"""The Ivy tester updates its Ivy installation before it compiles a test.

test_phase_commands_are_read_once.py runs the same compile commands in a rendered
entrypoint; here the service manager makes them from a service's configuration.
"""

import pytest

from panther.config.core.models import ProtocolConfig, ProtocolRole, ServiceConfig
from panther.core.command_processor import CommandProcessor
from panther.plugins.services.testers.panther_ivy.panther_ivy import (
    PantherIvyServiceManager,
)

TEST = "quic_client_test_max"


@pytest.fixture
def manager():
    """Return the service manager of a QUIC tester."""
    protocol = ProtocolConfig(name="quic", version="rfc9000", role=ProtocolRole.SERVER)
    service = ServiceConfig(
        name="ivy_server",
        timeout=100,
        protocol=protocol,
        implementation={"name": "panther_ivy", "type": "testers", "test": TEST},
    )
    return PantherIvyServiceManager(service, "testers", protocol, "ivy_server")


def texts(commands):
    """Return a phase's texts as the run's command processor gives them."""
    processed = CommandProcessor().process_command_list(commands)
    return [command["command"] for command in processed]


def place(commands, *words):
    """Return the place of the only command that holds every one of the words."""
    places = [
        index
        for index, command in enumerate(commands)
        if all(word in command for word in words)
    ]
    assert len(places) == 1, (words, places)
    return places[0]


def test_the_compile_phase_updates_ivy_then_compiles_the_test(manager):
    """The tool, its include files and the QUIC libraries come before the test."""
    compile_commands = texts(manager.generate_compile_commands())

    steps = [
        place(compile_commands, "pip install ."),
        place(compile_commands, "/ivy/include/1.7/'", " -exec cp "),
        place(compile_commands, "picotls.h' $PYTHON_IVY_DIR"),
        place(compile_commands, "ivyc ", f"{TEST}.ivy"),
        place(compile_commands, "touch /app/coordination/ivy_server_ivy_ready"),
    ]

    assert steps == sorted(steps)


def test_the_pre_compile_phase_empties_the_build_folder(manager):
    """A binary of an earlier test is gone before the compile phase."""
    pre_compile_commands = texts(manager.generate_pre_compile_commands())

    place(pre_compile_commands, "/quic/build/' -maxdepth 1 -type f -delete")
