"""With XML output, the summary reads the report of each process of the service.

Each environment is set up through setup_environment with the real command
builder. Its pre-run commands run under bash and write the wrapper file. The
test then writes the XML files as Valgrind does for the --xml-file of that
wrapper: one for each process when the name holds '%p', and else one that all
processes write into, a forked child without the preamble. The post-run steps run
after that, one after the other in one bash, as the container's start script runs
them.
"""

import os
import shlex
import shutil
import subprocess
from types import SimpleNamespace
from typing import List, NamedTuple, Tuple
from unittest.mock import MagicMock

import pytest

from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.helgrind.config_schema import (
    HelgrindConfig,
)
from panther.plugins.environments.execution_environment.helgrind.helgrind import (
    HelgrindEnvironment,
)
from panther.plugins.environments.execution_environment.memcheck.config_schema import (
    MemcheckConfig,
)
from panther.plugins.environments.execution_environment.memcheck.memcheck import (
    MemcheckEnvironment,
)

SERVICE = "server"
TOOLS = {
    "memcheck": (MemcheckEnvironment, MemcheckConfig, {"leak_check": "full"}),
    "helgrind": (
        HelgrindEnvironment,
        HelgrindConfig,
        {"generate_detailed_analysis": True},
    ),
}
CLEAN = {
    "memcheck": "✓ No memory errors detected - program appears memory-safe",
    "helgrind": "✓ No thread errors detected - program appears thread-safe",
}
AN_ERROR = {"memcheck": "InvalidRead", "helgrind": "Race"}
NOT_KNOWN = "Not known, see Error Severity Assessment for the reason"
FINISHED = "<status>\n  <state>FINISHED</state>\n</status>\n\n"
END_TAG = "</valgrindoutput>\n"
# The number of the first process of the service, and of one that it forks
FIRST, CHILD = 57, 103
SEARCH_PATH = "/usr/local/bin:/usr/bin:/bin"


def _error(kind, number):
    """Return an error record with a text of its own."""
    text = f"{kind} of error {number}"
    if kind == "SyscallParam":
        text = "Syscall param write(buf) points to uninitialised byte(s)"
    what = f"  <what>{text}</what>\n"
    if kind.startswith("Leak_"):
        what = f"  <xwhat>\n    <text>{text}</text>\n  </xwhat>\n"
    return (
        f"<error>\n  <unique>0x{number:x}</unique>\n  <tid>1</tid>\n"
        f"  <kind>{kind}</kind>\n{what}"
        "  <stack>\n    <frame>\n      <ip>0x4C2E0A</ip>\n    </frame>\n  </stack>\n"
        "</error>\n\n"
    )


class Process(NamedTuple):
    """One process of the service and what Valgrind writes for it."""

    number: int
    kinds: Tuple[str, ...] = ()
    # What its report ends at, for a process that did not finish
    cut_at: str = ""
    # The number of its first error
    first_error: int = 1

    def after_preamble(self):
        """Return the report as a forked child writes it into a file it shares."""
        errors = [
            (kind, _error(kind, number))
            for number, kind in enumerate(self.kinds, self.first_error)
        ]
        text = (
            "".join(each for kind, each in errors if not kind.startswith("Leak_"))
            + FINISHED
            + "".join(each for kind, each in errors if kind.startswith("Leak_"))
            + "<errorcounts>\n</errorcounts>\n\n<suppcounts>\n</suppcounts>\n\n"
            + END_TAG
        )
        return text[: text.index(self.cut_at)] if self.cut_at else text

    def preamble(self):
        """Return what precedes that in a file of its own."""
        return (
            '<?xml version="1.0"?>\n\n<valgrindoutput>\n\n'
            "<protocolversion>4</protocolversion>\n\n<preamble>\n"
            "  <line>Command: ./server</line>\n</preamble>\n\n"
            f"<pid>{self.number}</pid>\n<ppid>1</ppid>\n\n"
        )


def _write_as_valgrind(name, processes):
    """Write the XML report of each process, in the order in which they end."""
    if "%p" not in name:
        first = min(processes, key=lambda each: each.number)
        text = first.preamble() + "".join(each.after_preamble() for each in processes)
        with open(name, "w", encoding="utf-8") as report:
            report.write(text)
        return
    for each in processes:
        with open(name.replace("%p", str(each.number)), "w", encoding="utf-8") as own:
            own.write(each.preamble() + each.after_preamble())


