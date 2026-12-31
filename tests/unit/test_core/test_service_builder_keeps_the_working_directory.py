"""ServiceCommandBuilder keeps a command's working directory through the processor.

The compose entrypoint changes into ``metadata.working_directory`` before a
command and back afterwards, so a directory given to ``add_command`` must stay
on the command through the builder and through the processor pass that the
Docker Compose environment runs on a phase's commands. These cases stop at that
pass: the adapter and the entrypoint template are not run.
"""

from panther.config.core.models import ProtocolRole
from panther.core.command_processor import CommandProcessor
from panther.core.command_processor.builders import ServiceCommandBuilder

DIRECTORY = "/opt/x"


def two_commands():
    """Return a builder holding one command with a directory and one without."""
    return (
        ServiceCommandBuilder(ProtocolRole.SERVER)
        .add_command("mkdir -p logs", working_dir=DIRECTORY)
        .add_command("echo hi")
    )


def test_the_built_command_keeps_the_directory():
    """The built ShellCommand carries the directory; the other carries none."""
    commands = two_commands().build_commands()

    assert commands[0].metadata.working_directory == DIRECTORY
    assert commands[1].metadata.working_directory is None


def test_the_processed_command_keeps_the_directory():
    """The builder's processed dictionaries carry the directory in metadata."""
    processed = two_commands().process_commands()

    assert processed[0]["metadata"]["working_directory"] == DIRECTORY
    assert processed[1]["metadata"]["working_directory"] is None


def test_the_compose_pass_keeps_the_directory():
    """A second processor pass over a phase dictionary keeps the directory."""
    phases = CommandProcessor().process_commands(
        {"pre_run_cmds": two_commands().process_commands()}
    )

    assert phases["pre_run_cmds"][0]["metadata"]["working_directory"] == DIRECTORY
    assert phases["pre_run_cmds"][1]["metadata"]["working_directory"] is None
