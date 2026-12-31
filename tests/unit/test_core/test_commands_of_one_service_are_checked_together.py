"""The commands of one service are checked together, as they share a container.

A command may keep a dangerous text in a file, a variable or a function that a later
one runs. A name in a command that keeps nothing stays harmless beside any other.
"""

import pytest

from panther.core.command_processor.core.processor import CommandProcessor
from panther.core.command_processor.models.shell_command import CommandRefusedError

# Commands of a service with a formal tester; the check cannot follow what they run.
SERVICE = [
    "env >> /app/logs/env.log",
    "source /app/logs/ivy_env.sh || true",
    "export PATH=$PATH:$ADDITIONAL_PATH",
    'find /tmp -name "*.qlog" -exec cp {} /app/logs/artifacts/ \\; || true;',
    "$PYTHON_IVY_DIR/build -p 1",
]


def process(commands, run_command=None):
    """Process the commands of a service, some before and some after its program."""
    return CommandProcessor().process_commands(
        {
            "pre_run_cmds": commands[:1],
            "run_cmd": run_command,
            "post_run_cmds": commands[1:],
        }
    )


@pytest.mark.parametrize(
    ("commands", "named"),
    [
        pytest.param(["X=eval", "$X y"], "X=eval", id="variable"),
        pytest.param(["export X=eval", "$X y"], "export X=eval", id="exported"),
        pytest.param(
            ["printf -v X eval", "$X y"], "printf -v X eval", id="variable-by-printf"
        ),
        pytest.param(
            ["for X in eval; do :; done", "$X y"],
            "for X in eval; do :; done",
            id="variable-of-a-loop",
        ),
        pytest.param(
            ["format --check a > b", "$X y"],
            "format --check a > b",
            id="command-that-begins-with-format",
        ),
        pytest.param(
            ["select X in eval; do break; done", "$X y"],
            "select X in eval; do break; done",
            id="variable-of-a-menu",
        ),
        pytest.param(
            ["echo 'mkfs x' > a.txt", "sh a.txt"], "echo 'mkfs x' > a.txt", id="file"
        ),
        pytest.param(
            ["echo 'mkfs x' | tee a.txt", "sh $F"],
            "echo 'mkfs x' | tee a.txt",
            id="file-by-tee",
        ),
        pytest.param(
            ["echo 'ls > /etc/hosts' > a.txt", "sh a.txt"],
            "echo 'ls > /etc/hosts' > a.txt",
            id="write-to-a-system-file",
        ),
        pytest.param(
            ["nohup echo mkfs x", "sh nohup.out"],
            "nohup echo mkfs x",
            id="file-by-nohup",
        ),
        pytest.param(
            ["X=eval; echo a \\", "$X y"], "X=eval; echo a \\", id="escaped-end"
        ),
        pytest.param(
            ['run() { "$@"; }', "run eval x"], "run eval x", id="argument-of-a-function"
        ),
        pytest.param(
            ["f() { echo 'mkfs x'; }", "f | sh"],
            "f() { echo 'mkfs x'; }",
            id="text-of-a-function",
        ),
        pytest.param(
            ["alias echo=sudo", "echo mkfs x"], "echo mkfs x", id="another-echo"
        ),
        pytest.param(
            ["BASH_ALIASES[echo]=sudo", "echo mkfs x"],
            "echo mkfs x",
            id="another-echo-by-an-array",
        ),
    ],
)
def test_a_text_that_another_command_runs_is_refused(commands, named):
    for command in commands:
        process([command])

    with pytest.raises(CommandRefusedError) as refused:
        process(commands)

    assert refused.value.command == named


def test_a_file_that_the_services_own_program_runs_is_refused():
    commands = ["echo 'mkfs x' > a.txt"]
    process(commands)

    with pytest.raises(CommandRefusedError, match="mkfs"):
        process(commands, {"command_binary": "sh", "command_args": "a.txt"})


def test_a_variable_that_names_the_services_own_program_is_refused():
    process(["X=eval"])

    with pytest.raises(CommandRefusedError, match="eval"):
        process(["X=eval"], {"command_binary": "$X", "command_args": "y"})


@pytest.mark.parametrize(
    "command",
    [
        "echo 'eval of the model'",
        "printf '%s' 'eval of the model'",
        "cat /app/mkfs.log",
        "python3 main.py eval",
        "ls # mkfs",
        "rm -rf /app/eval",
        "echo 'eval failed' >&2",
        "ls /app/eval 2>/dev/null",
    ],
)
def test_a_name_in_a_command_that_keeps_nothing_is_added(command):
    server = {"command_binary": "/app/server", "command_args": "-p 4443"}

    processed = process([command, *SERVICE], server)

    assert processed["pre_run_cmds"][0]["command"].startswith(command)


@pytest.mark.parametrize(
    "command",
    [
        "export MODE=eval",
        "MODE=eval python3 train.py",
        "echo 'eval done' >> /app/logs/a.log",
    ],
)
def test_a_name_that_is_kept_is_refused_beside_an_unknown_program(command):
    process([command, "ls /app"])

    with pytest.raises(CommandRefusedError, match="eval"):
        process([command, *SERVICE])


@pytest.mark.parametrize(
    "commands",
    [
        pytest.param(["cd /", "rm -rf *"], id="a-delete-that-no-command-names"),
        pytest.param(["X=/", "rm -rf $X"], id="a-target-in-a-variable"),
    ],
)
def test_what_no_command_names_is_added(commands):
    process([*commands, *SERVICE])


def test_a_kept_name_is_not_blamed_for_another_danger():
    process(["X=eval", "cd /", "rm -rf *"])


def test_what_only_the_services_own_program_names_is_added():
    process(SERVICE, {"command_binary": "MODE=eval $BIN", "command_args": "-m eval"})