def _set_up(tmp_path, tool, **config):
    """Set the environment up; return the service's commands."""
    environment, settings, defaults = TOOLS[tool]
    service = SimpleNamespace(
        service_name=SERVICE,
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
    )
    environment(
        settings(**{"output_format": "xml", **defaults, **config}),
        str(tmp_path / "out"),
        "execution_environment",
        tool,
        EventManager(),
    ).setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp="ts1",
        plugin_manager=MagicMock(),
    )
    return service.run_cmd


def _write_stand_ins(tmp_path, failing):
    """Write programs that fail; return the search path that finds them first.

    failing maps the name of a program to a shell pattern: it fails when its
    arguments match, and is otherwise the real one.
    """
    folder = tmp_path / "bin"
    folder.mkdir(exist_ok=True)
    for name, pattern in failing.items():
        real = shutil.which(name, path=SEARCH_PATH)
        program = folder / name
        program.write_text(
            f'#!/bin/bash\ncase "$*" in {pattern}) exit 2 ;; esac\nexec {real} "$@"\n'
        )
        program.chmod(0o755)
    return f"{folder}:{SEARCH_PATH}"


def _bash(tmp_path, commands, search_path=SEARCH_PATH):
    """Run commands one after the other in one bash; return what it says."""
    script = "\n".join(f"eval {shlex.quote(each)}" for each in commands)
    done = subprocess.run(
        ["bash", "-c", script.replace("/app/logs", str(tmp_path / "logs"))],
        # bash reads ~/.bashrc when its input is a socket
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env={"PATH": search_path, "TMPDIR": str(tmp_path / "tmp")},
    )
    assert (done.stderr, done.returncode) == ("", 0)
    return done.stdout


def _run(
    tmp_path, tool, starts: List[List[Process]], log_text="", failing=None, **config
):
    """Start the service once for each entry; return the lines of both files.

    An entry holds the processes of that start, in the order in which they end.
    log_text is what Valgrind writes into the text log. failing makes programs
    fail that the post-run steps call (see _write_stand_ins).
    """
    search_path = _write_stand_ins(tmp_path, failing or {})
    commands = _set_up(tmp_path, tool, **config)
    logs = tmp_path / "logs"
    for folder in (logs, tmp_path / "tmp"):
        folder.mkdir()
    for processes in starts:
        _bash(tmp_path, commands["pre_run_cmds"])
        wrapper = shlex.split((logs / f"{SERVICE}_exec_env_wrappers.txt").read_text())
        [log] = [x.split("=", 1)[1] for x in wrapper if x.startswith("--log-file=")]
        [xml] = [x.split("=", 1)[1] for x in wrapper if x.startswith("--xml-file=")]
        with open(log, "w", encoding="utf-8") as text_log:
            text_log.write(log_text)
        _write_as_valgrind(xml, processes)
        _bash(tmp_path, commands["post_run_cmds"], search_path)
    assert list((tmp_path / "tmp").iterdir()) == []
    [summary] = logs.glob(f"{SERVICE}_{tool}_summary_*.txt")
    [details] = logs.glob(f"{SERVICE}_{tool}_*.detailed.txt")
    return summary.read_text().splitlines(), details.read_text().splitlines()


def _section(lines, title):
    """Return the lines between the title and the next blank one."""
    rest = [*lines[lines.index(f"=== {title} ===") + 1 :], ""]
    return rest[: rest.index("")]


def _after(lines, label):
    """Return the line that follows the label."""
    return lines[lines.index(label) + 1]


def _not_finished(tool, unended, reports, *numbers):
    """Return the line that names the processes that did not finish."""
    named = " ".join(map(str, numbers))
    return _incomplete(
        tool,
        f"{unended} of {reports} process(es) did not finish, or another program"
        f" replaced them: {named}",
    )


def _incomplete(tool, reason):
    """Return the line that a summary has instead of a clean verdict."""
    says = {
        "memcheck": ": their leak check did not complete, so their leaks are not"
        " known and no memory-safe verdict is given",
        "helgrind": ", so an error can be missing from it",
    }
    return f"The Valgrind XML report is incomplete ({reason}){says[tool]}"


