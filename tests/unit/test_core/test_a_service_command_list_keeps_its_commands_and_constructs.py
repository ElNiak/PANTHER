"""A service's command list keeps its plain commands beside its shell constructs.

A service manager may give a loop, a condition or a function over several items of
a phase's list. Each construct becomes one command, the plain commands around it
stay commands of their own, in their order, and items that hold no command are left
out. test_command_processor.py reads the constructs themselves, one at a time.
"""

import shutil
import subprocess

import pytest

from panther.core.command_processor import CommandProcessor
from panther.core.command_processor.utils.shell_utils import combine_shell_constructs

BASH = shutil.which("bash")

IP_TO_HEX = [
    "ip_to_hex() {",
    '  echo $1 | awk -F"." "{ printf(\\"%02X%02X%02X%02X\\", \\$1, \\$2, \\$3, \\$4) }";',  # noqa: E501
    "}",
]
IP_TO_DECIMAL = [
    "ip_to_decimal() {",
    '  echo $1 | awk -F"." "{ printf(\\"%.0f\\", (\\$1 * 256 * 256 * 256)'
    ' + (\\$2 * 256 * 256) + (\\$3 * 256) + \\$4) }";',
    "}",
]
# A tester's set-up: two functions among the commands that use them, with blank
# items between the parts.
ADDRESS_SET_UP = [
    'TARGET_IP=$(echo "10.0.0.1 target" | tail -n 1 | awk "{ print \\$1 }");',
    'echo "Resolved target IP - $TARGET_IP";',
    " ",
    *IP_TO_HEX,
    " ",
    *IP_TO_DECIMAL,
    " ",
    "TARGET_IP_HEX=$(ip_to_hex $TARGET_IP);",
    "TARGET_IP_DECIMAL=$(ip_to_decimal $TARGET_IP);",
    'echo "$TARGET_IP_HEX $TARGET_IP_DECIMAL";',
    " ",
    "rm -rf build/*;",
]
WAIT_LOOP = [
    "while [ ! -f /app/sync_logs/ivy_ready.log ]; do",
    '\techo "Waiting for Ivy testers to be ready..." >> /app/logs/tester_ready.log;',
    "\tsleep 2;",
    "done;",
]


@pytest.mark.parametrize(
    ("commands", "combined"),
    [
        pytest.param(
            [
                "# Set-up function",
                "setup_env() {",
                "  echo 'Setting up environment'",
                "  export PATH=$PATH:/usr/local/bin",
                "}",
                "# Call function",
                "setup_env",
                "echo 'Environment ready'",
            ],
            [
                "# Set-up function",
                "setup_env() {\n  echo 'Setting up environment'\n"
                "  export PATH=$PATH:/usr/local/bin\n}",
                "# Call function",
                "setup_env",
                "echo 'Environment ready'",
            ],
            id="a-function-its-call-and-comments",
        ),
        pytest.param(
            [
                "echo 'Starting process'",
                "if [ -f config.json ]; then",
                "  source config.json",
                "fi",
                "echo 'Config loaded'",
                "for i in {1..3}; do",
                '  echo "Processing item $i"',
                "done",
                "echo 'All items processed'",
                "cleanup_data",
            ],
            [
                "echo 'Starting process'",
                "if [ -f config.json ]; then\n  source config.json\nfi",
                "echo 'Config loaded'",
                'for i in {1..3}; do\n  echo "Processing item $i"\ndone',
                "echo 'All items processed'",
                "cleanup_data",
            ],
            id="two-constructs-among-commands",
        ),
        pytest.param(
            [
                "my_func() {",
                "  echo 'inside func'",
                "}",
                "if [ -d /tmp ]; then",
                "  echo 'tmp exists'",
                "fi",
            ],
            [
                "my_func() {\n  echo 'inside func'\n}",
                "if [ -d /tmp ]; then\n  echo 'tmp exists'\nfi",
            ],
            id="a-construct-right-after-another",
        ),
        pytest.param(
            [
                "echo 'Starting cleanup'",
                "[ -d /opt/build ] && rm -rf /opt/build/* || mkdir -p /opt/build",
                "echo 'Cleanup finished'",
            ],
            [
                "echo 'Starting cleanup'",
                "[ -d /opt/build ] && rm -rf /opt/build/* || mkdir -p /opt/build",
                "echo 'Cleanup finished'",
            ],
            id="a-condition-on-one-line",
        ),
        pytest.param(
            [
                "for file in *.txt; do",
                'if [ -s "$file" ]; then',
                'echo "Processing $file"',
                "cat $file | grep pattern",
                "fi",
                "done",
            ],
            [
                'for file in *.txt; do\nif [ -s "$file" ]; then\n'
                'echo "Processing $file"\ncat $file | grep pattern\nfi\ndone'
            ],
            id="a-condition-inside-a-loop",
        ),
        pytest.param(WAIT_LOOP, ["\n".join(WAIT_LOOP)], id="a-loop-with-tabs"),
        pytest.param(
            ADDRESS_SET_UP,
            [
                *ADDRESS_SET_UP[:2],
                "\n".join(IP_TO_HEX),
                "\n".join(IP_TO_DECIMAL),
                *ADDRESS_SET_UP[-5:-2],
                ADDRESS_SET_UP[-1],
            ],
            id="a-testers-address-set-up",
        ),
    ],
)
def test_a_construct_is_one_command_among_the_plain_ones(commands, combined):
    """Only the items of one construct are joined, and no command moves."""
    assert combine_shell_constructs(commands) == combined