@pytest.mark.parametrize("tool", list(TOOLS))
@pytest.mark.parametrize(
    "processes, named",
    [
        ([Process(FIRST, cut_at=FINISHED), Process(CHILD)], FIRST),
        ([Process(CHILD, cut_at=FINISHED), Process(FIRST)], CHILD),
    ],
    ids=["the-first-process", "a-child"],
)
def test_a_killed_process_is_named_when_another_ends_after_it(
    tmp_path, tool, processes, named
):
    """In one file for both nothing would show that one of them was killed."""
    summary, details = _run(tmp_path, tool, [processes])

    assert CLEAN[tool] not in summary
    said = _not_finished(tool, 1, 2, named)
    assert _section(summary, "Error Severity Assessment") == [said]
    if tool == "memcheck":
        assert "No memory leaks detected" not in summary
        assert _section(summary, "Invalid Memory Access Analysis") == [NOT_KNOWN]
        assert details[2:] == [said]
    else:
        assert _section(summary, "Data Race Details") == [NOT_KNOWN]
        assert not any("found" in line for line in details)


@pytest.mark.parametrize("tool", list(TOOLS))
@pytest.mark.parametrize(
    "processes",
    [[Process(FIRST)], [Process(CHILD), Process(FIRST)], [Process(1), Process(CHILD)]],
    ids=["no-fork", "a-child-that-ends-first", "a-child-that-ends-last"],
)
def test_a_program_whose_processes_all_end_is_still_clean(tmp_path, tool, processes):
    summary, details = _run(tmp_path, tool, [processes])

    assert _section(summary, "Error Severity Assessment") == [CLEAN[tool]]
    assert not any("Not known" in line for line in [*summary, *details])
    assert any(line.startswith("No ") for line in details)


@pytest.mark.parametrize("tool", list(TOOLS))
def test_the_errors_of_each_process_count_once(tmp_path, tool):
    """The killed process's report ends inside its last error, and its line."""
    kind = AN_ERROR[tool]
    summary, details = _run(
        tmp_path,
        tool,
        [
            [
                Process(FIRST, (kind, kind), cut_at="of error 2"),
                Process(CHILD, (kind,), first_error=3),
                Process(CHILD + 1, (kind,), first_error=4),
            ]
        ],
    )

    label = {
        "memcheck": "Invalid read/write operations:",
        "helgrind": "Data race detections:",
    }[tool]
    assert _after(summary, label) == "4"
    assert _not_finished(tool, 1, 3, FIRST) in summary
    title = {
        "memcheck": "Invalid Memory Access Analysis",
        "helgrind": "Data Race Details",
    }[tool]
    assert _section(summary, title)[1:] == [
        f"  <what>{kind} of error 1</what>",
        f"  <what>{kind} ",
        f"  <what>{kind} of error 3</what>",
        f"  <what>{kind} of error 4</what>",
    ]
    if tool == "helgrind":
        assert [line for line in details if "<what>" in line] == [
            f"  <what>{kind} of error 1</what>",
            f"  <what>{kind} ",
            f"  <what>{kind} of error 3</what>",
            f"  <what>{kind} of error 4</what>",
        ]


def test_the_leaks_of_a_process_that_ended_are_kept_beside_one_that_did_not(tmp_path):
    summary, details = _run(
        tmp_path,
        "memcheck",
        [
            [
                Process(CHILD, ("Leak_DefinitelyLost",), "</error>", first_error=8),
                Process(FIRST, ("Leak_DefinitelyLost", "Leak_StillReachable")),
            ]
        ],
    )

    said = _not_finished("memcheck", 1, 2, CHILD)
    assert _after(summary, "Memory leaks detected:") == "1"
    assert _section(summary, "Memory Leak Analysis")[1:] == [
        "    <text>Leak_DefinitelyLost of error 1</text>"
    ]
    assert _section(summary, "Error Severity Assessment") == [
        "⚠ HIGH: 1 definite or indirect memory leaks found",
        "   Memory is not being properly freed",
        said,
        "Not graded: memory still in use at the end (1 leak record(s))",
    ]
    assert "Total issues found: 2" in summary
    assert details[2] == said
    assert any("of error 1" in line for line in details)
    assert not any("of error 8" in line for line in details)


@pytest.mark.parametrize("tool", list(TOOLS))
@pytest.mark.parametrize(
    "ended", [True, False], ids=["ended-the-first-time", "killed-the-first-time"]
)
def test_the_reports_of_an_earlier_start_are_not_read(tmp_path, tool, ended):
    """The container starts again, and its processes have other numbers."""
    earlier = Process(FIRST, (AN_ERROR[tool],), "" if ended else FINISHED)
    summary, _ = _run(tmp_path, tool, [[earlier, Process(CHILD)], [Process(FIRST + 1)]])

    assert _section(summary, "Error Severity Assessment") == [CLEAN[tool]]


@pytest.mark.parametrize("tool", list(TOOLS))
def test_each_of_many_processes_that_did_not_finish_is_named(tmp_path, tool):
    """The list is not cut, and is in the order of the numbers."""
    numbers = [*range(90, 130)]
    processes = [Process(each, cut_at=FINISHED) for each in numbers]
    summary, _ = _run(tmp_path, tool, [[*processes, Process(9), Process(1000)]])

    assert _section(summary, "Error Severity Assessment") == [
        _not_finished(tool, 40, 42, *numbers)
    ]


@pytest.mark.parametrize("tool", list(TOOLS))
@pytest.mark.parametrize(
    "cut_at",
    [
        "<error>",
        "ror>\n  <unique>",
        "<kind>",
        "</kind>",
        "</error>",
        FINISHED,
        "NISHED",
        "<errorcounts>",
        END_TAG,
        "output>\n",
    ],
)
def test_a_report_cut_anywhere_is_never_called_clean(tmp_path, tool, cut_at):
    kinds = (AN_ERROR[tool],)
    summary, _ = _run(tmp_path, tool, [[Process(FIRST, kinds, cut_at), Process(CHILD)]])

    assert CLEAN[tool] not in summary
    assert _not_finished(tool, 1, 2, FIRST) in summary


# What says, in the summary and in the detailed file, that there is none
NONE = ("No ", "✓ No ")


def _assert_no_result(tool, lines, reason):
    """Assert that a file says why there is no result, and gives none."""
    assert sum(reason in line for line in lines) == 1, lines
    assert not any(line.startswith(NONE) for line in lines if reason not in line)
    assert not any(line.startswith("Total issues") for line in lines)