@pytest.mark.parametrize(
    ("commands", "combined"),
    [
        pytest.param(
            ["echo 'start'", " ", " ", "echo 'middle'", " ", "echo 'end'"],
            ["echo 'start'", "echo 'middle'", "echo 'end'"],
            id="blanks-between-commands",
        ),
        pytest.param(
            ["for i in 1 2; do", "  echo $i", " ", "done", " ", " ", "echo 'All done'"],
            ["for i in 1 2; do\n  echo $i\ndone", "echo 'All done'"],
            id="blanks-in-and-after-a-loop",
        ),
        pytest.param(
            ["my_func() {", " ", "  echo 'inside'", " ", "  return 0", "}"],
            ["my_func() {\n  echo 'inside'\n  return 0\n}"],
            id="blanks-in-a-function",
        ),
        pytest.param(
            ["if [ $x -gt 10 ]; then", "", None, "  echo 'x is over 10'", "fi"],
            ["if [ $x -gt 10 ]; then\n  echo 'x is over 10'\nfi"],
            id="empty-and-none-in-a-condition",
        ),
        pytest.param(
            ["echo 'start'", 123, True, {"key": "value"}, "echo 'end'"],
            ["echo 'start'", "echo 'end'"],
            id="values-that-are-no-command",
        ),
    ],
)
def test_an_item_without_a_command_is_left_out(commands, combined):
    """A blank, a None or a value that is no command leaves no trace."""
    assert combine_shell_constructs(commands) == combined


@pytest.mark.skipif(BASH is None, reason="bash runs the combined commands")
def test_the_combined_commands_give_what_the_list_says(tmp_path):
    """Bash runs the set-up: its functions exist for the commands after them."""
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "old").touch()

    ran = subprocess.run(
        [BASH, "-c", "\n".join(combine_shell_constructs(ADDRESS_SET_UP))],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert (ran.returncode, ran.stderr) == (0, "")
    assert ran.stdout.splitlines() == [
        "Resolved target IP - 10.0.0.1",
        "0A000001 167772161",
    ]
    assert list((tmp_path / "build").iterdir()) == []


@pytest.mark.parametrize(
    "commands",
    [pytest.param([], id="no-item"), pytest.param([None, "", None], id="no-command")],
)
def test_a_phase_without_a_command_gives_none(commands):
    """The processor, which every phase goes through, adds no empty command."""
    assert CommandProcessor().process_command_list(commands) == []


def test_a_phase_gives_one_marked_command_per_construct():
    """The loop is one command of several lines, the text beside it one of one."""
    phase = ["", "echo 'Hello'", "", *WAIT_LOOP]

    processed = CommandProcessor().process_command_list(phase)

    assert [
        (
            command["command"].splitlines()[0],
            command["metadata"]["is_multiline"],
            command["metadata"]["is_control_structure"],
        )
        for command in processed
    ] == [("echo 'Hello'", False, False), (WAIT_LOOP[0], True, True)]