@pytest.mark.parametrize("tool", list(TOOLS))
@pytest.mark.parametrize("processes", [1, 2])
def test_no_result_when_the_disk_takes_no_more_data(tmp_path, tool, processes):
    """Files can still be made, but stay empty, also those of the shell itself.

    Both files are named pipes here, so what the steps say of it can be read.
    """
    kinds = (AN_ERROR[tool],)
    commands = _set_up(tmp_path, tool)["post_run_cmds"]
    logs = tmp_path / "logs"
    for folder in (logs, tmp_path / "tmp"):
        folder.mkdir()
    log = logs / f"{SERVICE}_{tool}_log_ts1.log"
    log.touch()
    numbers = [FIRST, CHILD][:processes]
    _write_as_valgrind(f"{log}.%p.xml", [Process(each, kinds) for each in numbers])
    detailed = {"memcheck": "leaks", "helgrind": "detailed"}[tool]
    pipes = {}
    for name in (f"{tool}_summary_ts1.txt", f"{tool}_{detailed}_ts1.detailed.txt"):
        pipe = logs / f"{SERVICE}_{name}"
        os.mkfifo(pipe)
        pipes[name] = os.open(pipe, os.O_RDWR | os.O_NONBLOCK)
    script = "\n".join(f"eval {shlex.quote(each)}" for each in commands)
    subprocess.run(
        [
            "bash",
            "-c",
            "trap '' XFSZ\nulimit -f 0\n" + script.replace("/app/logs", str(logs)),
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env={"PATH": SEARCH_PATH, "TMPDIR": str(tmp_path / "tmp")},
        timeout=60,
    )

    for pipe in pipes.values():
        text = os.read(pipe, 60_000).decode()
        os.close(pipe)
        _assert_no_result(tool, text.splitlines(), "could not be written in full")


# The programs that fail, and what both files then say
READ_FAILURES = {
    # The list of the processes is lost
    "sort": ({"sort": "-n"}, "could not be written in full"),
    # The copy of a report into that of all reports
    "cat": ({"cat": "*.one"}, "could not be written in full"),
}


@pytest.mark.parametrize("tool", list(TOOLS))
@pytest.mark.parametrize("name", list(READ_FAILURES))
def test_no_result_when_not_every_report_is_read(tmp_path, tool, name):
    failing, reason = READ_FAILURES[name]
    summary, details = _run(
        tmp_path,
        tool,
        [[Process(FIRST, (AN_ERROR[tool],)), Process(CHILD)]],
        failing=failing,
    )

    _assert_no_result(tool, summary, reason)
    _assert_no_result(tool, details, reason)


@pytest.mark.parametrize("tool", list(TOOLS))
def test_no_result_when_a_cut_report_cannot_be_copied(tmp_path, tool):
    summary, details = _run(
        tmp_path,
        tool,
        [[Process(FIRST, (AN_ERROR[tool],), FINISHED), Process(CHILD)]],
        failing={"sed": '"/<kind>Leak_/d"*'},
    )

    _assert_no_result(tool, summary, "could not be written in full")
    _assert_no_result(tool, details, "could not be written in full")


@pytest.mark.parametrize("tool", list(TOOLS))
@pytest.mark.parametrize("kinds", [False, True], ids=["no-error", "an-error"])
def test_no_result_when_the_errors_cannot_be_counted(tmp_path, tool, kinds):
    """Neither a missing count nor one that failed reads as no error."""
    summary, details = _run(
        tmp_path,
        tool,
        [[Process(FIRST, (AN_ERROR[tool],) if kinds else ())]],
        failing={"grep": '"-c "*-records.??????|"-A "*"Leak_"*'},
    )

    _assert_no_result(tool, summary, "could not be read")
    if tool == "helgrind":
        _assert_no_result(tool, details, "could not be read")
    else:
        assert not any(line.startswith(NONE) for line in details)


@pytest.mark.parametrize("tool", list(TOOLS))
@pytest.mark.parametrize("with_error", [False, True], ids=["no-error", "an-error"])
def test_no_result_when_the_total_alone_cannot_be_counted(tmp_path, tool, with_error):
    """The clean verdict stands on it."""
    total = {"memcheck": "-c <kind>[^<]*</kind> ", "helgrind": "-c <error> "}[tool]
    summary, _ = _run(
        tmp_path,
        tool,
        [[Process(FIRST, (AN_ERROR[tool],) if with_error else ())]],
        failing={"grep": f'"{total}"*-records.??????'},
    )

    _assert_no_result(tool, summary, "could not be read")


# The programs of the two counts of Memcheck that take more than one: the program that
# fails, its arguments, and the only error of the report
PIPED_COUNTS = {
    "bytes-of-a-system-call": ("grep", '"-A 1 <kind>SyscallParam"*', "SyscallParam"),
    "other-kinds-first-sed": ("sed", '*"SyscallParam<.kind>"*', "InvalidJump"),
    "other-kinds-grep-o": ("grep", '"-o <kind>"*', "InvalidJump"),
    "other-kinds-grep-v": ("grep", '"-v <kind>"*', "InvalidJump"),
    "other-kinds-last-sed": ("sed", '"s/<[^>]*>//g"', "InvalidJump"),
}


@pytest.mark.parametrize("with_error", [False, True], ids=["no-error", "an-error"])
@pytest.mark.parametrize("name", list(PIPED_COUNTS))
def test_no_result_when_one_program_of_a_count_fails(tmp_path, name, with_error):
    program, arguments, kind = PIPED_COUNTS[name]
    summary, _ = _run(
        tmp_path,
        "memcheck",
        [[Process(FIRST, (kind,) if with_error else ())]],
        failing={program: arguments},
    )

    _assert_no_result("memcheck", summary, "could not be read")


def test_helgrind_says_no_errors_found_only_when_it_could_look(tmp_path):
    """The counts are right here, and the search for one kind fails after them."""
    summary, details = _run(
        tmp_path,
        "helgrind",
        [[Process(FIRST, ("Race", "LockOrder", "UnlockUnlocked"))]],
        failing={"grep": '"-q <kind>"*'},
    )

    assert _section(summary, "Thread Synchronization Issues") == [
        "The kinds could not be listed: grep failed on the report"
    ]
    not_listed = ["The errors could not be listed: grep failed on the report"]
    for title in (
        "All Detected Race Conditions",
        "Lock Order Violations",
        "Thread API Issues",
    ):
        assert _section(details, title) == not_listed


UNCREATED = (
    "valgrind: Cannot create XML file '/app/logs/{service}_{tool}_log_ts1.log"
    ".{number}.xml': Permission denied\n"
)


@pytest.mark.parametrize("tool", list(TOOLS))
@pytest.mark.parametrize("killed", [False, True], ids=["ended", "killed"])
def test_a_process_that_could_not_create_its_report_is_named(tmp_path, tool, killed):
    """Valgrind ends it, says so in the text log only, and leaves no report."""
    numbers = (CHILD, CHILD + 2)
    summary, details = _run(
        tmp_path,
        tool,
        [[Process(FIRST, cut_at=FINISHED if killed else "")]],
        log_text="".join(
            UNCREATED.format(service=SERVICE, tool=tool, number=each)
            for each in numbers
        ),
    )

    reason = (
        "Valgrind ended each process that could not create its report:"
        f" {CHILD} {CHILD + 2}"
    )
    if killed:
        reason = (
            "1 of 1 process(es) did not finish, or another program replaced them:"
            f" {FIRST}, and {reason}"
        )
    said = _incomplete(tool, reason)
    assert _section(summary, "Error Severity Assessment") == [said]
    assert not any(line.startswith(NONE) for line in [*summary, *details])
    if tool == "memcheck":
        assert details[2:] == [said]


@pytest.mark.parametrize("tool", list(TOOLS))
def test_no_clean_verdict_when_the_text_log_cannot_be_read(tmp_path, tool):
    """It is the only place that names a process without a report."""
    summary, details = _run(
        tmp_path, tool, [[Process(FIRST)]], failing={"sed": '*"Cannot create"*'}
    )

    assert _section(summary, "Error Severity Assessment") == [
        _incomplete(
            tool,
            "the text log, which names a process that could not create its report,"
            " cannot be read",
        )
    ]
    assert not any(line.startswith(NONE) for line in [*summary, *details])


@pytest.mark.parametrize("tool", list(TOOLS))
def test_a_report_that_cannot_be_read_is_named(tmp_path, tool):
    """A link to nothing stands for it: root can read any file."""
    commands = _set_up(tmp_path, tool)["post_run_cmds"]
    logs = tmp_path / "logs"
    for folder in (logs, tmp_path / "tmp"):
        folder.mkdir()
    log = logs / f"{SERVICE}_{tool}_log_ts1.log"
    log.touch()
    _write_as_valgrind(f"{log}.%p.xml", [Process(FIRST)])
    for number in (CHILD, 9):
        (logs / f"{log.name}.{number}.xml").symlink_to(tmp_path / "nothing")
    _bash(tmp_path, commands)

    for pattern in ("summary_*.txt", "*.detailed.txt"):
        [written] = logs.glob(f"{SERVICE}_{tool}_{pattern}")
        _assert_no_result(
            tool,
            written.read_text().splitlines(),
            f"XML output file cannot be read (process(es) 9 {CHILD})",
        )


@pytest.mark.parametrize("tool", list(TOOLS))
def test_a_start_deletes_the_xml_reports_of_its_own_log_only(tmp_path, tool):
    commands = _set_up(tmp_path, tool)["pre_run_cmds"]
    logs = tmp_path / "logs"
    logs.mkdir()
    other_tool = {"memcheck": "helgrind", "helgrind": "memcheck"}[tool]
    own = f"{SERVICE}_{tool}_log_ts1.log"
    kept = {
        own,
        f"{own}.xml",
        f"{own}.mine.xml",
        f"{own}.57.txt",
        f"{SERVICE}_{tool}_log_ts2.log.57.xml",
        f"{SERVICE}_{other_tool}_log_ts1.log.57.xml",
        f"other_{own}.57.xml",
        "mine.57.xml",
    }
    for name in [*kept, f"{own}.57.xml", f"{own}.103.xml"]:
        (logs / name).touch()
    _bash(tmp_path, commands)

    assert {each.name for each in logs.iterdir()} - kept == {
        f"{SERVICE}_exec_env_setup.log",
        f"{SERVICE}_exec_env_wrappers.txt",
    }
    assert kept <= {each.name for each in logs.iterdir()}


@pytest.mark.parametrize("tool", list(TOOLS))
def test_the_text_format_keeps_one_log_for_all_processes(tmp_path, tool):
    """There each line names its process."""
    commands = _set_up(tmp_path, tool, output_format="text")

    assert len(commands["pre_run_cmds"]) == 1
    assert "%p" not in commands["pre_run_cmds"][0]
    assert ".xml" not in "".join(commands["pre_run_cmds"] + commands["post_run_cmds"])


# Each list of a summary: its tool, the line above it, how many lines it holds at
# most, and what puts one line in it: the lines of an error in the text log, or a
# kind of error in the XML report.
TEXT_LISTS = {
    "leak-summaries": (
        "memcheck",
        "Leak summary found:",
        15,
        "HEAP SUMMARY:\n    definitely lost: {n} bytes in 1 blocks",
    ),
    "loss-records": (
        "memcheck",
        "Loss records found, not counted by any LEAK SUMMARY:",
        15,
        "{n} bytes in 1 blocks are definitely lost in loss record 1 of 1",
    ),
    "invalid-accesses": (
        "memcheck",
        "Invalid memory access detected - critical errors found",
        20,
        "Invalid read of size {n}",
    ),
    "races": (
        "helgrind",
        "Data races found - see full log for details",
        20,
        "Possible data race during read of size {n}",
    ),
    "lock-orders": (
        "helgrind",
        "Lock order violations found - potential deadlock risks",
        15,
        'Thread #{n}: lock order "0x1 before 0x2" violated',
    ),
}
XML_LISTS = {
    "leaks": ("memcheck", "Leak summary found:", 15, "Leak_PossiblyLost"),
    "invalid-accesses": (
        "memcheck",
        "Invalid memory access detected - critical errors found",
        20,
        "InvalidWrite",
    ),
    "races": (
        "helgrind",
        "Data races found - see full log for details",
        20,
        "Race",
    ),
    "lock-orders": (
        "helgrind",
        "Lock order violations found - potential deadlock risks",
        15,
        "LockOrder",
    ),
}


def _listed(summary, title):
    """Return the lines of the list below its title."""
    rest = summary[summary.index(title) + 1 :]
    return rest[: rest.index("")]


@pytest.mark.parametrize("more", [0, 1, 30])
@pytest.mark.parametrize("name", list(XML_LISTS))
def test_an_xml_list_says_how_many_lines_it_leaves_out(tmp_path, name, more):
    tool, title, limit, kind = XML_LISTS[name]
    summary, _ = _run(tmp_path, tool, [[Process(FIRST, (kind,) * (limit + more))]])

    listed = _listed(summary, title)
    assert [f"of error {n}<" in listed[n - 1] for n in range(1, limit + 1)] == [
        True
    ] * limit
    assert listed[limit:] == (
        [f"Not listed here: {more} more line(s), see the full report"] if more else []
    )


@pytest.mark.parametrize("more", [0, 1, 30])
@pytest.mark.parametrize("name", list(TEXT_LISTS))
def test_a_text_list_says_how_many_lines_it_leaves_out(tmp_path, name, more):
    tool, title, limit, error = TEXT_LISTS[name]
    lines = [error.format(n=n) for n in range(1, limit + more + 1)]
    commands = _set_up(tmp_path, tool, output_format="text")
    logs = tmp_path / "logs"
    for folder in (logs, tmp_path / "tmp"):
        folder.mkdir()
    text = "\n".join(lines).replace("\n", "\n==57== ")
    log = logs / f"{SERVICE}_{tool}_log_ts1.log"
    log.write_text(f"==57== {text}\n")
    _bash(tmp_path, commands["post_run_cmds"])

    [summary] = logs.glob(f"{SERVICE}_{tool}_summary_*.txt")
    listed = _listed(summary.read_text().splitlines(), title)
    shown = [f"==57== {each.splitlines()[-1]}" for each in lines[:limit]]
    assert listed == shown + (
        [f"Not listed here: {more} more line(s), see the full log"] if more else []
    )
