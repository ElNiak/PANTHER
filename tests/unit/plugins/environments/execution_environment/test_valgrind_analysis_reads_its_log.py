"""The memcheck and helgrind post-run analyses report what the valgrind log holds.

Each environment is set up through setup_environment with the real command
builder. The post-run analysis step it generates is run under bash on a
valgrind log written by the test, and the summary file it writes is read back.
With output_format xml the log valgrind fills is the XML file of the process
('<log>.<process number>.xml'); the text log is empty here, and on a real run holds no error
report, only what --verbose adds.
"""

import inspect
import os
import re
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.helgrind import (
    helgrind as helgrind_module,
)
from panther.plugins.environments.execution_environment.helgrind.config_schema import (
    HelgrindConfig,
)
from panther.plugins.environments.execution_environment.helgrind.helgrind import (
    HelgrindEnvironment,
)
from panther.plugins.environments.execution_environment.memcheck import (
    memcheck as memcheck_module,
)
from panther.plugins.environments.execution_environment.memcheck.config_schema import (
    MemcheckConfig,
)
from panther.plugins.environments.execution_environment.memcheck.memcheck import (
    MemcheckEnvironment,
)

SERVICE = "server"
TIMESTAMP = "ts1"
# The number of the process that wrote the XML report
PROCESS = 7
# Passed as tmpdir: the step runs with no TMPDIR in its environment.
WITHOUT_TMPDIR = object()


def _run_step(
    tmp_path,
    env,
    tool,
    marker,
    log_text,
    xml_text=None,
    xml_mode=None,
    tmpdir=None,
    then="",
    path_dir=None,
    before="",
):
    """Set the environment up for one service, then run one post-run step.

    The step is the post-run command that contains marker. It runs on a text
    log holding log_text and, when xml_text is given, on the XML report of one
    process beside it, whose mode is set to xml_mode when that is given. TMPDIR names tmpdir, by
    default the empty directory 'tmp' under tmp_path, or is left out when
    tmpdir is WITHOUT_TMPDIR. path_dir, when given, comes first on PATH. The
    shell lines in before run ahead of the step and those in then after it,
    in its shell; '/app/logs' in before names the logs directory too.
    Returns the logs directory and the step's stderr.
    """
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
    [step] = [c for c in service.run_cmd["post_run_cmds"] if marker in c]
    logs = tmp_path / "logs"
    logs.mkdir()
    log = logs / f"{SERVICE}_{tool}_log_{TIMESTAMP}.log"
    log.write_text(log_text)
    if xml_text is not None:
        xml = logs / f"{log.name}.{PROCESS}.xml"
        xml.write_text(xml_text)
        if xml_mode is not None:
            xml.chmod(xml_mode)
    environment = dict(os.environ)
    if tmpdir is WITHOUT_TMPDIR:
        environment.pop("TMPDIR", None)
    else:
        if tmpdir is None:
            tmpdir = tmp_path / "tmp"
            tmpdir.mkdir()
        environment["TMPDIR"] = str(tmpdir)
    if path_dir is not None:
        environment["PATH"] = f"{path_dir}{os.pathsep}{environment['PATH']}"
    result = subprocess.run(
        ["bash", "-c", (before + step).replace("/app/logs", str(logs)) + then],
        capture_output=True,
        text=True,
        env=environment,
    )
    return logs, result.stderr


def _run_analysis(
    tmp_path,
    env,
    tool,
    log_text,
    xml_text=None,
    xml_mode=None,
    tmpdir=None,
    then="",
    path_dir=None,
):
    """Run the summary step; return the summary file's lines and the stderr."""
    logs, stderr = _run_step(
        tmp_path,
        env,
        tool,
        "=== Error Severity Assessment ===",
        log_text,
        xml_text,
        xml_mode,
        tmpdir,
        then,
        path_dir,
    )
    [summary] = logs.glob(f"{SERVICE}_{tool}_summary_*.txt")
    return summary.read_text().splitlines(), stderr


def _run_leak_details(
    tmp_path, xml_text, xml_mode=None, tmpdir=None, then="", path_dir=None
):
    """Run memcheck's detailed leak step; return the file's lines and the stderr."""
    logs, stderr = _run_step(
        tmp_path,
        _memcheck(tmp_path, leak_check="full"),
        "memcheck",
        "Detailed Memory Leak Analysis",
        "",
        xml_text,
        xml_mode,
        tmpdir,
        then,
        path_dir,
    )
    [details] = logs.glob(f"{SERVICE}_memcheck_leaks_*.detailed.txt")
    return details.read_text().splitlines(), stderr


def _run_xml_step(tmp_path, step, xml_text, tmpdir=None, then="", path_dir=None):
    """Run memcheck's XML summary or leak step; return its lines and the stderr."""
    if step == "summary":
        return _run_analysis(
            tmp_path,
            _memcheck(tmp_path),
            "memcheck",
            "",
            xml_text,
            None,
            tmpdir,
            then,
            path_dir,
        )
    return _run_leak_details(tmp_path, xml_text, None, tmpdir, then, path_dir)


def _stand_in(bin_dir, name, script):
    """Write an executable shell script named name in bin_dir; return bin_dir."""
    bin_dir.mkdir(exist_ok=True)
    stand_in = bin_dir / name
    stand_in.write_text(f"#!/bin/sh\n{script}")
    stand_in.chmod(0o755)
    return bin_dir


def _left_out(count, source="log"):
    """Return what a summary says below a list that leaves out count lines."""
    return f"Not listed here: {count} more line(s), see the full {source}"


def _after(lines, label):
    """Return the line that follows the line equal to label."""
    return lines[lines.index(label) + 1]


def _section(lines, title):
    """Return the lines between the line equal to title and the next blank one."""
    rest = lines[lines.index(title) + 1 :]
    return rest[: rest.index("")]


def _memcheck(tmp_path, **config):
    return MemcheckEnvironment(
        MemcheckConfig(**config),
        str(tmp_path / "out"),
        "execution_environment",
        "memcheck",
        EventManager(),
    )


LEAK_TEXT = {
    "Leak_DefinitelyLost": "definitely lost",
    "Leak_IndirectlyLost": "indirectly lost",
    "Leak_PossiblyLost": "possibly lost",
    "Leak_StillReachable": "still reachable",
}
NOT_FINISHED = (
    "1 of 1 process(es) did not finish, or another program replaced them:" f" {PROCESS}"
)


# What memcheck's files say of a report that is not complete.
INCOMPLETE = (
    f"The Valgrind XML report is incomplete ({NOT_FINISHED}): their leak check did"
    " not complete, so their leaks are not known and no memory-safe verdict is given"
)
UNREADABLE = (
    f"Memcheck XML output file cannot be read (process(es) {PROCESS})"
    " - analysis cannot be performed"
)
UNREADABLE_LEAKS = (
    f"Memcheck XML output file cannot be read (process(es) {PROCESS})"
    " for detailed leak analysis"
)
NO_TEMP_FILE = (
    "No temporary file could be created for the Memcheck XML output"
    " - analysis cannot be performed"
)
NO_TEMP_FILE_LEAKS = (
    "No temporary file could be created for the detailed leak analysis"
    " of the Memcheck XML output"
)
# What stands where a line would say that there is none, when that is not shown.
SEE_THE_REASON = "Not known, see Error Severity Assessment for the reason"
SEE_THE_SUMMARY = (
    "Not known, see Error Severity Assessment in the summary for the reason"
)


ANALYSIS_COMPLETE = (
    "Analysis complete. For detailed information, examine the full Memcheck log."
)
CLEAN = "✓ No memory errors detected - program appears memory-safe"
COUNT_LABELS = [
    "Invalid read/write operations:",
    "Use of uninitialized values:",
    "Memory leaks detected:",
    "Invalid free operations:",
]


def _leak_text(kind):
    """Return the <text> line valgrind writes for one block of a leak kind."""
    return (
        f"    <text>16 bytes in 1 blocks are {LEAK_TEXT[kind]}"
        " in loss record 1 of 1</text>"
    )


def _valgrind_xml(*kinds, finished=True, frames=1):
    """Return memcheck XML output with one <error> per kind, as valgrind writes it.

    Valgrind writes the run's errors, then a FINISHED status, then the leak
    records of its exit-time leak check, the counts and the closing tag. With
    finished False the run was killed: the file ends after the run's last
    error, with no FINISHED status. Each error's stack holds frames frames.
    """
    frame = (
        "    <frame>\n"
        "      <ip>0x4C2E0A</ip>\n"
        "      <obj>/app/build/server</obj>\n"
        "    </frame>\n"
    )
    errors = {"run": [], "leak": []}
    for unique, kind in enumerate(kinds):
        if kind.startswith("Leak_"):
            what = (
                "  <xwhat>\n"
                f"{_leak_text(kind)}\n"
                "    <leakedbytes>16</leakedbytes>\n"
                "    <leakedblocks>1</leakedblocks>\n"
                "  </xwhat>\n"
            )
        else:
            what = f"  <what>{kind} reported here</what>\n"
        errors["leak" if kind.startswith("Leak_") else "run"].append(
            "<error>\n"
            f"  <unique>0x{unique:x}</unique>\n"
            "  <tid>1</tid>\n"
            f"  <kind>{kind}</kind>\n"
            f"{what}"
            "  <stack>\n"
            f"{frame * frames}"
            "  </stack>\n"
            "</error>\n"
        )
    head = (
        '<?xml version="1.0"?>\n\n<valgrindoutput>\n\n'
        "<protocolversion>4</protocolversion>\n"
        "<protocoltool>memcheck</protocoltool>\n\n"
        "<status>\n  <state>RUNNING</state>\n</status>\n\n"
    )
    if not finished:
        return head + "\n".join(errors["run"] + errors["leak"])
    return (
        head
        + "\n".join(errors["run"])
        + "\n<status>\n  <state>FINISHED</state>\n</status>\n\n"
        + "\n".join(errors["leak"])
        + "\n<errorcounts>\n  <pair>\n    <count>1</count>\n"
        "    <unique>0x0</unique>\n  </pair>\n</errorcounts>\n\n"
        "<suppcounts>\n</suppcounts>\n\n"
        "</valgrindoutput>\n"
    )


def _cut_after(text, mark):
    """Return text up to and including the first occurrence of mark."""
    return text[: text.index(mark) + len(mark)]


def _from_a_fork(text):
    """Return a report as a forked child writes it: without the preamble."""
    return text[text.index("<status>\n  <state>FINISHED") :]


def _with_comment(text, comment):
    """Return text with a <usercomment> in its preamble, before the first status."""
    return text.replace(
        "<status>", f"<usercomment>{comment}</usercomment>\n\n<status>", 1
    )


def _helgrind(tmp_path):
    return HelgrindEnvironment(
        HelgrindConfig(),
        str(tmp_path / "out"),
        "execution_environment",
        "helgrind",
        EventManager(),
    )


def test_memcheck_reports_a_clean_log_as_clean(tmp_path):
    lines, stderr = _run_analysis(
        tmp_path,
        _memcheck(tmp_path, output_format="text"),
        "memcheck",
        "==1== Memcheck, a memory error detector\n"
        "==1== All heap blocks were freed -- no leaks are possible\n"
        "==1== ERROR SUMMARY: 0 errors from 0 contexts\n",
    )

    assert "syntax error" not in stderr
    assert _after(lines, "Invalid read/write operations:") == "0"
    assert _after(lines, "Memory leaks detected:") == "0"
    assert "✓ No memory errors detected - program appears memory-safe" in lines
    assert "Total issues found: 0" in lines


def test_memcheck_counts_and_grades_the_errors_in_its_log(tmp_path):
    lines, stderr = _run_analysis(
        tmp_path,
        _memcheck(tmp_path, output_format="text"),
        "memcheck",
        "==1== Invalid read of size 4\n"
        "==1== LEAK SUMMARY:\n"
        "==1==    definitely lost: 10 bytes in 1 blocks\n",
    )

    assert "syntax error" not in stderr
    assert _after(lines, "Invalid read/write operations:") == "1"
    assert _after(lines, "Memory leaks detected:") == "1"
    assert "🚨 CRITICAL: 1 memory corruption errors found" in lines
    assert "Total issues found: 2" in lines


def test_memcheck_grades_uninitialised_values_in_its_log_low(tmp_path):
    lines, stderr = _run_analysis(
        tmp_path,
        _memcheck(tmp_path, output_format="text"),
        "memcheck",
        "==1== Conditional jump or move depends on uninitialised value(s)\n",
    )

    assert "syntax error" not in stderr
    assert _after(lines, "Use of uninitialized values:") == "1"
    assert "⚠ LOW: 1 uninitialized value issues found" in lines
    assert "Total issues found: 1" in lines


def test_memcheck_xml_counts_each_error_by_its_kind(tmp_path):
    lines, stderr = _run_analysis(
        tmp_path,
        _memcheck(tmp_path),
        "memcheck",
        "",
        _valgrind_xml(
            "InvalidRead",
            "UninitCondition",
            "UninitCondition",
            "UninitValue",
            "Leak_DefinitelyLost",
            "Leak_PossiblyLost",
        ),
    )

    assert stderr == ""
    assert _after(lines, "Invalid read/write operations:") == "1"
    assert _after(lines, "Use of uninitialized values:") == "3"
    assert _after(lines, "Memory leaks detected:") == "2"
    assert _after(lines, "Invalid free operations:") == "0"
    assert "🚨 CRITICAL: 1 memory corruption errors found" in lines
    assert "Total issues found: 6" in lines


CRITICAL = "🚨 CRITICAL: 1 memory corruption errors found"
HIGH = "⚠ HIGH: 1 definite or indirect memory leaks found"


@pytest.mark.parametrize(
    "kind, label, grade, listed",
    [
        (
            "InvalidRead",
            "Invalid read/write operations:",
            CRITICAL,
            "  <what>InvalidRead reported here</what>",
        ),
        (
            "InvalidWrite",
            "Invalid read/write operations:",
            CRITICAL,
            "  <what>InvalidWrite reported here</what>",
        ),
        ("InvalidFree", "Invalid free operations:", CRITICAL, None),
        ("MismatchedFree", "Invalid free operations:", CRITICAL, None),
        (
            "UninitCondition",
            "Use of uninitialized values:",
            "⚠ LOW: 1 uninitialized value issues found",
            None,
        ),
        (
            "UninitValue",
            "Use of uninitialized values:",
            "⚠ LOW: 1 uninitialized value issues found",
            None,
        ),
        (
            "Leak_DefinitelyLost",
            "Memory leaks detected:",
            HIGH,
            _leak_text("Leak_DefinitelyLost"),
        ),
        (
            "Leak_IndirectlyLost",
            "Memory leaks detected:",
            HIGH,
            _leak_text("Leak_IndirectlyLost"),
        ),
        (
            "Leak_PossiblyLost",
            "Memory leaks detected:",
            "⚠ MEDIUM: 1 possible memory leaks found",
            _leak_text("Leak_PossiblyLost"),
        ),
    ],
    ids=[
        "InvalidRead",
        "InvalidWrite",
        "InvalidFree",
        "MismatchedFree",
        "UninitCondition",
        "UninitValue",
        "Leak_DefinitelyLost",
        "Leak_IndirectlyLost",
        "Leak_PossiblyLost",
    ],
)
def test_memcheck_xml_counts_lists_and_grades_each_kind_alone(
    tmp_path, kind, label, grade, listed
):
    lines, stderr = _run_analysis(
        tmp_path, _memcheck(tmp_path), "memcheck", "", _valgrind_xml(kind)
    )

    assert stderr == ""
    assert [_after(lines, each) for each in COUNT_LABELS] == [
        "1" if each == label else "0" for each in COUNT_LABELS
    ]
    assert OTHER_KINDS not in lines
    assert grade in lines
    if listed is not None:
        assert listed in lines
    assert INCOMPLETE not in lines
    assert "Total issues found: 1" in lines


def test_memcheck_xml_leak_summary_leaves_out_still_reachable_blocks(tmp_path):
    lines, stderr = _run_analysis(
        tmp_path,
        _memcheck(tmp_path, show_leak_kinds="all"),
        "memcheck",
        "",
        _valgrind_xml(
            "Leak_StillReachable", "Leak_StillReachable", "Leak_DefinitelyLost"
        ),
    )

    assert stderr == ""
    assert _after(lines, "Memory leaks detected:") == "1"
    listing = lines[lines.index("Leak summary found:") + 1 :]
    assert listing[: listing.index("")] == [_leak_text("Leak_DefinitelyLost")]
    assert not any("still reachable" in line for line in lines)
    assert HIGH in lines
    assert "Total issues found: 3" in lines


LEAKED = _valgrind_xml("Leak_DefinitelyLost")
# Reports that do not end with </valgrindoutput>. None holds an error other
# than a leak record.
INCOMPLETE_REPORTS = {
    "empty": "",
    "killed-before-finished": _valgrind_xml(finished=False),
    "finished-then-cut": _cut_after(LEAKED, "FINISHED</state>\n</status>\n"),
    "cut-inside-a-kind-line": _cut_after(LEAKED, "<kind>Leak_De"),
    "cut-inside-a-leak-record": _cut_after(LEAKED, "<leakedbytes>"),
    "cut-before-the-end-tag": LEAKED.replace("</valgrindoutput>\n", ""),
    "possible-leak-cut-before-the-end-tag": _valgrind_xml("Leak_PossiblyLost").replace(
        "</valgrindoutput>\n", ""
    ),
    # A guard: it fails if the total of an incomplete report counts a
    # still-reachable record, which is a leak record like the others.
    "still-reachable-cut-before-the-end-tag": _valgrind_xml(
        "Leak_StillReachable"
    ).replace("</valgrindoutput>\n", ""),
    "text-after-the-end-tag": _valgrind_xml() + "<error>\n  <unique>0x9",
    "one-line-after-the-end-tag": _valgrind_xml() + "<error>\n",
    "text-after-the-end-tag-on-its-line": _valgrind_xml().replace(
        "</valgrindoutput>\n", "</valgrindoutput> <error>\n"
    ),
    "text-before-the-end-tag-on-its-line": _valgrind_xml().replace(
        "</valgrindoutput>\n", "<error> </valgrindoutput>\n"
    ),
    "cut-inside-a-comment-after-the-end-tag": _cut_after(
        _with_comment(_valgrind_xml(), "note\n</valgrindoutput>\n"),
        "</valgrindoutput>\n",
    ),
    "cut-inside-a-comment-after-the-end-tag-and-blank-lines": _cut_after(
        _with_comment(_valgrind_xml(), "note\n\t</valgrindoutput> \n\n \t\nmore"),
        "\n \t\n",
    ),
    "cut-inside-a-comment-after-a-crlf-end-tag": _cut_after(
        _with_comment(_valgrind_xml(), "note\r\n</valgrindoutput>\r\nmore"),
        "</valgrindoutput>\r\n",
    ),
}


@pytest.mark.parametrize(
    "xml_text", list(INCOMPLETE_REPORTS.values()), ids=list(INCOMPLETE_REPORTS)
)
def test_memcheck_xml_of_an_incomplete_report_gives_no_leak_result_or_verdict(
    tmp_path, xml_text
):
    lines, stderr = _run_analysis(
        tmp_path, _memcheck(tmp_path), "memcheck", "", xml_text
    )

    assert stderr == ""
    assert INCOMPLETE in lines
    assert "Memory leaks detected:" not in lines
    assert "=== Memory Leak Analysis ===" not in lines
    assert not any("memory leaks" in line.lower() for line in lines)
    assert not any("appears memory-safe" in line for line in lines)
    # The total of an incomplete report leaves out its leak records.
    assert "Total issues found: 0" in lines


@pytest.mark.parametrize(
    "xml_text", list(INCOMPLETE_REPORTS.values()), ids=list(INCOMPLETE_REPORTS)
)
def test_memcheck_xml_leak_details_of_an_incomplete_report_say_so(tmp_path, xml_text):
    lines, stderr = _run_leak_details(tmp_path, xml_text)

    assert stderr == ""
    assert lines[2:] == [INCOMPLETE]


def _reports_a_process_did_not_end(report):
    """Return reports that end with an end tag and hold a process that was cut.

    report is a complete report of one process with one error. Two processes
    write into one file only when they have the same number. The last one ends
    in each report.
    """
    ended_child = _from_a_fork(report)
    return {
        "a-parent-cut-after-its-status": _cut_after(
            report, "FINISHED</state>\n</status>\n"
        )
        + ended_child,
        "a-child-cut-after-its-status": (
            report[: report.index("<status>\n  <state>FINISHED")]
            + _cut_after(ended_child, "</status>\n")
            + ended_child
        ),
        "a-process-another-program-replaced": _cut_after(
            report, "RUNNING</state>\n</status>\n"
        )
        + report,
        "a-process-cut-inside-an-error": _cut_after(report, "<stack>\n") + ended_child,
    }


# The error is a read, which valgrind writes before the status.
UNENDED_REPORTS = _reports_a_process_did_not_end(_valgrind_xml("InvalidRead"))


@pytest.mark.parametrize("step", ["summary", "leak-details"])
@pytest.mark.parametrize(
    "xml_text", list(UNENDED_REPORTS.values()), ids=list(UNENDED_REPORTS)
)
def test_memcheck_xml_with_a_process_that_did_not_end_is_incomplete(
    tmp_path, step, xml_text
):
    """The end tag of the last process does not stand for that of another one."""
    lines, stderr = _run_xml_step(
        tmp_path, step, xml_text, then=NAME_VARIABLES_LEFT_SET
    )

    assert stderr == ""
    assert INCOMPLETE in lines
    assert not any("memory leaks" in line.lower() for line in lines)
    assert CLEAN not in lines
    if step == "summary":
        assert _section(lines, "=== Uninitialized Value Usage ===") == [SEE_THE_REASON]
    else:
        assert lines[2:] == [INCOMPLETE]


@pytest.mark.parametrize("step", ["summary", "leak-details"])
def test_memcheck_xml_steps_need_no_awk(tmp_path, step):
    """A guard: a whole report is called complete where awk is broken too."""
    bin_dir = _stand_in(tmp_path / "bin", "awk", "echo broken >&2\nexit 127\n")

    lines, stderr = _run_xml_step(tmp_path, step, CLEAN_REPORT, path_dir=bin_dir)

    assert stderr == ""
    if step == "summary":
        assert _after(lines, "Memory leaks detected:") == "0"
        assert CLEAN in lines
    else:
        assert _section(lines, "=== All Detected Memory Leaks ===") == [
            "No memory leaks found"
        ]


LOW = "⚠ LOW: 1 uninitialized value issues found"
# The counts an incomplete report gives: no leak count.
INCOMPLETE_COUNT_LABELS = [
    label for label in COUNT_LABELS if label != "Memory leaks detected:"
]


@pytest.mark.parametrize(
    "kind, label, grade, listed",
    [
        (
            "InvalidRead",
            "Invalid read/write operations:",
            CRITICAL,
            "  <what>InvalidRead reported here</what>",
        ),
        (
            "InvalidWrite",
            "Invalid read/write operations:",
            CRITICAL,
            "  <what>InvalidWrite reported here</what>",
        ),
        ("InvalidFree", "Invalid free operations:", CRITICAL, None),
        ("MismatchedFree", "Invalid free operations:", CRITICAL, None),
        ("UninitCondition", "Use of uninitialized values:", LOW, None),
        ("UninitValue", "Use of uninitialized values:", LOW, None),
    ],
    ids=[
        "InvalidRead",
        "InvalidWrite",
        "InvalidFree",
        "MismatchedFree",
        "UninitCondition",
        "UninitValue",
    ],
)
def test_memcheck_xml_of_an_incomplete_report_still_counts_lists_and_grades_its_errors(
    tmp_path, kind, label, grade, listed
):
    lines, stderr = _run_analysis(
        tmp_path,
        _memcheck(tmp_path),
        "memcheck",
        "",
        _valgrind_xml(kind, finished=False),
    )

    assert stderr == ""
    assert [_after(lines, each) for each in INCOMPLETE_COUNT_LABELS] == [
        "1" if each == label else "0" for each in INCOMPLETE_COUNT_LABELS
    ]
    assert grade in lines
    if listed is not None:
        assert listed in lines
    assert INCOMPLETE in lines
    assert "Total issues found: 1" in lines


CLEAN_REPORT = _valgrind_xml()
# One kind line of each counted category, as text the user comment holds.
COMMENTED_KINDS = "".join(
    f"\n<kind>{kind}</kind>"
    for kind in [
        "InvalidRead",
        "UninitValue",
        "Leak_DefinitelyLost",
        "Leak_PossiblyLost",
        "MismatchedFree",
    ]
)
COMPLETE_REPORTS = {
    "crlf": CLEAN_REPORT.replace("\n", "\r\n"),
    # Valgrind ends its report with a blank line after the end tag.
    "crlf-with-a-blank-line-after-the-end-tag": (CLEAN_REPORT + "\n").replace(
        "\n", "\r\n"
    ),
    "blanks-around-the-end-tag": CLEAN_REPORT.replace(
        "</valgrindoutput>\n", "\t </valgrindoutput>\t \n\n \t\n"
    ),
    "no-newline-at-the-end": CLEAN_REPORT.rstrip("\n"),
    "status-on-one-line": CLEAN_REPORT.replace(
        "<status>\n  <state>FINISHED</state>\n</status>",
        "<status> <state>FINISHED</state> <time>00:00:01.0</time> </status>",
    ),
    "one-line-comment": _with_comment(CLEAN_REPORT, "run 1"),
    "one-line-comment-names-a-kind": _with_comment(
        CLEAN_REPORT, "<kind>InvalidRead</kind>"
    ),
    "comment-names-each-kind-and-the-end-tag": _with_comment(
        CLEAN_REPORT, f"note{COMMENTED_KINDS}\n</valgrindoutput>\n"
    ),
    "a-forked-child-that-ended": CLEAN_REPORT + _from_a_fork(CLEAN_REPORT),
}


@pytest.mark.parametrize(
    "xml_text", list(COMPLETE_REPORTS.values()), ids=list(COMPLETE_REPORTS)
)
def test_memcheck_xml_of_a_complete_clean_report_is_called_memory_safe(
    tmp_path, xml_text
):
    lines, stderr = _run_analysis(
        tmp_path, _memcheck(tmp_path), "memcheck", "", xml_text
    )

    assert stderr == ""
    assert [_after(lines, each) for each in COUNT_LABELS] == ["0"] * 4
    assert "No memory leaks detected" in lines
    assert CLEAN in lines
    assert INCOMPLETE not in lines
    assert "Total issues found: 0" in lines


def test_memcheck_xml_leak_details_leave_out_the_user_comment(tmp_path):
    lines, stderr = _run_leak_details(
        tmp_path, COMPLETE_REPORTS["comment-names-each-kind-and-the-end-tag"]
    )

    assert stderr == ""
    assert "No memory leaks found" in lines
    assert "No definite leak stack traces found" in lines
    assert not any("<kind>" in line for line in lines)


def test_memcheck_xml_summary_lists_leave_out_the_user_comment(tmp_path):
    comment = (
        "note\n<kind>InvalidWrite</kind>\n<what>from the comment</what>"
        "\n<kind>Leak_PossiblyLost</kind>\n<text>from the comment</text>\n"
    )
    lines, stderr = _run_analysis(
        tmp_path,
        _memcheck(tmp_path),
        "memcheck",
        "",
        _with_comment(_valgrind_xml("InvalidRead", "Leak_DefinitelyLost"), comment),
    )

    assert stderr == ""
    assert "  <what>InvalidRead reported here</what>" in lines
    assert _leak_text("Leak_DefinitelyLost") in lines
    assert not any("from the comment" in line for line in lines)
    assert "Total issues found: 2" in lines


# A complete report with a NUL byte in its leak record's text.
LEAKED_WITH_A_NUL = LEAKED.replace("blocks are", "blocks\x00 are")


def test_memcheck_xml_with_a_nul_byte_in_a_complete_report_is_complete(tmp_path):
    lines, stderr = _run_analysis(
        tmp_path, _memcheck(tmp_path), "memcheck", "", LEAKED_WITH_A_NUL
    )

    assert stderr == ""
    assert _leak_text("Leak_DefinitelyLost") in lines
    assert HIGH in lines
    assert INCOMPLETE not in lines
    assert "Total issues found: 1" in lines


def test_memcheck_xml_leak_details_of_a_report_with_a_nul_byte_list_its_leaks(
    tmp_path,
):
    lines, stderr = _run_leak_details(tmp_path, LEAKED_WITH_A_NUL)

    assert stderr == ""
    assert "  <kind>Leak_DefinitelyLost</kind>" in lines
    assert _leak_text("Leak_DefinitelyLost") in lines
    assert INCOMPLETE not in lines


# The shell variables the steps set, and lines that name each one still
# set in the step's shell.
STEP_VARIABLES = [
    "skip_comment",
    "records",
    "copy_status",
    "complete",
    "cut_short",
    "found",
    "processes",
    "process",
    "rest",
    "unreadable",
    "uncreated",
    "reports",
    "unended",
    "finished",
    "last_byte",
    "start_tags",
    "end_tags",
    "ended_runs",
    "errors",
    "error_ends",
    "counted",
    "shown",
    "names",
    "step_status",
    "access_errors",
    "uninit_errors",
    "leak_errors",
    "possible_leaks",
    "free_errors",
    "critical_errors",
    "total_errors",
    "show_leaks",
    "awk_status",
    "not_shown",
    "record_kinds",
    "may_miss",
    "leaks_unknown",
    "listed",
    "unlisted",
    "races",
    "lock_orders",
    "api_errors",
    "fd_errors",
    "jumps",
    "other_errors",
    "other_kinds",
    "uninit_params",
    "unsure",
    "in_use",
    "unchecked",
]
NAME_VARIABLES_LEFT_SET = "".join(
    f'\n[ -z "${{{name}+set}}" ] || echo "{name} is still set" >&2'
    for name in STEP_VARIABLES
)


@pytest.mark.parametrize("step", ["summary", "leak-details"])
@pytest.mark.parametrize(
    "xml_text",
    [LEAKED, INCOMPLETE_REPORTS["cut-before-the-end-tag"]],
    ids=["complete", "incomplete"],
)
def test_memcheck_xml_steps_leave_no_temp_file_and_no_shell_variable(
    tmp_path, step, xml_text
):
    lines, stderr = _run_xml_step(
        tmp_path, step, xml_text, then=NAME_VARIABLES_LEFT_SET
    )

    assert stderr == ""
    assert lines
    assert list((tmp_path / "tmp").iterdir()) == []


@pytest.mark.parametrize(
    "step, header_lines, body",
    [
        ("summary", 4, [NO_TEMP_FILE, "", ANALYSIS_COMPLETE]),
        ("leak-details", 2, [NO_TEMP_FILE_LEAKS]),
    ],
    ids=["summary", "leak-details"],
)
def test_memcheck_xml_steps_report_a_temporary_file_they_cannot_create(
    tmp_path, step, header_lines, body
):
    lines, stderr = _run_xml_step(
        tmp_path,
        step,
        LEAKED,
        tmpdir=tmp_path / "missing",
        then=NAME_VARIABLES_LEFT_SET,
    )

    # mktemp says why it failed; the step gives no count and no verdict.
    assert "mktemp:" in stderr
    assert "syntax error" not in stderr
    assert "is still set" not in stderr
    assert lines[header_lines:] == body


COPY_NOT_WRITTEN = (
    "The temporary copy of the Memcheck XML output could not be written in full"
    " - analysis cannot be performed"
)
COPY_NOT_WRITTEN_LEAKS = (
    "The temporary copy of the Memcheck XML output could not be written in full"
    " for detailed leak analysis"
)


@pytest.mark.parametrize(
    "step, header_lines, body",
    [
        ("summary", 4, [COPY_NOT_WRITTEN, "", ANALYSIS_COMPLETE]),
        ("leak-details", 2, [COPY_NOT_WRITTEN_LEAKS]),
    ],
    ids=["summary", "leak-details"],
)
def test_memcheck_xml_steps_report_a_copy_they_cannot_write_in_full(
    tmp_path, step, header_lines, body
):
    # A sed that writes the first lines of the report, reads the rest and
    # fails, as one that runs out of disk space does.
    bin_dir = _stand_in(tmp_path / "bin", "sed", "head -n 5\ncat > /dev/null\nexit 4\n")

    lines, stderr = _run_xml_step(
        tmp_path, step, LEAKED, then=NAME_VARIABLES_LEFT_SET, path_dir=bin_dir
    )

    assert "syntax error" not in stderr
    assert "is still set" not in stderr
    assert lines[header_lines:] == body
    # The partial copy is deleted.
    assert list((tmp_path / "tmp").iterdir()) == []


def _tmp_is_writable():
    """Return whether a file can be made in /tmp, as the step's mktemp makes one."""
    try:
        handle, path = tempfile.mkstemp(prefix="memcheck-probe.", dir="/tmp")
    except OSError:
        return False
    os.close(handle)
    os.remove(path)
    return True


def test_memcheck_xml_summary_without_tmpdir_copies_the_report_under_tmp(tmp_path):
    """Without TMPDIR, the summary step copies the report under /tmp, then deletes it.

    A guard: it fails if the step stops falling back to /tmp, and, where /tmp
    can be written, if the step does not analyse the copy or leaves it behind.
    Where /tmp cannot be written, mktemp fails there and the step takes its
    no-temporary-file branch, so the test checks the template mktemp receives
    and skips the rest.
    """
    # A mktemp that notes the template it is given and each file it makes.
    mktemp = shutil.which("mktemp")
    templates = tmp_path / "templates"
    made = tmp_path / "made"
    bin_dir = _stand_in(
        tmp_path / "bin",
        "mktemp",
        f'printf "%s\\n" "$*" >> "{templates}"\n'
        f'file=$("{mktemp}" "$@") || exit $?\n'
        f'printf "%s\\n" "$file" >> "{made}"\n'
        'printf "%s\\n" "$file"\n',
    )

    lines, stderr = _run_analysis(
        tmp_path,
        _memcheck(tmp_path),
        "memcheck",
        "",
        LEAKED,
        tmpdir=WITHOUT_TMPDIR,
        path_dir=bin_dir,
    )

    assert "syntax error" not in stderr
    assert templates.read_text().splitlines() == ["/tmp/memcheck-records.XXXXXX"]
    if not _tmp_is_writable():
        pytest.skip("/tmp cannot be written here, so mktemp makes no copy there")
    assert made.exists(), "mktemp made no file under /tmp"
    [copy] = made.read_text().splitlines()
    assert _leak_text("Leak_DefinitelyLost") in lines
    assert HIGH in lines
    assert "Total issues found: 1" in lines
    assert NO_TEMP_FILE not in lines
    assert not os.path.exists(copy)


# The marker of each XML step, the file it writes, and the description the
# command builder gives it: when the step's last command fails, the builder
# adds 'Failed to generate <description>' to the setup log, and then always
# 'Generated <description>: <file>'.
XML_STEP_FILES = {
    "summary": (
        "=== Error Severity Assessment ===",
        f"{SERVICE}_memcheck_summary_{TIMESTAMP}.txt",
        "Memcheck memory error analysis and summary generation",
    ),
    "leak-details": (
        "Detailed Memory Leak Analysis",
        f"{SERVICE}_memcheck_leaks_{TIMESTAMP}.detailed.txt",
        "Detailed Memcheck leak analysis",
    ),
}
SETUP_LOG = f"{SERVICE}_exec_env_setup.log"


@pytest.mark.parametrize("step", ["summary", "leak-details"])
@pytest.mark.parametrize(
    "xml_text, written",
    [
        (LEAKED, True),
        (CLEAN_REPORT, True),
        (INCOMPLETE_REPORTS["cut-before-the-end-tag"], True),
        (LEAKED, False),
        (CLEAN_REPORT, False),
        (INCOMPLETE_REPORTS["cut-before-the-end-tag"], False),
    ],
    ids=[
        "leaked-written",
        "clean-written",
        "incomplete-written",
        "leaked-unwritable",
        "clean-unwritable",
        "incomplete-unwritable",
    ],
)
def test_memcheck_xml_steps_report_a_file_they_cannot_write(
    tmp_path, step, xml_text, written
):
    """A step whose file cannot be written ends in failure, and only then.

    Each row also checks that the step leaves none of its shell variables set,
    on the leak step's failure branch too. The leak step's unwritable rows show
    that a failed write reaches the builder's failure line. The other rows are
    guards: the leak step's written rows fail if that step always ends in
    failure, and the summary rows fail if its last command, which writes its
    closing line to the file, stops deciding how it ends.
    """
    marker, output, description = XML_STEP_FILES[step]
    # A directory where the step's file goes makes every write to it fail.
    before = "" if written else f"mkdir /app/logs/{output}\n"

    logs, stderr = _run_step(
        tmp_path,
        _memcheck(tmp_path, leak_check="full"),
        "memcheck",
        marker,
        "",
        xml_text,
        then=NAME_VARIABLES_LEFT_SET,
        before=before,
    )

    setup_log = (logs / SETUP_LOG).read_text().splitlines()
    failures = [] if written else [f"Failed to generate {description}"]
    assert setup_log == failures + [f"Generated {description}: {logs / output}"]
    assert "is still set" not in stderr


root_reads_any_mode = pytest.mark.skipif(
    os.geteuid() == 0, reason="root reads a file whatever its mode"
)


@root_reads_any_mode
def test_memcheck_xml_that_cannot_be_read_is_reported_unreadable(tmp_path):
    lines, stderr = _run_analysis(
        tmp_path, _memcheck(tmp_path), "memcheck", "", CLEAN_REPORT, xml_mode=0
    )

    assert stderr == ""
    assert UNREADABLE in lines
    assert INCOMPLETE not in lines
    assert "Invalid read/write operations:" not in lines
    assert not any("memory-safe" in line for line in lines)


@root_reads_any_mode
def test_memcheck_xml_leak_details_that_cannot_be_read_say_so(tmp_path):
    lines, stderr = _run_leak_details(tmp_path, LEAKED, xml_mode=0)

    assert stderr == ""
    assert lines[2:] == [UNREADABLE_LEAKS]


def test_memcheck_xml_with_uninitialised_values_is_not_called_memory_safe(tmp_path):
    lines, stderr = _run_analysis(
        tmp_path,
        _memcheck(tmp_path),
        "memcheck",
        "",
        _valgrind_xml(*["UninitCondition"] * 10, *["UninitValue"] * 2),
    )

    assert stderr == ""
    assert "⚠ LOW: 12 uninitialized value issues found" in lines
    assert "Total issues found: 12" in lines
    assert not any("memory-safe" in line for line in lines)


def test_memcheck_xml_without_errors_is_reported_clean(tmp_path):
    lines, stderr = _run_analysis(
        tmp_path, _memcheck(tmp_path), "memcheck", "", _valgrind_xml()
    )

    assert stderr == ""
    assert _after(lines, "Invalid read/write operations:") == "0"
    assert CLEAN in lines
    assert INCOMPLETE not in lines
    assert "Total issues found: 0" in lines


# What a complete XML report's summary adds when leak_check is 'no'.
FULL_CHECK_RAN = (
    "leak_check: 'no' has no effect with XML output: Valgrind ran the full leak check"
)


@pytest.mark.parametrize(
    "xml_text, result, grade",
    [
        (CLEAN_REPORT, "No memory leaks detected", CLEAN),
        (LEAKED, "Leak summary found:", HIGH),
    ],
    ids=["clean", "leaked"],
)
def test_memcheck_xml_with_leak_check_no_says_that_the_full_check_ran(
    tmp_path, xml_text, result, grade
):
    """With XML output valgrind checks for leaks in full, whatever leak_check is."""
    lines, stderr = _run_analysis(
        tmp_path, _memcheck(tmp_path, leak_check="no"), "memcheck", "", xml_text
    )

    assert stderr == ""
    section = _section(lines, "=== Memory Leak Analysis ===")
    assert section[0] == result
    assert section[-1] == FULL_CHECK_RAN
    assert lines.count(FULL_CHECK_RAN) == 1
    assert grade in lines


@pytest.mark.parametrize(
    "leak_check, xml_text, xml_mode",
    [
        ("summary", CLEAN_REPORT, None),
        ("full", CLEAN_REPORT, None),
        ("no", INCOMPLETE_REPORTS["cut-before-the-end-tag"], None),
        pytest.param("no", CLEAN_REPORT, 0, marks=root_reads_any_mode),
    ],
    ids=["summary", "full", "incomplete", "unreadable"],
)
def test_memcheck_xml_says_nothing_of_leak_check_otherwise(
    tmp_path, leak_check, xml_text, xml_mode
):
    """A guard: it fails if the line about leak_check is written in another case."""
    lines, stderr = _run_analysis(
        tmp_path,
        _memcheck(tmp_path, leak_check=leak_check),
        "memcheck",
        "",
        xml_text,
        xml_mode,
    )

    assert stderr == ""
    assert ANALYSIS_COMPLETE in lines
    assert not any("leak_check" in line for line in lines)


def test_memcheck_xml_missing_is_reported_as_not_found(tmp_path):
    lines, _ = _run_analysis(tmp_path, _memcheck(tmp_path), "memcheck", "")

    assert "Memcheck output file not found - analysis cannot be performed" in lines
    assert not any("memory-safe" in line for line in lines)


# One leak per case: a grep's trailing context would reach the next record.
@pytest.mark.parametrize(
    "kind", ["Leak_DefinitelyLost", "Leak_IndirectlyLost", "Leak_PossiblyLost"]
)
def test_memcheck_xml_leak_details_come_from_the_xml(tmp_path, kind):
    lines, _ = _run_leak_details(tmp_path, _valgrind_xml(kind))

    traces_at = lines.index("=== Leak Stack Traces ===")
    leaks = lines[lines.index("=== All Detected Memory Leaks ===") + 1 : traces_at]
    traces = lines[traces_at + 1 :]
    assert f"  <kind>{kind}</kind>" in leaks
    assert "No memory leaks found" not in lines
    # The stack traces section holds the definite leaks only.
    if kind == "Leak_DefinitelyLost":
        assert f"  <kind>{kind}</kind>" in traces
        assert "No definite leak stack traces found" not in lines
    else:
        assert f"  <kind>{kind}</kind>" not in traces
        assert "No definite leak stack traces found" in traces


def test_memcheck_xml_leak_details_keep_each_records_context(tmp_path):
    xml_text = _valgrind_xml("Leak_DefinitelyLost", frames=8)
    lines, _ = _run_leak_details(tmp_path, xml_text)

    record = xml_text.splitlines()
    kind_at = record.index("  <kind>Leak_DefinitelyLost</kind>")
    traces_at = lines.index("=== Leak Stack Traces ===")
    leaks = lines[lines.index("=== All Detected Memory Leaks ===") + 1 : traces_at - 1]
    # The kind line and the 20 lines after it; the stack traces keep 15.
    assert leaks == record[kind_at : kind_at + 21]
    assert lines[traces_at + 1 :] == record[kind_at : kind_at + 16]


def test_memcheck_xml_summary_lists_15_leaks_and_20_invalid_accesses(tmp_path):
    lines, stderr = _run_analysis(
        tmp_path,
        _memcheck(tmp_path),
        "memcheck",
        "",
        _valgrind_xml(*["InvalidRead"] * 21, *["Leak_DefinitelyLost"] * 16),
    )

    def listing(label):
        rest = lines[lines.index(label) + 1 :]
        return rest[: rest.index("")]

    assert stderr == ""
    leaks = [_leak_text("Leak_DefinitelyLost")] * 15
    assert listing("Leak summary found:") == [*leaks, _left_out(1, "report")]
    accesses = ["  <what>InvalidRead reported here</what>"] * 20
    assert listing("Invalid memory access detected - critical errors found") == [
        *accesses,
        _left_out(1, "report"),
    ]


NO_BLOCKS = "0 bytes in 0 blocks"
# What a leak check the program requests writes of a leak that is gone.
BLOCKS_GONE = "0 (-16) bytes in 0 (-1) blocks"
TEXT_FRAME = "==1==    at 0x4C2E0A: serve (server.c:10)\n"


def _valgrind_text(
    *headers,
    records=(),
    definitely=NO_BLOCKS,
    indirectly=NO_BLOCKS,
    possibly=NO_BLOCKS,
    track_origins=False,
):
    """Return memcheck text output with one error per header, as valgrind writes it.

    Valgrind writes the run's errors, then, with leak_check 'yes' or 'full',
    the loss records in records, and then its LEAK SUMMARY, whose lines hold
    definitely, indirectly and possibly. A block is still reachable in every
    log, so valgrind writes that summary. An error of an uninitialised value
    is followed by the value's origin when track_origins is set; otherwise
    the log ends with the advice to set that option.
    """
    errors = ""
    advice = ""
    for header in headers:
        errors += f"==1== {header}\n{TEXT_FRAME}"
        if "ninitialised" in header and track_origins:
            errors += "==1==  Uninitialised value was created by a heap allocation\n"
            errors += TEXT_FRAME
        elif "ninitialised" in header:
            advice = (
                "==1== Use --track-origins=yes to see where uninitialised values"
                " come from\n"
            )
        errors += "==1== \n"
    losses = "".join(f"==1== {record}\n{TEXT_FRAME}==1== \n" for record in records)
    found = len(headers) + len(records)
    return (
        "==1== Memcheck, a memory error detector\n"
        "==1== Command: ./server\n"
        "==1== \n"
        f"{errors}"
        "==1== HEAP SUMMARY:\n"
        "==1==     in use at exit: 48 bytes in 3 blocks\n"
        "==1== \n"
        f"{losses}"
        "==1== LEAK SUMMARY:\n"
        f"==1==    definitely lost: {definitely}\n"
        f"==1==    indirectly lost: {indirectly}\n"
        f"==1==      possibly lost: {possibly}\n"
        "==1==    still reachable: 16 bytes in 1 blocks\n"
        "==1==         suppressed: 0 bytes in 0 blocks\n"
        "==1== \n"
        f"{advice}"
        "==1== For lists of detected and suppressed errors, rerun with: -s\n"
        f"==1== ERROR SUMMARY: {found} errors from {found} contexts\n"
    )


def _loss_record(kind, blocks="16 bytes in 1 blocks"):
    """Return the first line of a loss record, without valgrind's prefix."""
    return f"{blocks} are {kind} lost in loss record 1 of 1"


def _of_process_2(log_text):
    """Return log_text as a second process writes it into the same log."""
    return log_text.replace("==1==", "==2==")


def _run_text_summary(tmp_path, log_text, then=""):
    """Run memcheck's text summary step; return its file's lines and the stderr."""
    return _run_analysis(
        tmp_path,
        _memcheck(tmp_path, output_format="text"),
        "memcheck",
        log_text,
        then=then,
    )


def _run_text_leak_details(tmp_path, log_text):
    """Run memcheck's text leak step; return its two sections' lines."""
    logs, stderr = _run_step(
        tmp_path,
        _memcheck(tmp_path, output_format="text", leak_check="full"),
        "memcheck",
        "Detailed Memory Leak Analysis",
        log_text,
    )
    assert stderr == ""
    [details] = logs.glob(f"{SERVICE}_memcheck_leaks_*.detailed.txt")
    lines = details.read_text().splitlines()
    traces_at = lines.index("=== Leak Stack Traces ===")
    leaks_at = lines.index("=== All Detected Memory Leaks ===")
    return lines[leaks_at + 1 : traces_at - 1], lines[traces_at + 1 :]


def _run_text_step(tmp_path, step, log_text, **run):
    """Run memcheck's text summary or leak step; return its lines and the stderr.

    The text steps have the markers and the files of the XML steps. run holds
    _run_step's then, path_dir and before.
    """
    marker, output, _ = XML_STEP_FILES[step]
    logs, stderr = _run_step(
        tmp_path,
        _memcheck(tmp_path, output_format="text", leak_check="full"),
        "memcheck",
        marker,
        log_text,
        **run,
    )
    return (logs / output).read_text().splitlines(), stderr


PREAMBLE = "==1== Memcheck, a memory error detector\n==1== Command: ./server\n==1== \n"
HEAP_SUMMARY = (
    "==1== HEAP SUMMARY:\n==1==     in use at exit: 0 bytes in 0 blocks\n==1== \n"
)
ALL_FREED = "==1== All heap blocks were freed -- no leaks are possible\n==1== \n"
JUMP = "Jump to the invalid address stated on the next line"
OVERLAP = "Source and destination overlap in memcpy(0x1F, 0x2F, 21)"
JUMPED = "Jump to an invalid address detected - critical errors found"
OTHER_KINDS = "Errors of other kinds:"


def _other_kinds(count):
    """Return the grade of errors none of memcheck's four categories holds."""
    return f"⚠ MEDIUM: {count} errors of other kinds found"


def _in_use(processes):
    """Return what a text summary says of the memory in use at the end."""
    return (
        "Not graded: memory still in use at the end"
        f" ({processes} process(es) with still reachable blocks)"
    )


def _closing(errors, contexts=None):
    """Return the line valgrind closes a process with, without its prefix."""
    return (
        f"ERROR SUMMARY: {errors} errors from {contexts or errors} contexts"
        " (suppressed: 0 from 0)"
    )


CLOSED_WITH_0 = f"==1== {_closing(0)}\n"
FREED_LOG = PREAMBLE + HEAP_SUMMARY + ALL_FREED + CLOSED_WITH_0

# Logs that show a run without a memory error and without a lost block: every
# process is closed with 0 errors, after a leak check at its exit.
LEAKLESS_LOGS = {
    "only-reachable": _valgrind_text(),
    "leak-gone": _valgrind_text(definitely=BLOCKS_GONE),
    "all-freed": FREED_LOG,
    "time-stamps": FREED_LOG.replace("==1== ", "==00:00:00:01.234 1== "),
    "two-processes": FREED_LOG + _of_process_2(_valgrind_text()),
    "a-leak-check-the-program-requests": PREAMBLE
    + "==1== LEAK SUMMARY:\n==1==    definitely lost: 0 bytes in 0 blocks\n"
    + HEAP_SUMMARY
    + ALL_FREED
    + CLOSED_WITH_0,
    # -s writes the closing line again, after a list that is empty here.
    "closed-twice": FREED_LOG + CLOSED_WITH_0,
    # --show-error-list=all lists the suppressed errors too.
    "a-suppressed-error-listed": FREED_LOG
    + "==1== \n==1== 1 errors (suppressed by a-known-read) in context 1 of 1:\n"
    + f"==1== Invalid read of size 4\n{TEXT_FRAME}"
    + CLOSED_WITH_0,
    "number-used-again": FREED_LOG + CLOSED_WITH_0 + FREED_LOG,
    # A child a fork makes writes no preamble.
    "number-used-again-by-a-forked-child": FREED_LOG
    + HEAP_SUMMARY
    + ALL_FREED
    + CLOSED_WITH_0,
    # Under --trace-children=yes a program another one replaces is not closed.
    "replaced-by-another-program": PREAMBLE + FREED_LOG,
}


@pytest.mark.parametrize(
    "log_text", list(LEAKLESS_LOGS.values()), ids=list(LEAKLESS_LOGS)
)
def test_memcheck_text_summary_of_a_log_that_loses_no_block_is_clean(
    tmp_path, log_text
):
    lines, stderr = _run_text_summary(tmp_path, log_text)

    assert stderr == ""
    assert [_after(lines, each) for each in COUNT_LABELS] == ["0"] * 4
    assert _after(lines, "=== Memory Leak Analysis ===") == "No memory leaks detected"
    assert CLEAN in lines
    assert "Total issues found: 0" in lines


NO_VALGRIND_LINE = (
    "The log holds no Valgrind line: the run was stopped early, or Valgrind ran with -q"
)


def _not_closed(pid):
    """Return what is said of a process without a closing line."""
    return (
        f"Process {pid} has no closing ERROR SUMMARY line: it was stopped early or"
        " replaced by another program, or Valgrind ran with -q"
    )


def _not_checked(pid):
    """Return what is said of a process without a leak check at its exit."""
    return f"Process {pid} has no leak check at its exit"


def _closed_with(pid, closing):
    """Return what is said of a process that valgrind closed with errors."""
    return f"Valgrind closed process {pid} with: {closing}"


# Logs that hold no error a category counts and no lost block, and do not show
# that the program has none; and what is said of each. The number of errors of
# other kinds stands in OTHERS_IN_UNPROVEN_LOGS.
UNPROVEN_LOGS = {
    "error-of-another-kind": (
        _valgrind_text(JUMP),
        [_closed_with(1, "ERROR SUMMARY: 1 errors from 1 contexts")],
    ),
    "errors-counted-with-commas": (
        FREED_LOG.replace(_closing(0), _closing("1,024", "1,000")),
        [_closed_with(1, _closing("1,024", "1,000"))],
    ),
    # A record of a block that is gone is an error the closing line counts.
    "leak-gone-with-its-record": (
        _valgrind_text(
            records=[_loss_record("definitely", BLOCKS_GONE)], definitely=BLOCKS_GONE
        ),
        [_closed_with(1, "ERROR SUMMARY: 1 errors from 1 contexts")],
    ),
    # What leak_check 'no' leaves.
    "no-leak-check": (PREAMBLE + HEAP_SUMMARY + CLOSED_WITH_0, [_not_checked(1)]),
    "error-of-another-kind-and-no-leak-check": (
        PREAMBLE + HEAP_SUMMARY + f"==1== {_closing(2)}\n",
        [_not_checked(1), _closed_with(1, _closing(2))],
    ),
    "a-requested-leak-check-and-none-at-exit": (
        PREAMBLE
        + "==1== LEAK SUMMARY:\n==1==    definitely lost: 0 bytes in 0 blocks\n"
        + HEAP_SUMMARY
        + CLOSED_WITH_0,
        [_not_checked(1)],
    ),
    # No count holds the error it adds, so the later closing line is shown.
    "closed-with-0-and-again-with-an-error": (
        FREED_LOG + f"==1== {_closing(1)}\n",
        [_closed_with(1, _closing(1))],
    ),
    "closed-with-errors-twice": (
        PREAMBLE + ALL_FREED + f"==1== {_closing(2)}\n==1== {_closing(3)}\n",
        [_closed_with(1, _closing(2))],
    ),
    # What follows the closing line, but for the errors -s lists again, is
    # another process's.
    "number-used-again-and-killed": (FREED_LOG + PREAMBLE, [_not_closed(1)]),
    "number-used-again-and-cut-in-the-preamble": (
        FREED_LOG + "==1== Memcheck, a memory error detector\n",
        [_not_closed(1)],
    ),
    "number-used-again-by-a-forked-child-and-no-leak-check": (
        FREED_LOG + HEAP_SUMMARY + CLOSED_WITH_0,
        [_not_checked(1)],
    ),
    "number-used-again-with-time-stamps": (
        (FREED_LOG + PREAMBLE).replace("==1== ", "==00:00:00:01.234 1== "),
        [_not_closed(1)],
    ),
    "number-used-again-and-no-leak-check": (
        FREED_LOG + PREAMBLE + HEAP_SUMMARY + CLOSED_WITH_0,
        [_not_checked(1)],
    ),
    "number-used-again-and-closed-with-an-error": (
        FREED_LOG + _valgrind_text(JUMP),
        [_closed_with(1, "ERROR SUMMARY: 1 errors from 1 contexts")],
    ),
    "closed-with-an-error-and-number-used-again": (
        _valgrind_text(JUMP) + FREED_LOG,
        [_closed_with(1, "ERROR SUMMARY: 1 errors from 1 contexts")],
    ),
    "closed-with-an-error-and-number-used-again-and-killed": (
        _valgrind_text(JUMP) + _of_process_2(PREAMBLE) + PREAMBLE,
        [
            _not_closed(2),
            _not_closed(1),
            _closed_with(1, "ERROR SUMMARY: 1 errors from 1 contexts"),
        ],
    ),
    "empty": ("", [NO_VALGRIND_LINE]),
    "preamble-only": (PREAMBLE, [_not_closed(1)]),
    "preamble-only-with-time-stamps": (
        PREAMBLE.replace("==1== ", "==00:00:00:01.234 1== "),
        [_not_closed(1)],
    ),
    "command-that-names-the-summaries": (
        PREAMBLE.replace("./server", f"./server LEAK SUMMARY: {_closing(0)}"),
        [_not_closed(1)],
    ),
    "command-that-names-a-leak-summary-of-a-closed-process": (
        PREAMBLE.replace("./server", "./server LEAK SUMMARY:") + CLOSED_WITH_0,
        [_not_checked(1)],
    ),
    "cut-inside-the-leak-summary": (
        _cut_after(
            _valgrind_text(definitely="16 bytes in 1 blocks"), "definitely lost: "
        ),
        [_not_closed(1)],
    ),
    "cut-before-the-closing-line": (
        FREED_LOG.replace(CLOSED_WITH_0, ""),
        [_not_closed(1)],
    ),
    # The start of '10 errors' as well as of '1 errors'.
    "cut-inside-the-closing-count": (
        FREED_LOG.replace(CLOSED_WITH_0, "==1== ERROR SUMMARY: 1"),
        [_not_closed(1)],
    ),
    "cut-after-the-closing-count": (
        _cut_after(FREED_LOG, "ERROR SUMMARY: 0 errors"),
        [_not_closed(1)],
    ),
    "clean-process-before-a-cut-one": (
        FREED_LOG + _of_process_2(PREAMBLE),
        [_not_closed(2)],
    ),
    "clean-process-after-a-cut-one": (
        PREAMBLE + _of_process_2(FREED_LOG),
        [_not_closed(1)],
    ),
    # What makes a result unknown is named first, whatever the log's order.
    "three-processes-that-each-fail": (
        _valgrind_text(JUMP).replace("==1==", "==3==")
        + _of_process_2(PREAMBLE + HEAP_SUMMARY + CLOSED_WITH_0)
        + PREAMBLE,
        [
            _not_closed(1),
            _not_checked(2),
            _closed_with(3, "ERROR SUMMARY: 1 errors from 1 contexts"),
        ],
    ),
}


# How many errors of other kinds each of them holds, when it holds one: the
# listed bad jump, or what valgrind counted and the log does not list.
JUMPS_IN_UNPROVEN_LOGS = {
    "error-of-another-kind": 1,
    "number-used-again-and-closed-with-an-error": 1,
    "closed-with-an-error-and-number-used-again": 1,
    "closed-with-an-error-and-number-used-again-and-killed": 1,
    "three-processes-that-each-fail": 1,
}
OTHERS_IN_UNPROVEN_LOGS = {
    **JUMPS_IN_UNPROVEN_LOGS,
    "errors-counted-with-commas": 1000,
    "error-of-another-kind-and-no-leak-check": 2,
    "closed-with-0-and-again-with-an-error": 1,
    "closed-with-errors-twice": 2,
}


def _is_complete(reasons):
    """Return whether these reasons leave every process a closing line."""
    return NO_VALGRIND_LINE not in reasons and not any(
        "has no closing" in reason for reason in reasons
    )


@pytest.mark.parametrize("name", list(UNPROVEN_LOGS))
def test_memcheck_text_summary_says_why_a_log_does_not_show_a_clean_run(tmp_path, name):
    """A log that states its leak result shows it, whatever other errors it counts."""
    log_text, reasons = UNPROVEN_LOGS[name]
    others = OTHERS_IN_UNPROVEN_LOGS.get(name, 0)
    lines, stderr = _run_text_summary(tmp_path, log_text)

    leaks_known = _is_complete(reasons) and not any(
        "has no leak check" in reason for reason in reasons
    )
    assert stderr == ""
    assert [_after(lines, each) for each in COUNT_LABELS] == ["0"] * 4
    assert _section(lines, "=== Memory Leak Analysis ===") == [
        "No memory leaks detected" if leaks_known else SEE_THE_REASON
    ]
    severity = _section(lines, "=== Error Severity Assessment ===")
    if others:
        assert _after(lines, OTHER_KINDS) == str(others)
        grade = CRITICAL if name in JUMPS_IN_UNPROVEN_LOGS else _other_kinds(others)
        assert severity[0] == grade
        severity = severity[2:]
    else:
        assert OTHER_KINDS not in lines
    in_use = log_text.count("still reachable: 16 bytes")
    assert severity == [*reasons, *([_in_use(in_use)] if in_use else [])]
    assert CLEAN not in lines
    assert f"Total issues found: {others}" in lines


@pytest.mark.parametrize("output_format", ["text", "xml"])
def test_memcheck_summary_shows_the_leak_result_beside_an_invalid_read(
    tmp_path, output_format
):
    """Every block is freed: both formats of the run say that no memory leaked."""
    freed_after_a_read = (
        PREAMBLE
        + f"==1== {READ}\n{TEXT_FRAME}==1== \n"
        + HEAP_SUMMARY
        + ALL_FREED
        + f"==1== {_closing(1)}\n"
    )
    text = output_format == "text"

    lines, stderr = _run_analysis(
        tmp_path,
        _memcheck(tmp_path, output_format=output_format),
        "memcheck",
        freed_after_a_read if text else "",
        None if text else _valgrind_xml("InvalidRead"),
    )

    assert stderr == ""
    assert _after(lines, "Invalid read/write operations:") == "1"
    assert _section(lines, "=== Memory Leak Analysis ===") == [
        "No memory leaks detected"
    ]
    assert CRITICAL in lines
    assert "Total issues found: 1" in lines


@pytest.mark.parametrize(
    "log_text, reasons", list(UNPROVEN_LOGS.values()), ids=list(UNPROVEN_LOGS)
)
def test_memcheck_text_leak_details_say_why_a_log_does_not_show_a_clean_run(
    tmp_path, log_text, reasons
):
    leaks, traces = _run_text_leak_details(tmp_path, log_text)

    assert leaks == reasons
    assert traces == ["No definite leak stack traces found"]


MEDIUM = "⚠ MEDIUM: 1 possible memory leaks found"


@pytest.mark.parametrize(
    "log_text, grade, reason",
    [
        (
            _cut_after(_valgrind_text("Invalid read of size 4"), TEXT_FRAME),
            CRITICAL,
            _not_closed(1),
        ),
        (
            _valgrind_text(definitely="16 bytes in 1 blocks") + _of_process_2(PREAMBLE),
            HIGH,
            _not_closed(2),
        ),
        (
            _valgrind_text(possibly="16 bytes in 1 blocks") + _of_process_2(PREAMBLE),
            MEDIUM,
            _not_closed(2),
        ),
        (
            f"==1== Use of uninitialised value of size 8\n==1== {_closing(1)}\n",
            LOW,
            _not_checked(1),
        ),
    ],
    ids=["critical", "high", "medium", "low"],
)
def test_memcheck_text_summary_says_beside_a_grade_what_the_log_does_not_show(
    tmp_path, log_text, grade, reason
):
    lines, stderr = _run_text_summary(tmp_path, log_text)

    assert stderr == ""
    severity = _section(lines, "=== Error Severity Assessment ===")
    assert severity[0] == grade
    assert reason in severity
    # The reason stands for no error of its own.
    assert "Total issues found: 1" in lines


def test_memcheck_text_summary_adds_nothing_to_a_grade_when_the_log_is_whole(tmp_path):
    """A leak summary counts no error, so valgrind closes a leaking run with 0.

    A guard: it fails if the summary doubts a log that shows its whole result.
    """
    lines, stderr = _run_text_summary(
        tmp_path, _valgrind_text(definitely="16 bytes in 1 blocks")
    )

    assert stderr == ""
    assert _section(lines, "=== Error Severity Assessment ===") == [
        HIGH,
        "   Memory is not being properly freed",
        _in_use(1),
    ]


@pytest.mark.parametrize(
    "kind, lost, grade",
    [
        ("definitely", "16 bytes in 1 blocks", HIGH),
        ("definitely", "1,024 bytes in 1,000 blocks", HIGH),
        # What a lost malloc(0) gives.
        ("definitely", "0 bytes in 1 blocks", HIGH),
        # The same, from a leak check the program requests.
        ("definitely", "0 (+0) bytes in 1 (+1) blocks", HIGH),
        ("indirectly", "16 bytes in 1 blocks", HIGH),
        ("possibly", "16 bytes in 1 blocks", MEDIUM),
        ("possibly", "0 bytes in 2 blocks", MEDIUM),
    ],
    ids=[
        "definitely",
        "definitely-with-commas",
        "definitely-of-no-bytes",
        "definitely-of-no-bytes-with-deltas",
        "indirectly",
        "possibly",
        "possibly-of-no-bytes",
    ],
)
def test_memcheck_text_summary_counts_and_grades_each_kind_of_leak(
    tmp_path, kind, lost, grade
):
    lines, stderr = _run_text_summary(tmp_path, _valgrind_text(**{kind: lost}))

    assert stderr == ""
    assert [_after(lines, each) for each in COUNT_LABELS] == ["0", "0", "1", "0"]
    assert _after(lines, "=== Memory Leak Analysis ===") == "Leak summary found:"
    assert any(line.endswith(f"{kind} lost: {lost}") for line in lines)
    assert grade in lines
    assert "Total issues found: 1" in lines


def test_memcheck_text_summary_counts_summary_lines_before_loss_records(tmp_path):
    """A full leak check's loss records do not add to the LEAK SUMMARY's lines."""
    lines, stderr = _run_text_summary(
        tmp_path,
        _valgrind_text(
            records=[
                "8 bytes in 1 blocks are definitely lost in loss record 1 of 3",
                "8 bytes in 1 blocks are definitely lost in loss record 2 of 3",
                "8 bytes in 1 blocks are possibly lost in loss record 3 of 3",
            ],
            definitely="16 bytes in 2 blocks",
            indirectly="8 bytes in 1 blocks",
            possibly="8 bytes in 1 blocks",
        ),
    )

    assert stderr == ""
    assert _after(lines, "Memory leaks detected:") == "3"
    assert _after(lines, "=== Memory Leak Analysis ===") == "Leak summary found:"
    assert "⚠ HIGH: 2 definite or indirect memory leaks found" in lines
    assert "Total issues found: 3" in lines


def test_memcheck_text_summary_counts_the_leak_summary_of_each_process(tmp_path):
    """Two processes that write one log and lose the same kind count twice."""
    log_text = _valgrind_text(definitely="16 bytes in 1 blocks")
    lines, stderr = _run_text_summary(tmp_path, log_text + _of_process_2(log_text))

    assert stderr == ""
    assert _after(lines, "Memory leaks detected:") == "2"
    assert "⚠ HIGH: 2 definite or indirect memory leaks found" in lines


def _with_repeats(log_text, *errors):
    """Return a closed log as -s leaves it: each error again, and its last line."""
    repeats = "".join(
        f"==1== \n==1== 1 errors in context {number} of {len(errors)}:\n"
        f"==1== {error}\n{TEXT_FRAME}"
        for number, error in enumerate(errors, 1)
    )
    return f"{log_text}{repeats}==1== \n{log_text.splitlines()[-1]}\n"


@pytest.mark.parametrize(
    "header, label, grade",
    [
        ("Invalid read of size 4", "Invalid read/write operations:", CRITICAL),
        ("Invalid free() / delete", "Invalid free operations:", CRITICAL),
        (
            "Syscall param write(buf) points to uninitialised byte(s)",
            "Use of uninitialized values:",
            LOW,
        ),
    ],
    ids=["access", "free", "uninitialised"],
)
def test_memcheck_text_summary_counts_an_error_valgrind_repeats_once(
    tmp_path, header, label, grade
):
    log_text = _with_repeats(_valgrind_text(header), header)
    assert log_text.count(header) == 2

    lines, stderr = _run_text_summary(tmp_path, log_text)

    assert stderr == ""
    assert [_after(lines, each) for each in COUNT_LABELS] == [
        "1" if each == label else "0" for each in COUNT_LABELS
    ]
    assert grade in lines
    assert "Total issues found: 1" in lines
    # Only the invalid accesses are listed: once too.
    listed = 1 if label == "Invalid read/write operations:" else 0
    assert lines.count(f"==1== {header}") == listed


def test_memcheck_text_summary_counts_a_process_after_another_has_closed(tmp_path):
    """The lines left out are those of the process that has closed, and no other."""
    read = "Invalid read of size 4"
    closed = _with_repeats(_valgrind_text(read), read)
    lines, stderr = _run_text_summary(tmp_path, closed + _of_process_2(closed))

    assert stderr == ""
    assert _after(lines, "Invalid read/write operations:") == "2"
    assert "Total issues found: 2" in lines


READ = "Invalid read of size 4"
CUT_IN_A_REPEATED_ERROR = _cut_after(
    _with_repeats(_valgrind_text(READ), READ),
    f"1 errors in context 1 of 1:\n==1== {READ}\n",
)


@pytest.mark.parametrize(
    "log_text, count, reasons",
    [
        (
            FREED_LOG + _cut_after(_valgrind_text(READ), TEXT_FRAME),
            1,
            [_not_closed(1)],
        ),
        (
            FREED_LOG + _with_repeats(_valgrind_text(READ), READ),
            1,
            [_closed_with(1, "ERROR SUMMARY: 1 errors from 1 contexts")],
        ),
        (
            _with_repeats(_valgrind_text(READ), READ) + FREED_LOG,
            1,
            [_closed_with(1, "ERROR SUMMARY: 1 errors from 1 contexts")],
        ),
        # A child a fork makes writes no preamble.
        (FREED_LOG + f"==1== {READ}\n{TEXT_FRAME}", 1, [_not_closed(1)]),
        (
            FREED_LOG
            + f"==1== {READ}\n{TEXT_FRAME}==1== \n"
            + HEAP_SUMMARY
            + ALL_FREED
            + f"==1== {_closing(1)}\n",
            1,
            [_closed_with(1, _closing(1))],
        ),
        # Its log ends inside what -s lists again, and another process's begins.
        (
            CUT_IN_A_REPEATED_ERROR + PREAMBLE + f"==1== {READ}\n{TEXT_FRAME}",
            2,
            [
                _not_closed(1),
                _closed_with(1, "ERROR SUMMARY: 1 errors from 1 contexts"),
            ],
        ),
        (
            CUT_IN_A_REPEATED_ERROR + HEAP_SUMMARY + CLOSED_WITH_0,
            1,
            [
                _not_checked(1),
                _closed_with(1, "ERROR SUMMARY: 1 errors from 1 contexts"),
            ],
        ),
        # The program before the one that replaces it has its error counted too.
        (
            _cut_after(_valgrind_text(READ), TEXT_FRAME) + _valgrind_text(READ),
            2,
            [_closed_with(1, "ERROR SUMMARY: 1 errors from 1 contexts")],
        ),
    ],
    ids=[
        "clean-then-killed",
        "clean-then-error",
        "error-then-clean",
        "clean-then-forked-and-killed",
        "clean-then-forked-with-an-error",
        "cut-in-a-repeated-error-then-killed",
        "cut-in-a-repeated-error-then-forked",
        "replaced",
    ],
)
def test_memcheck_text_summary_counts_the_errors_of_a_number_used_again(
    tmp_path, log_text, count, reasons
):
    """Two processes, or two programs of one process, write under one number."""
    lines, stderr = _run_text_summary(tmp_path, log_text)

    assert stderr == ""
    assert _after(lines, "Invalid read/write operations:") == str(count)
    assert f"Total issues found: {count}" in lines
    severity = _section(lines, "=== Error Severity Assessment ===")
    assert severity[0] == CRITICAL.replace("1", str(count))
    in_use = log_text.count("still reachable: 16 bytes")
    assert severity[2:] == [*reasons, *([_in_use(in_use)] if in_use else [])]


def test_memcheck_text_summary_counts_the_leak_of_a_forked_childs_number(tmp_path):
    """A leak check without records closes a process that leaks with 0 errors."""
    lines, stderr = _run_text_summary(
        tmp_path,
        FREED_LOG
        + HEAP_SUMMARY
        + "==1== LEAK SUMMARY:\n==1==    definitely lost: 16 bytes in 1 blocks\n"
        + CLOSED_WITH_0,
    )

    assert stderr == ""
    assert _after(lines, "Memory leaks detected:") == "1"
    assert CLEAN not in lines


def test_memcheck_text_leak_details_list_the_leak_of_a_number_used_again(tmp_path):
    leaks, traces = _run_text_leak_details(
        tmp_path, FREED_LOG + _cut_after(_full_log("definitely"), TEXT_FRAME)
    )

    record = f"==1== {_loss_record('definitely')}"
    assert leaks == traces == [record, TEXT_FRAME.rstrip("\n")]


def test_memcheck_text_leak_details_list_a_record_valgrind_repeats_once(tmp_path):
    record = _loss_record("definitely")
    leaks, traces = _run_text_leak_details(
        tmp_path, _with_repeats(_full_log("definitely"), record)
    )

    assert [leaks.count(f"==1== {record}"), traces.count(f"==1== {record}")] == [1, 1]


def test_memcheck_text_summary_lists_the_leak_of_a_third_process(tmp_path):
    """The listing holds the lines of the lost blocks, whatever comes before them."""
    clean = _valgrind_text()
    leaking = _valgrind_text(
        definitely="16 bytes in 1 blocks", possibly="8 bytes in 1 blocks"
    ).replace("==1==", "==3==")
    lines, stderr = _run_text_summary(tmp_path, clean + _of_process_2(clean) + leaking)

    assert stderr == ""
    assert _section(lines, "=== Memory Leak Analysis ===") == [
        "Leak summary found:",
        "==3==    definitely lost: 16 bytes in 1 blocks",
        "==3==      possibly lost: 8 bytes in 1 blocks",
    ]


def test_memcheck_text_summary_lists_15_summary_lines(tmp_path):
    log_text = _valgrind_text(definitely="16 bytes in 1 blocks")
    lines, stderr = _run_text_summary(
        tmp_path,
        "".join(log_text.replace("==1==", f"=={pid}==") for pid in range(1, 21)),
    )

    assert stderr == ""
    assert _after(lines, "Memory leaks detected:") == "20"
    assert _section(lines, "Leak summary found:") == [
        *(
            f"=={pid}==    definitely lost: 16 bytes in 1 blocks"
            for pid in range(1, 16)
        ),
        _left_out(5),
    ]


RECORDS_FOUND = "Loss records found, not counted by any LEAK SUMMARY:"


def _full_log(kind):
    """Return a full leak check's log with one loss record of a kind."""
    return _valgrind_text(
        records=[_loss_record(kind)], **{kind: "16 bytes in 1 blocks"}
    )


def _quiet_log(*records):
    """Return all that -q leaves of a log with these loss records."""
    return "".join(f"==1== {record}\n{TEXT_FRAME}==1== \n" for record in records)


# What a loss record says was lost, and a log that holds that record but no
# LEAK SUMMARY line of its kind that holds a block. The quiet logs ran to their
# end; the others were cut short.
UNSUMMARISED_LOGS = {
    "quiet-definitely": (
        "16 bytes in 1 blocks are definitely lost",
        _quiet_log(_loss_record("definitely")),
    ),
    "quiet-indirectly": (
        "16 bytes in 1 blocks are indirectly lost",
        _quiet_log(_loss_record("indirectly")),
    ),
    "quiet-possibly": (
        "16 bytes in 1 blocks are possibly lost",
        _quiet_log(_loss_record("possibly")),
    ),
    # What a lost malloc(0) gives.
    "quiet-definitely-of-no-bytes": (
        "0 bytes in 1 blocks are definitely lost",
        _quiet_log(_loss_record("definitely", "0 bytes in 1 blocks")),
    ),
    "cut-inside-the-record": (
        "16 bytes in 1 blocks are definitely lost",
        _cut_after(_full_log("definitely"), "are definitely lost"),
    ),
    "cut-after-the-record": (
        "16 bytes in 1 blocks are definitely lost",
        _cut_after(_full_log("definitely"), f"1 of 1\n{TEXT_FRAME}"),
    ),
    "cut-after-the-summary-title": (
        "16 bytes in 1 blocks are definitely lost",
        _cut_after(_full_log("definitely"), "LEAK SUMMARY:\n"),
    ),
    "cut-inside-the-summary": (
        "16 bytes in 1 blocks are possibly lost",
        _cut_after(_full_log("possibly"), f"indirectly lost: {NO_BLOCKS}\n"),
    ),
    "cut-beside-a-clean-process": (
        "16 bytes in 1 blocks are definitely lost",
        _of_process_2(_valgrind_text())
        + _cut_after(_full_log("definitely"), f"1 of 1\n{TEXT_FRAME}"),
    ),
}


@pytest.mark.parametrize(
    "lost, log_text", list(UNSUMMARISED_LOGS.values()), ids=list(UNSUMMARISED_LOGS)
)
def test_memcheck_text_summary_counts_a_loss_record_no_summary_line_counts(
    tmp_path, lost, log_text
):
    lines, stderr = _run_text_summary(tmp_path, log_text)

    assert stderr == ""
    assert [_after(lines, each) for each in COUNT_LABELS] == ["0", "0", "1", "0"]
    # The section lists the record, and no LEAK SUMMARY of another process.
    listing = lines[lines.index("=== Memory Leak Analysis ===") + 1 :]
    assert listing[0] == RECORDS_FOUND
    [record] = listing[1 : listing.index("")]
    assert lost in record
    assert (MEDIUM if "possibly" in lost else HIGH) in lines
    assert "Total issues found: 1" in lines


def test_memcheck_text_summary_lists_15_loss_records(tmp_path):
    records = [
        f"8 bytes in 1 blocks are definitely lost in loss record {number} of 20"
        for number in range(1, 21)
    ]
    lines, stderr = _run_text_summary(tmp_path, _quiet_log(*records))

    assert stderr == ""
    assert _after(lines, "Memory leaks detected:") == "20"
    listing = lines[lines.index(RECORDS_FOUND) + 1 :]
    assert listing[: listing.index("")] == [
        *(f"==1== {each}" for each in records[:15]),
        _left_out(5),
    ]


@pytest.mark.parametrize(
    "summarised, recorded", [("possibly", "definitely"), ("definitely", "possibly")]
)
def test_memcheck_text_summary_counts_each_kind_from_its_own_source(
    tmp_path, summarised, recorded
):
    """One process's summary line of a kind does not hide a record of another kind."""
    lines, stderr = _run_text_summary(
        tmp_path,
        _of_process_2(_valgrind_text(**{summarised: "16 bytes in 1 blocks"}))
        + _cut_after(_full_log(recorded), f"1 of 1\n{TEXT_FRAME}"),
    )

    assert stderr == ""
    assert _after(lines, "Memory leaks detected:") == "2"
    [title, summary_line, records_title, record] = _section(
        lines, "=== Memory Leak Analysis ==="
    )
    assert title == "Leak summary found:"
    assert summary_line.endswith(f" {summarised} lost: 16 bytes in 1 blocks")
    assert records_title == RECORDS_FOUND
    assert record == f"==1== {_loss_record(recorded)}"
    assert HIGH in lines
    assert "Total issues found: 2" in lines


def test_memcheck_text_summary_lists_no_record_a_summary_line_counts(tmp_path):
    """A full leak check writes both; only the kind without a summary line is listed."""
    cut = _cut_after(_full_log("possibly"), f"1 of 1\n{TEXT_FRAME}")
    lines, stderr = _run_text_summary(
        tmp_path, _full_log("definitely") + _of_process_2(cut)
    )

    assert stderr == ""
    assert _section(lines, "=== Memory Leak Analysis ===") == [
        "Leak summary found:",
        "==1==    definitely lost: 16 bytes in 1 blocks",
        RECORDS_FOUND,
        f"==2== {_loss_record('possibly')}",
    ]


@pytest.mark.parametrize(
    "header",
    ["Invalid free() / delete / delete[] / realloc()", "Mismatched free() / delete"],
    ids=["invalid", "mismatched"],
)
def test_memcheck_text_summary_grades_each_invalid_free_critical(tmp_path, header):
    """A free that does not match its allocation is graded as an invalid free is."""
    lines, stderr = _run_text_summary(tmp_path, _valgrind_text(header))

    assert stderr == ""
    assert _after(lines, "Invalid free operations:") == "1"
    assert CRITICAL in lines
    assert "Total issues found: 1" in lines


@pytest.mark.parametrize("track_origins", [False, True], ids=["default", "origins"])
@pytest.mark.parametrize(
    "header",
    [
        "Conditional jump or move depends on uninitialised value(s)",
        "Use of uninitialised value of size 8",
        "Syscall param write(buf) points to uninitialised byte(s)",
        "Syscall param exit_group(status) contains uninitialised byte(s)",
        "Uninitialised byte(s) found during client check request",
    ],
    ids=["condition", "use", "syscall-points-to", "syscall-contains", "client-check"],
)
def test_memcheck_text_summary_counts_each_uninitialised_error_once(
    tmp_path, header, track_origins
):
    """Only the header of the error counts.

    Neither the value's origin nor the advice to turn --track-origins on,
    which ends the log when that option is off, is an error of its own.
    """
    lines, stderr = _run_text_summary(
        tmp_path, _valgrind_text(header, track_origins=track_origins)
    )

    assert stderr == ""
    assert _after(lines, "Use of uninitialized values:") == "1"
    assert "Total uninitialized value issues: 1" in lines
    assert LOW in lines
    assert "Total issues found: 1" in lines


@pytest.mark.parametrize(
    "log_text",
    [
        _valgrind_text(),
        _valgrind_text("Invalid read of size 4"),
        _valgrind_text(definitely="16 bytes in 1 blocks"),
        _valgrind_text(possibly="16 bytes in 1 blocks"),
        _valgrind_text("Use of uninitialised value of size 8"),
        UNSUMMARISED_LOGS["quiet-definitely"][1],
        "",
        PREAMBLE,
    ],
    ids=[
        "clean",
        "critical",
        "high",
        "medium",
        "low",
        "loss-records-only",
        "empty",
        "cut",
    ],
)
def test_memcheck_text_summary_leaves_no_shell_variable(tmp_path, log_text):
    lines, stderr = _run_text_summary(tmp_path, log_text, then=NAME_VARIABLES_LEFT_SET)

    assert stderr == ""
    assert ANALYSIS_COMPLETE in lines


@pytest.mark.parametrize(
    "log_text", list(LEAKLESS_LOGS.values()), ids=list(LEAKLESS_LOGS)
)
def test_memcheck_text_leak_details_of_a_log_that_loses_no_block_list_none(
    tmp_path, log_text
):
    leaks, traces = _run_text_leak_details(tmp_path, log_text)

    assert leaks == ["No memory leaks found"]
    assert traces == ["No definite leak stack traces found"]


@pytest.mark.parametrize("kind", ["definitely", "indirectly", "possibly"])
def test_memcheck_text_leak_details_keep_each_records_stack(tmp_path, kind):
    """Each loss record is listed with its stack.

    A guard: it fails if the step stops matching the records of one kind.
    """
    leaks, traces = _run_text_leak_details(tmp_path, _full_log(kind))

    assert leaks[:2] == [f"==1== {_loss_record(kind)}", TEXT_FRAME.rstrip("\n")]
    # The stack traces section holds the definite leaks only.
    if kind == "definitely":
        assert traces[:2] == leaks[:2]
    else:
        assert traces == ["No definite leak stack traces found"]


@pytest.mark.parametrize("kind", ["definitely", "indirectly", "possibly"])
def test_memcheck_text_leak_details_list_a_leak_only_the_summary_names(tmp_path, kind):
    """A kind show_leak_kinds leaves out has no loss record, only its summary line.

    The listing starts at that line, not at the line of a kind that lost none.
    """
    leaks, traces = _run_text_leak_details(
        tmp_path, _valgrind_text(**{kind: "16 bytes in 1 blocks"})
    )

    assert leaks[0].endswith(f" {kind} lost: 16 bytes in 1 blocks")
    assert traces == ["No definite leak stack traces found"]


@pytest.mark.parametrize(
    "record",
    [
        # Valgrind writes a comma in a count of 1,000 blocks or more.
        _loss_record("definitely", "16,000 bytes in 1,000 blocks"),
        # What a leak check the program requests writes.
        _loss_record("definitely", "16 (+16) bytes in 1 (+1) blocks"),
        # The last line of a log that was cut short.
        "16 bytes in 1 blocks are definitely lost",
    ],
    ids=["commas", "deltas", "cut-short"],
)
def test_memcheck_text_leak_details_trace_each_form_of_a_definite_record(
    tmp_path, record
):
    leaks, traces = _run_text_leak_details(tmp_path, f"==1== {record}\n{TEXT_FRAME}")

    assert leaks == traces == [f"==1== {record}", TEXT_FRAME.rstrip("\n")]


UNREADABLE_TEXT = {
    "summary": [
        "Memcheck output file cannot be read - analysis cannot be performed",
        "",
        ANALYSIS_COMPLETE,
    ],
    "leak-details": ["Memcheck output file cannot be read for detailed leak analysis"],
}
NOT_ANALYSED = {
    "summary": [
        "The Memcheck output file could not be analysed: awk failed on it",
        "",
        ANALYSIS_COMPLETE,
    ],
    "leak-details": [
        "The Memcheck output file could not be analysed for detailed leak"
        " analysis: awk failed on it"
    ],
}
# How many lines each step writes before it reads the log.
HEADER_LINES = {"summary": 4, "leak-details": 2}


@root_reads_any_mode
@pytest.mark.parametrize("step", ["summary", "leak-details"])
def test_memcheck_text_steps_report_a_log_they_cannot_read(tmp_path, step):
    lines, stderr = _run_text_step(
        tmp_path,
        step,
        _valgrind_text("Invalid read of size 4"),
        then=NAME_VARIABLES_LEFT_SET,
        before=f"chmod 000 /app/logs/{SERVICE}_memcheck_log_{TIMESTAMP}.log\n",
    )

    assert stderr == ""
    assert lines[HEADER_LINES[step] :] == UNREADABLE_TEXT[step]


@pytest.mark.parametrize("step", ["summary", "leak-details"])
def test_memcheck_text_steps_report_a_log_awk_fails_on(tmp_path, step):
    """No count, no verdict and no leak line is written when awk fails."""
    bin_dir = _stand_in(tmp_path / "bin", "awk", "exit 2\n")

    lines, stderr = _run_text_step(
        tmp_path,
        step,
        _valgrind_text(),
        then=NAME_VARIABLES_LEFT_SET,
        path_dir=bin_dir,
    )

    assert stderr == ""
    assert lines[HEADER_LINES[step] :] == NOT_ANALYSED[step]


@pytest.mark.parametrize(
    "step, good_lines",
    [
        ("summary", ["No memory leaks detected", CLEAN]),
        ("leak-details", ["No memory leaks found"]),
    ],
    ids=["summary", "leak-details"],
)
def test_memcheck_text_steps_read_a_log_that_is_not_utf_8(tmp_path, step, good_lines):
    """The awk of macOS fails on such a byte in a UTF-8 locale."""
    log = f"{SERVICE}_memcheck_log_{TIMESTAMP}.log"
    log_text = FREED_LOG.replace("./server\n", "./server \\377\n")
    # bash may warn of a locale the host does not have, so stderr is not read.
    lines, _ = _run_text_step(
        tmp_path,
        step,
        "",
        before=f"export LC_ALL=en_US.UTF-8\nprintf '{log_text}' > /app/logs/{log}\n",
    )

    assert b"./server \xff\n" in (tmp_path / "logs" / log).read_bytes()
    assert [each for each in good_lines if each not in lines] == []


def test_memcheck_text_leak_step_gives_the_command_builder_no_finding(tmp_path, capsys):
    """A guard: it fails if the step grows past what the builder warns of."""
    _run_text_step(tmp_path, "leak-details", "")

    printed = capsys.readouterr().out
    # The builder prints each command it has a finding on.
    assert "=== Detailed Memory Leak Analysis" not in printed


@pytest.mark.parametrize("step", ["summary", "leak-details"])
@pytest.mark.parametrize("written", [True, False], ids=["written", "unwritable"])
@pytest.mark.parametrize(
    "log_text",
    [_valgrind_text(), _full_log("definitely"), PREAMBLE],
    ids=["clean", "leaked", "cut"],
)
def test_memcheck_text_steps_report_a_file_they_cannot_write(
    tmp_path, step, written, log_text
):
    """A text step whose file cannot be written ends in failure, and only then.

    Guards: they fail if the leak step ends with the status of what it does
    after its last write, or if a step leaves one of its variables set.
    """
    marker, output, description = XML_STEP_FILES[step]
    # A directory where the step's file goes makes every write to it fail.
    before = "" if written else f"mkdir /app/logs/{output}\n"

    logs, stderr = _run_step(
        tmp_path,
        _memcheck(tmp_path, output_format="text", leak_check="full"),
        "memcheck",
        marker,
        log_text,
        then=NAME_VARIABLES_LEFT_SET,
        before=before,
    )

    setup_log = (logs / SETUP_LOG).read_text().splitlines()
    failures = [] if written else [f"Failed to generate {description}"]
    assert setup_log == failures + [f"Generated {description}: {logs / output}"]
    assert "is still set" not in stderr


def test_helgrind_reports_a_clean_log_as_clean(tmp_path):
    lines, _ = _run_analysis(
        tmp_path,
        _helgrind(tmp_path),
        "helgrind",
        "==1== Helgrind, a thread error detector\n"
        "==1== ERROR SUMMARY: 0 errors from 0 contexts\n",
    )

    assert _after(lines, "Data race detections:") == "0"
    assert _after(lines, "Lock order violations:") == "0"
    assert "✓ No thread errors detected - program appears thread-safe" in lines
    assert not any("High severity" in line for line in lines)


def test_helgrind_counts_and_grades_the_races_in_its_log(tmp_path):
    lines, _ = _run_analysis(
        tmp_path,
        _helgrind(tmp_path),
        "helgrind",
        "==1== Possible data race during read of size 4\n"
        "==1== Possible data race during write of size 4\n",
    )

    assert _after(lines, "Data race detections:") == "2"
    assert "⚠ Low severity: 2 potential thread issues found" in lines


THREAD_SAFE = "✓ No thread errors detected - program appears thread-safe"
HELGRIND_COMPLETE = (
    "Analysis complete. For detailed information, examine the full Helgrind log."
)
HELGRIND_PREAMBLE = "==1== Helgrind, a thread error detector\n==1== Command: ./server\n"
HELGRIND_CLEAN_LOG = HELGRIND_PREAMBLE + CLOSED_WITH_0
RACE = "Possible data race during read of size 4 at 0x1F by thread #1"
LOCK_ORDER = 'Thread #1: lock order "0x1F before 0x2F" violated'
# Thread API errors, each in another form of words.
HELD_LOCK = "Thread #1: Exiting thread still holds 1 lock"
COND_SIGNAL = "Thread #1: pthread_cond_signal: associated lock is not held"
SEM_WAIT = "Thread #1's call to sem_wait failed"
UNLOCKED = "Thread #1 unlocked a not-locked lock at 0x1F"
# An error that neither step knows by its words.
UNKNOWN_ERROR = "An error in the words of a later Valgrind"
# How Helgrind introduces the threads an error names. They are no errors.
ANNOUNCED_THREADS = (
    "==1== ---Thread-Announcement------------------------------------------\n"
    "==1== \n==1== Thread #1 is the program's root thread\n==1== \n"
    "==1== ---Thread-Announcement------------------------------------------\n"
    f"==1== \n==1== Thread #2 was created\n{TEXT_FRAME}==1== \n"
)
TEXT_COUNT_LABELS = [
    "Data race detections:",
    "Lock order violations:",
    "Thread API misuse:",
]
# What each file says when its log or report is complete and holds no error of
# the kind: the summary's sections, then the detailed file's.
NONE_IN_SUMMARY = {
    "=== Data Race Details ===": "No data races detected",
    "=== Lock Order Analysis ===": "No lock order violations detected",
}
NONE_IN_DETAILS = {
    "=== All Detected Race Conditions ===": "No race conditions found",
    "=== Lock Order Violations ===": "No lock order violations found",
    "=== Thread API Issues ===": "No thread API issues found",
}


# What --verbose, Helgrind's default here, adds of the functions valgrind replaces.
HELGRIND_DEBUG_LINES = (
    "--1-- REDIR: 0x1f (libpthread.so.0:pthread_mutex_lock) redirected to 0x2f"
    " (pthread_mutex_lock)\n"
    "==1== WARNING: new redirection conflicts with existing -- ignoring it\n"
    "--1--     old: 0x1f (pthread_spin_init   ) W-> (0000.0) 0x2f pthread_spin_init\n"
    "--1--     new: 0x1f (pthread_spin_init   ) W-> (0000.0) 0x3f pthread_spin_lock\n"
)


def _with_time_stamps(log_text):
    """Return log_text as --time-stamp=yes, Helgrind's default here, writes it."""
    stamp = "00:00:00:01.234 1"
    return log_text.replace("==1== ", f"=={stamp}== ").replace(
        "--1-- ", f"--{stamp}-- "
    )


def _helgrind_log(*errors, closed=True):
    """Return a Helgrind text log with one error per header."""
    log_text = HELGRIND_PREAMBLE + "".join(
        f"==1== {error}\n{TEXT_FRAME}==1== \n" for error in errors
    )
    return log_text + (f"==1== {_closing(len(errors))}\n" if closed else "")


def _run_helgrind_step(tmp_path, step, log_text="", output_format="text", **run):
    """Run Helgrind's summary or detailed step; return its lines and the stderr.

    run holds _run_step's other arguments by name.
    """
    env = HelgrindEnvironment(
        HelgrindConfig(output_format=output_format, generate_detailed_analysis=True),
        str(tmp_path / "out"),
        "execution_environment",
        "helgrind",
        EventManager(),
    )
    marker, output, _ = HELGRIND_STEP_FILES[step]
    logs, stderr = _run_step(tmp_path, env, "helgrind", marker, log_text, **run)
    return (logs / output).read_text().splitlines(), stderr


# Helgrind's marker, file and description of each step, as XML_STEP_FILES.
HELGRIND_STEP_FILES = {
    "summary": (
        "=== Error Severity Assessment ===",
        f"{SERVICE}_helgrind_summary_{TIMESTAMP}.txt",
        "Helgrind thread error analysis and summary generation",
    ),
    "details": (
        "Detailed Helgrind Analysis",
        f"{SERVICE}_helgrind_detailed_{TIMESTAMP}.detailed.txt",
        "detailed Helgrind race condition analysis",
    ),
}
HELGRIND_STEPS = list(HELGRIND_STEP_FILES)


def _sections(lines, titles):
    """Return the lines of each section, which a blank line or the end closes."""
    return {title: _section([*lines, ""], title) for title in titles}


HELGRIND_CLEAN_LOGS = {
    "closed-with-0": HELGRIND_CLEAN_LOG,
    "time-stamps": _with_time_stamps(HELGRIND_CLEAN_LOG),
    "suppressed-errors": HELGRIND_PREAMBLE
    + "==1== ERROR SUMMARY: 0 errors from 0 contexts (suppressed: 4 from 2)\n",
    "two-processes": HELGRIND_CLEAN_LOG + _of_process_2(HELGRIND_CLEAN_LOG),
    "debug-lines": HELGRIND_PREAMBLE + HELGRIND_DEBUG_LINES + CLOSED_WITH_0,
    "debug-lines-with-time-stamps": _with_time_stamps(
        HELGRIND_PREAMBLE + HELGRIND_DEBUG_LINES + CLOSED_WITH_0
    ),
    # --verbose, Helgrind's default here, names the suppressions used and closes
    # the process again.
    "closed-twice": HELGRIND_CLEAN_LOG
    + "--1-- \n--1-- used_suppression:      4 a-known-race /a.supp:1\n==1== \n"
    + CLOSED_WITH_0,
}


@pytest.mark.parametrize(
    "log_text", list(HELGRIND_CLEAN_LOGS.values()), ids=list(HELGRIND_CLEAN_LOGS)
)
def test_helgrind_calls_a_complete_log_without_an_error_clean(tmp_path, log_text):
    """A guard: it fails if either step doubts a log that shows a clean run."""
    lines, stderr = _run_helgrind_step(tmp_path, "summary", log_text)

    assert stderr == ""
    assert _sections(lines, NONE_IN_SUMMARY) == {
        title: [none] for title, none in NONE_IN_SUMMARY.items()
    }
    assert _section(lines, "=== Error Severity Assessment ===") == [THREAD_SAFE]


@pytest.mark.parametrize(
    "log_text", list(HELGRIND_CLEAN_LOGS.values()), ids=list(HELGRIND_CLEAN_LOGS)
)
def test_helgrind_details_of_a_complete_log_without_an_error_say_none(
    tmp_path, log_text
):
    lines, stderr = _run_helgrind_step(tmp_path, "details", log_text)

    assert stderr == ""
    assert _sections(lines, NONE_IN_DETAILS) == {
        title: [none] for title, none in NONE_IN_DETAILS.items()
    }


# Logs without a counted error that are not complete, and what is said of each.
HELGRIND_INCOMPLETE_LOGS = {
    "empty": ("", [NO_VALGRIND_LINE]),
    "preamble-only": (HELGRIND_PREAMBLE, [_not_closed(1)]),
    "preamble-only-with-time-stamps": (
        _with_time_stamps(HELGRIND_PREAMBLE),
        [_not_closed(1)],
    ),
    "cut-inside-the-closing-line": (
        _cut_after(HELGRIND_CLEAN_LOG, "ERROR SUMMARY: 0 errors"),
        [_not_closed(1)],
    ),
    "a-second-process-without-a-closing-line": (
        HELGRIND_CLEAN_LOG + _of_process_2(HELGRIND_PREAMBLE),
        [_not_closed(2)],
    ),
    "number-used-again-and-killed": (
        HELGRIND_CLEAN_LOG + HELGRIND_PREAMBLE,
        [_not_closed(1)],
    ),
    # The first process's log ends inside the errors valgrind lists again.
    "number-used-again-after-a-list-that-was-cut": (
        _helgrind_log(UNKNOWN_ERROR)
        + f"==1== \n==1== 1 errors in context 1 of 1:\n==1== {UNKNOWN_ERROR}\n"
        + HELGRIND_PREAMBLE,
        [_not_closed(1), _closed_with(1, _closing(1))],
    ),
    # Its summary has a list of the primitives used, which would be empty.
    "cut-after-a-held-lock": (
        _helgrind_log(HELD_LOCK, closed=False),
        [_not_closed(1)],
    ),
}


@pytest.mark.parametrize(
    "log_text, reasons",
    list(HELGRIND_INCOMPLETE_LOGS.values()),
    ids=list(HELGRIND_INCOMPLETE_LOGS),
)
def test_helgrind_summary_says_what_an_incomplete_log_lacks(
    tmp_path, log_text, reasons
):
    lines, stderr = _run_helgrind_step(tmp_path, "summary", log_text)

    assert stderr == ""
    assert _sections(lines, NONE_IN_SUMMARY) == dict.fromkeys(
        NONE_IN_SUMMARY, [SEE_THE_REASON]
    )
    threads = _section(lines, "=== Thread Synchronization Issues ===")
    assert threads[-1] == SEE_THE_REASON
    assert ("Synchronization primitives used:" in threads) == (HELD_LOCK in log_text)
    severity = _section(lines, "=== Error Severity Assessment ===")
    assert severity[-len(reasons) :] == reasons
    assert THREAD_SAFE not in lines


@pytest.mark.parametrize(
    "log_text, reasons",
    list(HELGRIND_INCOMPLETE_LOGS.values()),
    ids=list(HELGRIND_INCOMPLETE_LOGS),
)
def test_helgrind_details_say_what_an_incomplete_log_lacks(tmp_path, log_text, reasons):
    lines, stderr = _run_helgrind_step(tmp_path, "details", log_text)

    held_lock = [f"==1== {HELD_LOCK}", TEXT_FRAME.rstrip("\n"), "==1== "]
    assert stderr == ""
    assert _sections(lines, NONE_IN_DETAILS) == {
        "=== All Detected Race Conditions ===": [SEE_THE_SUMMARY],
        "=== Lock Order Violations ===": [SEE_THE_SUMMARY],
        "=== Thread API Issues ===": reasons
        + (held_lock if HELD_LOCK in log_text else []),
    }


@pytest.mark.parametrize("step", HELGRIND_STEPS)
@pytest.mark.parametrize(
    "log_text",
    [
        _helgrind_log(UNKNOWN_ERROR),
        # As --verbose, Helgrind's default here, leaves it.
        _with_repeats(_helgrind_log(UNKNOWN_ERROR), UNKNOWN_ERROR),
    ],
    ids=["listed-once", "listed-again"],
)
def test_helgrind_shows_valgrinds_count_of_an_error_it_does_not_list(
    tmp_path, step, log_text
):
    lines, stderr = _run_helgrind_step(tmp_path, step, log_text)

    assert stderr == ""
    closed = _closed_with(1, _closing(1))
    if step == "summary":
        assert _sections(lines, NONE_IN_SUMMARY) == {
            title: [none] for title, none in NONE_IN_SUMMARY.items()
        }
        assert _section(lines, "=== Error Severity Assessment ===")[-1] == closed
        assert THREAD_SAFE not in lines
    else:
        assert _sections(lines, NONE_IN_DETAILS) == {
            "=== All Detected Race Conditions ===": ["No race conditions found"],
            "=== Lock Order Violations ===": ["No lock order violations found"],
            "=== Thread API Issues ===": [closed],
        }


@pytest.mark.parametrize(
    "closed, reason",
    [(True, _closed_with(1, _closing(2))), (False, _not_closed(1))],
    ids=["closed", "cut"],
)
def test_helgrind_says_beside_a_grade_what_the_log_does_not_show(
    tmp_path, closed, reason
):
    lines, stderr = _run_helgrind_step(
        tmp_path, "summary", _helgrind_log(RACE, LOCK_ORDER, closed=closed)
    )

    assert stderr == ""
    assert _after(lines, "Data race detections:") == "1"
    assert _after(lines, "Lock order violations:") == "1"
    assert _after(lines, "=== Data Race Details ===") == (
        "Data races found - see full log for details"
    )
    assert _section(lines, "=== Error Severity Assessment ===") == [
        "⚠ Low severity: 2 potential thread issues found",
        reason,
    ]


@root_reads_any_mode
@pytest.mark.parametrize(
    "step, body",
    [
        (
            "summary",
            [
                "Helgrind output file cannot be read - analysis cannot be performed",
                "",
                HELGRIND_COMPLETE,
            ],
        ),
        ("details", ["Helgrind output file cannot be read for detailed analysis"]),
    ],
    ids=HELGRIND_STEPS,
)
def test_helgrind_steps_report_a_log_they_cannot_read(tmp_path, step, body):
    lines, stderr = _run_helgrind_step(
        tmp_path,
        step,
        HELGRIND_CLEAN_LOG,
        then=NAME_VARIABLES_LEFT_SET,
        before=f"chmod 000 /app/logs/{SERVICE}_helgrind_log_{TIMESTAMP}.log\n",
    )

    header_lines = 4 if step == "summary" else 2
    assert lines[header_lines:] == body
    assert stderr == ""


@pytest.mark.parametrize("status", [1, 2])
@pytest.mark.parametrize("step", HELGRIND_STEPS)
def test_helgrind_text_steps_report_a_log_awk_fails_on(tmp_path, step, status):
    """Awk counts each error once, so without it there is no count to give."""
    bin_dir = _stand_in(tmp_path / "bin", "awk", f"exit {status}\n")

    lines, stderr = _run_helgrind_step(
        tmp_path,
        step,
        _helgrind_log(RACE),
        then=NAME_VARIABLES_LEFT_SET,
        path_dir=bin_dir,
    )

    if step == "summary":
        assert lines[4:] == [
            "The Helgrind output file could not be analysed: awk failed on it",
            "",
            HELGRIND_COMPLETE,
        ]
    else:
        assert lines[2:] == [
            "The Helgrind output file could not be analysed for detailed analysis:"
            " awk failed on it"
        ]
    assert stderr == ""


# A lock order error, whose stack begins in the function that took the lock.
LOCK_ORDER_LOG = _helgrind_log(LOCK_ORDER).replace(
    TEXT_FRAME,
    f"==1==    at 0x1F: pthread_mutex_lock (hg_intercepts.c:1)\n{TEXT_FRAME}",
)


@pytest.mark.parametrize(
    "log_text, listed",
    [
        (_helgrind_log(LOCK_ORDER), "None detected"),
        (_helgrind_log(HELD_LOCK), "None detected"),
        (HELGRIND_DEBUG_LINES + _helgrind_log(HELD_LOCK), "None detected"),
        (_helgrind_log(COND_SIGNAL), "1 pthread_cond_signal"),
        (
            _with_time_stamps(HELGRIND_DEBUG_LINES + _helgrind_log(COND_SIGNAL)),
            "1 pthread_cond_signal",
        ),
        (LOCK_ORDER_LOG, "1 pthread_mutex_lock"),
    ],
    ids=[
        "no-pthread-line",
        "a-held-lock",
        "debug-lines",
        "a-pthread-line",
        "a-pthread-line-with-time-stamps",
        "a-stack-frame",
    ],
)
def test_helgrind_names_the_primitives_or_says_none(tmp_path, log_text, listed):
    lines, stderr = _run_helgrind_step(tmp_path, "summary", log_text)

    assert stderr == ""
    names = _section(lines, "Synchronization primitives used:")
    assert [line.split() for line in names] == [listed.split()]


@pytest.mark.parametrize("count", [10, 11, 13])
def test_helgrind_says_how_many_primitives_it_does_not_name(tmp_path, count):
    """It names the first 10, in the order of the alphabet."""
    names = [f"pthread_call_{letter}" for letter in "abcdefghijklm"[:count]]
    log_text = _helgrind_log(*[f"Thread #1: {name}: failed" for name in names])

    lines, stderr = _run_helgrind_step(tmp_path, "summary", log_text)

    more = f"Not listed here: {count - 10} more pthread_ name(s), see the full log"
    assert stderr == ""
    listed = _section(lines, "Synchronization primitives used:")
    assert [line.split() for line in listed[:10]] == [["1", x] for x in names[:10]]
    assert listed[10:] == ([more] if count > 10 else [])


@pytest.mark.parametrize("stamped", [False, True], ids=["plain", "time-stamps"])
def test_helgrind_details_list_no_debug_line_as_a_thread_api_issue(tmp_path, stamped):
    """Valgrind writes them wherever it first replaces a function."""
    calls = [
        "==1== Thread #1's call to pthread_mutex_unlock failed",
        "==1==    with error code 1 (EPERM: Operation not permitted)",
        "==1==    at 0x1F: pthread_mutex_unlock (hg_intercepts.c:1)",
    ]
    log_text = (
        f"{HELGRIND_PREAMBLE}{HELGRIND_DEBUG_LINES}{calls[0]}\n{calls[1]}\n"
        f"--1-- REDIR: 0x1f (libc.so.6:free) redirected to 0x2f (free)\n{calls[2]}\n"
        f"==1== {_closing(1)}\n"
    )
    issues = [_closed_with(1, _closing(1)), *calls, f"==1== {_closing(1)}"]
    if stamped:
        log_text = _with_time_stamps(log_text)
        issues = [_with_time_stamps(line) for line in issues]

    lines, stderr = _run_helgrind_step(tmp_path, "details", log_text)

    assert stderr == ""
    assert _section([*lines, ""], "=== Thread API Issues ===") == issues


def test_helgrind_details_list_no_lock_order_error_as_a_thread_api_issue(tmp_path):
    lines, stderr = _run_helgrind_step(tmp_path, "details", LOCK_ORDER_LOG)

    assert stderr == ""
    assert f"==1== {LOCK_ORDER}" in _section(lines, "=== Lock Order Violations ===")
    assert _section([*lines, ""], "=== Thread API Issues ===") == [
        _closed_with(1, _closing(1))
    ]


def test_helgrind_details_list_50_lines_of_thread_api_issues(tmp_path):
    """Each error comes with the 5 lines after its first, up to 50 lines in all.

    A line '--' between two of them counts as a line too: seven groups of six
    lines and their separators, then the first line of the eighth. The last
    line says that the other four are left out.
    """
    calls = [
        [f"==1== Thread #1: pthread_call_{number}"]
        + [f"==1==    frame {number}.{depth}" for depth in range(1, 9)]
        for number in range(1, 13)
    ]
    log_text = "".join(f"{line}\n" for call in calls for line in call)

    lines, stderr = _run_helgrind_step(
        tmp_path, "details", HELGRIND_PREAMBLE + log_text + CLOSED_WITH_0
    )

    grouped = [line for call in calls for line in [*call[:6], "--"]]
    assert stderr == ""
    listed = _section([*lines, ""], "=== Thread API Issues ===")
    assert listed == [
        *grouped[:50],
        "Cut at 50 lines: 8 of 12 thread API error(s) are listed, see the full log"
        " for the rest",
    ]


@pytest.mark.parametrize("error", [HELD_LOCK, COND_SIGNAL, SEM_WAIT, UNLOCKED])
def test_helgrind_details_list_up_to_50_lines_whole(tmp_path, error):
    """Errors in any words, one right after another: no line says '--' or cut."""
    log_text = _helgrind_log(*[error] * 16)

    lines, stderr = _run_helgrind_step(tmp_path, "details", log_text)

    group = [f"==1== {error}", TEXT_FRAME.rstrip("\n"), "==1== "]
    assert stderr == ""
    assert _section([*lines, ""], "=== Thread API Issues ===") == [
        _closed_with(1, _closing(16)),
        *group * 16,
        f"==1== {_closing(16)}",
    ]


@pytest.mark.parametrize(
    "frames, count, cut",
    [
        (
            2,
            13,
            [
                "Cut at 50 lines, inside the last of 13 thread API error(s), see the"
                " full log for the rest"
            ],
        ),
        (1, 17, []),
        (3, 10, []),
    ],
    ids=["inside-the-last", "blank-line-after-the-last", "closing-line"],
)
def test_helgrind_details_say_what_a_cut_leaves_out_when_all_errors_are_listed(
    tmp_path, frames, count, cut
):
    """Lines after the last error are no part of it, so their cut is not told."""
    log_text = _helgrind_log(*[HELD_LOCK] * count).replace(
        TEXT_FRAME, TEXT_FRAME * frames
    )

    lines, stderr = _run_helgrind_step(tmp_path, "details", log_text)

    group = [f"==1== {HELD_LOCK}", *[TEXT_FRAME.rstrip("\n")] * frames, "==1== "]
    assert stderr == ""
    assert _section([*lines, ""], "=== Thread API Issues ===") == [
        _closed_with(1, _closing(count)),
        *(group * count)[:50],
        *cut,
    ]


@pytest.mark.parametrize(
    "error, title, after_first",
    [
        (RACE, "=== All Detected Race Conditions ===", 10),
        (LOCK_ORDER, "=== Lock Order Violations ===", 15),
        (HELD_LOCK, "=== Thread API Issues ===", 5),
    ],
    ids=["race", "lock-order", "held-lock"],
)
def test_helgrind_details_list_the_start_of_an_error_with_a_long_stack(
    tmp_path, error, title, after_first
):
    frames = [f"==1==    by 0x4C2E{n}: caller (server.c:{n})" for n in range(10, 40)]
    log_text = _helgrind_log(error).replace(
        TEXT_FRAME, "".join(f"{frame}\n" for frame in frames)
    )

    lines, stderr = _run_helgrind_step(tmp_path, "details", log_text)

    listed = _section([*lines, ""], title)
    assert stderr == ""
    assert listed[-after_first - 1 :] == [f"==1== {error}", *frames[:after_first]]


@pytest.mark.parametrize("processes", [1, 2])
@pytest.mark.parametrize("stamped", [False, True], ids=["plain", "time-stamps"])
@pytest.mark.parametrize("step", HELGRIND_STEPS)
def test_helgrind_counts_and_lists_an_error_valgrind_repeats_once(
    tmp_path, step, stamped, processes
):
    """One --verbose, Helgrind's default here, makes valgrind list each again."""
    errors = [RACE, LOCK_ORDER, HELD_LOCK]
    log_text = _with_repeats(_helgrind_log(*errors), *errors)
    if processes == 2:
        log_text += _of_process_2(log_text)
    if stamped:
        log_text = _with_time_stamps(log_text).replace(
            "==2== ", "==00:00:00:01.234 2== "
        )

    lines, stderr = _run_helgrind_step(tmp_path, step, log_text)

    assert stderr == ""
    assert log_text.count(RACE) == 2 * processes
    if step == "summary":
        assert [_after(lines, each) for each in TEXT_COUNT_LABELS] == [
            str(processes)
        ] * 3
        grade = {
            1: "⚠ Low severity: 3 potential thread issues found",
            2: "⚠ Medium severity: 6 thread issues found",
        }[processes]
        assert grade in lines
    # The summary does not list a thread API error.
    for error in errors if step == "details" else errors[:2]:
        title = {
            ("details", RACE): "=== All Detected Race Conditions ===",
            ("details", LOCK_ORDER): "=== Lock Order Violations ===",
            ("details", HELD_LOCK): "=== Thread API Issues ===",
            ("summary", RACE): "=== Data Race Details ===",
            ("summary", LOCK_ORDER): "=== Lock Order Analysis ===",
        }[step, error]
        listed = _section([*lines, ""], title)
        assert sum(line.endswith(f"== {error}") for line in listed) == processes


def test_helgrind_counts_the_errors_of_a_number_used_again(tmp_path):
    """What follows the repeated list may be another process's own errors."""
    log_text = _with_repeats(_helgrind_log(RACE), RACE)

    lines, stderr = _run_helgrind_step(tmp_path, "summary", log_text * 2)

    assert stderr == ""
    assert _after(lines, "Data race detections:") == "2"
    assert "⚠ Low severity: 2 potential thread issues found" in lines


def test_helgrind_counts_no_line_that_introduces_a_thread(tmp_path):
    """Helgrind writes one for each thread an error names, before the error."""
    log_text = _helgrind_log(RACE).replace(
        f"==1== {RACE}", f"{ANNOUNCED_THREADS}==1== {RACE}"
    )

    lines, stderr = _run_helgrind_step(tmp_path, "summary", log_text)
    (tmp_path / "2").mkdir()
    details, _ = _run_helgrind_step(tmp_path / "2", "details", log_text)

    assert stderr == ""
    assert [_after(lines, each) for each in TEXT_COUNT_LABELS] == ["1", "0", "0"]
    assert _after(lines, "Thread count:").strip() == "2"
    assert "⚠ Low severity: 1 potential thread issues found" in lines
    assert _section([*details, ""], "=== Thread API Issues ===") == [
        _closed_with(1, _closing(1))
    ]


# What valgrind writes when it stops reporting a process's errors, and the line
# it writes earlier, when it only reports them in less detail.
LESS_DETAIL = (
    "==1== \n==1== More than 100 errors detected.  Subsequent errors\n"
    "==1== will still be recorded, but in less detail than before.\n"
)


def _at_limit(log_text, limit="1000 different"):
    """Return a closed log in which valgrind reached its error limit."""
    *before, closing = log_text.splitlines(keepends=True)
    return "".join(before) + (
        f"==1== \n==1== More than {limit} errors detected."
        "  I'm not reporting any more.\n"
        "==1== Final error counts will be inaccurate.  Go fix your program!\n"
        "==1== Rerun with --error-limit=no to disable this cutoff.  Note\n"
        "==1== that errors may occur in your program without prior warning from\n"
        f"==1== Valgrind, because errors are no longer being displayed.\n{closing}"
    )


def _limited(pid):
    """Return what is said of a process whose errors reached the limit."""
    return (
        f"Valgrind stopped reporting the errors of process {pid} at its error limit,"
        " so errors of any kind can be missing (--error-limit=no turns the limit off)"
    )


@pytest.mark.parametrize("limit", ["1000 different", "10000000 total"])
@pytest.mark.parametrize("step", HELGRIND_STEPS)
def test_helgrind_takes_no_kind_for_absent_from_a_log_at_the_error_limit(
    tmp_path, step, limit
):
    """The grade stays what the listed errors give, with the reason beside it."""
    lines, stderr = _run_helgrind_step(
        tmp_path, step, _at_limit(_helgrind_log(RACE), limit)
    )

    reasons = [_limited(1), _closed_with(1, _closing(1))]
    assert stderr == ""
    if step == "summary":
        assert _after(lines, "Data race detections:") == "1"
        assert _section(lines, "=== Lock Order Analysis ===") == [SEE_THE_REASON]
        assert _section(lines, "=== Error Severity Assessment ===") == [
            "⚠ Low severity: 1 potential thread issues found",
            *reasons,
        ]
    else:
        assert _section(lines, "=== Lock Order Violations ===") == [SEE_THE_SUMMARY]
        assert _section([*lines, ""], "=== Thread API Issues ===") == reasons


@pytest.mark.parametrize(
    "tool, step",
    [("helgrind", "summary"), ("helgrind", "details"), ("memcheck", "summary")],
)
def test_less_detail_in_later_errors_hides_no_error(tmp_path, tool, step):
    """A guard: it fails if a step takes that line for the limit."""
    log_text = HELGRIND_CLEAN_LOG if tool == "helgrind" else FREED_LOG
    log_text = log_text.replace(CLOSED_WITH_0, LESS_DETAIL + CLOSED_WITH_0)

    lines = _run_file_step(tmp_path, tool, "text", step, log_text)

    assert not any(line.startswith("Not known") for line in lines)
    assert not any("error limit" in line for line in lines)


@pytest.mark.parametrize("step", ["summary", "leak-details"])
@pytest.mark.parametrize("leak_check", [True, False], ids=["leak-check", "none"])
@pytest.mark.parametrize("limit", ["1000 different", "10000000 total"])
def test_memcheck_takes_no_error_for_absent_from_a_log_at_the_error_limit(
    tmp_path, step, leak_check, limit
):
    """The limit leaves the leak check at the exit, and so its result, as it is."""
    log_text = _at_limit(
        PREAMBLE
        + f"==1== {READ}\n{TEXT_FRAME}==1== \n"
        + HEAP_SUMMARY
        + (ALL_FREED if leak_check else "")
        + f"==1== {_closing(1)}\n",
        limit,
    )

    lines = _run_file_step(tmp_path, "memcheck", "text", step, log_text)

    reasons = [
        _limited(1),
        *([] if leak_check else [_not_checked(1)]),
        _closed_with(1, _closing(1)),
    ]
    if step == "summary":
        assert _after(lines, "Invalid read/write operations:") == "1"
        assert _section(lines, "=== Memory Leak Analysis ===") == [
            "No memory leaks detected" if leak_check else SEE_THE_REASON
        ]
        assert _section(lines, "=== Uninitialized Value Usage ===") == [SEE_THE_REASON]
        severity = _section(lines, "=== Error Severity Assessment ===")
        assert severity[0] == CRITICAL
        assert severity[2:] == reasons
    else:
        assert _section(lines, "=== All Detected Memory Leaks ===") == reasons


def test_a_process_at_the_limit_is_named_after_a_cut_one_and_before_the_others(
    tmp_path,
):
    """What makes a result unknown is named first, whatever the log's order."""
    log_text = (
        _of_processes(_helgrind_log(RACE), [3])
        + _of_processes(_at_limit(_helgrind_log(RACE)), [2])
        + HELGRIND_PREAMBLE
    )

    lines, stderr = _run_helgrind_step(tmp_path, "summary", log_text)

    assert stderr == ""
    assert _section(lines, "=== Error Severity Assessment ===")[1:] == [
        _not_closed(1),
        _limited(2),
        _closed_with(2, _closing(1)),
        _closed_with(3, _closing(1)),
    ]


def test_a_process_cut_after_the_limit_gives_both_reasons(tmp_path):
    log_text = _at_limit(_helgrind_log(RACE))
    log_text = log_text[: log_text.index("==1== ERROR SUMMARY")]

    lines, stderr = _run_helgrind_step(tmp_path, "summary", log_text)

    assert stderr == ""
    assert _section(lines, "=== Error Severity Assessment ===")[1:] == [
        _not_closed(1),
        _limited(1),
    ]


def _helgrind_text(kind, number):
    """Return the text of an error, plain for a lock order and else extended."""
    if kind == "LockOrder":
        return f"  <what>{kind} number {number}</what>"
    return (
        f"  <xwhat>\n    <text>{kind} number {number}</text>\n"
        "    <hthreadid>1</hthreadid>\n  </xwhat>"
    )


def _helgrind_listed(kind, number):
    """Return the line of an error's text that the summary lists."""
    [line] = [x for x in _helgrind_text(kind, number).splitlines() if kind in x]
    return line


def _helgrind_xml(*kinds, complete=True):
    """Return Helgrind XML output with one <error> per kind.

    The tags are those of Valgrind's description of the format, which lets an
    error hold its text in either of two forms (see _helgrind_text).
    """
    errors = "".join(
        "<error>\n"
        f"  <unique>0x{number:x}</unique>\n"
        "  <tid>1</tid>\n"
        f"  <kind>{kind}</kind>\n"
        f"{_helgrind_text(kind, number)}\n"
        "  <stack>\n    <frame>\n      <ip>0x4C2E0A</ip>\n    </frame>\n  </stack>\n"
        "</error>\n\n"
        for number, kind in enumerate(kinds)
    )
    text = (
        '<?xml version="1.0"?>\n\n<valgrindoutput>\n\n'
        "<protocolversion>4</protocolversion>\n"
        "<protocoltool>helgrind</protocoltool>\n\n"
        "<status>\n  <state>RUNNING</state>\n</status>\n\n"
        "<announcethread>\n  <hthreadid>1</hthreadid>\n"
        "  <isrootthread></isrootthread>\n</announcethread>\n\n"
        f"{errors}"
        "<status>\n  <state>FINISHED</state>\n</status>\n\n"
        "<errorcounts>\n</errorcounts>\n\n<suppcounts>\n</suppcounts>\n\n"
    )
    return text + ("</valgrindoutput>\n\n" if complete else "")


def _run_helgrind_xml_step(tmp_path, step, xml_text, **run):
    """Run a Helgrind step on an XML report beside an empty text log."""
    return _run_helgrind_step(
        tmp_path, step, output_format="xml", xml_text=xml_text, **run
    )


HELGRIND_COUNT_LABELS = [
    *TEXT_COUNT_LABELS,
    "File descriptor errors:",
    "Errors of other kinds:",
]


# What helgrind's summary says of a report that is not complete.
MAY_MISS_ERRORS = (
    f"The Valgrind XML report is incomplete ({NOT_FINISHED}), so an error can be"
    " missing from it"
)


@pytest.mark.parametrize(
    "xml_text",
    [
        _helgrind_xml(),
        _helgrind_xml().replace("\n", "\r\n"),
        _with_comment(_helgrind_xml(), "\n<error>\n<kind>Race</kind>\n</error>\n"),
    ],
    ids=["complete", "crlf", "comment-that-holds-an-error"],
)
def test_helgrind_xml_of_a_complete_report_without_an_error_is_clean(
    tmp_path, xml_text
):
    lines, stderr = _run_helgrind_xml_step(tmp_path, "summary", xml_text)

    assert stderr == ""
    assert lines[2].endswith("_ts1.log.*.xml, one for each process")
    assert [_after(lines, each) for each in HELGRIND_COUNT_LABELS] == ["0"] * 5
    assert _sections(lines, NONE_IN_SUMMARY) == {
        title: [none] for title, none in NONE_IN_SUMMARY.items()
    }
    assert _section(lines, "=== Thread Synchronization Issues ===") == [
        "No detailed thread information available"
    ]
    assert _section(lines, "=== Error Severity Assessment ===") == [THREAD_SAFE]


@pytest.mark.parametrize("complete", [True, False], ids=["complete", "cut"])
@pytest.mark.parametrize(
    "kind, label",
    [
        ("Race", "Data race detections:"),
        ("LockOrder", "Lock order violations:"),
        ("UnlockUnlocked", "Thread API misuse:"),
        ("UnlockForeign", "Thread API misuse:"),
        ("UnlockBogus", "Thread API misuse:"),
        ("PthAPIerror", "Thread API misuse:"),
        ("Misc", "Thread API misuse:"),
        ("FdBadClose", "File descriptor errors:"),
        ("FdNotClosed", "File descriptor errors:"),
        ("FdBadUse", "File descriptor errors:"),
        ("AKindOfALaterValgrind", "Errors of other kinds:"),
    ],
)
def test_helgrind_xml_counts_names_and_grades_each_kind(
    tmp_path, kind, label, complete
):
    lines, stderr = _run_helgrind_xml_step(
        tmp_path, "summary", _helgrind_xml(kind, complete=complete)
    )

    assert stderr == ""
    assert [_after(lines, each) for each in HELGRIND_COUNT_LABELS] == [
        "1" if each == label else "0" for each in HELGRIND_COUNT_LABELS
    ]
    named = _section(lines, "=== Thread Synchronization Issues ===")
    assert [line.split() for line in named] == [
        ["Errors", "by", "kind:"],
        ["1", f"<kind>{kind}</kind>"],
    ]
    listed = {
        "Race": (
            "=== Data Race Details ===",
            "Data races found - see full log for details",
        ),
        "LockOrder": (
            "=== Lock Order Analysis ===",
            "Lock order violations found - potential deadlock risks",
        ),
    }
    expected = {
        title: [none if complete else SEE_THE_REASON]
        for title, none in NONE_IN_SUMMARY.items()
    }
    if kind in listed:
        title, found = listed[kind]
        expected[title] = [found, _helgrind_listed(kind, 0)]
    assert _sections(lines, NONE_IN_SUMMARY) == expected
    severity = [] if complete else [MAY_MISS_ERRORS]
    if label == "File descriptor errors:":
        severity.append(
            "Not graded as thread errors: 1 file descriptor error(s)"
            " (FdBadClose, FdNotClosed, FdBadUse)"
        )
    else:
        severity.insert(0, "⚠ Low severity: 1 potential thread issues found")
    assert _section(lines, "=== Error Severity Assessment ===") == severity


def test_helgrind_xml_grades_the_other_errors_beside_those_of_file_descriptors(
    tmp_path,
):
    lines, stderr = _run_helgrind_xml_step(
        tmp_path,
        "summary",
        _helgrind_xml(*["FdNotClosed"] * 21, "FdBadClose", "Race", "Misc"),
    )

    assert stderr == ""
    assert _after(lines, "File descriptor errors:") == "22"
    assert _after(lines, "Errors of other kinds:") == "0"
    assert _section(lines, "=== Error Severity Assessment ===") == [
        "⚠ Low severity: 2 potential thread issues found",
        "Not graded as thread errors: 22 file descriptor error(s)"
        " (FdBadClose, FdNotClosed, FdBadUse)",
    ]


@pytest.mark.parametrize(
    "kind, title, limit",
    [
        ("Race", "=== Data Race Details ===", 20),
        ("LockOrder", "=== Lock Order Analysis ===", 15),
    ],
)
def test_helgrind_xml_lists_20_races_and_15_lock_orders(tmp_path, kind, title, limit):
    lines, stderr = _run_helgrind_xml_step(
        tmp_path, "summary", _helgrind_xml(*[kind] * 21)
    )

    assert stderr == ""
    assert _section(lines, title)[1:] == [
        *(_helgrind_listed(kind, number) for number in range(limit)),
        _left_out(21 - limit, "report"),
    ]


@pytest.mark.parametrize("output_format", ["text", "xml"])
@pytest.mark.parametrize(
    "count, grade",
    [
        (5, "⚠ Low severity: 5 potential thread issues found"),
        (6, "⚠ Medium severity: 6 thread issues found"),
        (20, "⚠ Medium severity: 20 thread issues found"),
        (21, "🚨 High severity: 21 thread issues found - review recommended"),
    ],
)
def test_helgrind_grades_the_number_of_errors(tmp_path, count, grade, output_format):
    lines, stderr = _run_helgrind_step(
        tmp_path,
        "summary",
        _helgrind_log(*[RACE] * count) if output_format == "text" else "",
        output_format,
        xml_text=_helgrind_xml(*["Race"] * count) if output_format == "xml" else None,
    )

    assert stderr == ""
    assert _after(lines, "Data race detections:") == str(count)
    assert grade in lines


HELGRIND_INCOMPLETE_REPORTS = {
    "empty": "",
    "cut-before-the-first-error": _cut_after(_helgrind_xml(), "RUNNING</state>\n"),
    "cut-before-the-end-tag": _helgrind_xml(complete=False),
}


@pytest.mark.parametrize(
    "xml_text",
    list(HELGRIND_INCOMPLETE_REPORTS.values()),
    ids=list(HELGRIND_INCOMPLETE_REPORTS),
)
def test_helgrind_xml_of_an_incomplete_report_says_so(tmp_path, xml_text):
    lines, stderr = _run_helgrind_xml_step(tmp_path, "summary", xml_text)

    assert stderr == ""
    assert _sections(lines, NONE_IN_SUMMARY) == dict.fromkeys(
        NONE_IN_SUMMARY, [SEE_THE_REASON]
    )
    threads = _section(lines, "=== Thread Synchronization Issues ===")
    assert threads == [SEE_THE_REASON]
    assert _section(lines, "=== Error Severity Assessment ===") == [MAY_MISS_ERRORS]


HELGRIND_UNENDED_REPORTS = _reports_a_process_did_not_end(_helgrind_xml("Race"))


@pytest.mark.parametrize("step", HELGRIND_STEPS)
@pytest.mark.parametrize(
    "xml_text",
    list(HELGRIND_UNENDED_REPORTS.values()),
    ids=list(HELGRIND_UNENDED_REPORTS),
)
def test_helgrind_xml_with_a_process_that_did_not_end_may_miss_errors(
    tmp_path, step, xml_text
):
    """The end tag of the last process does not stand for that of another one."""
    lines, stderr = _run_helgrind_xml_step(
        tmp_path, step, xml_text, then=NAME_VARIABLES_LEFT_SET
    )

    assert stderr == ""
    if step == "summary":
        assert _section(lines, "=== Lock Order Analysis ===") == [SEE_THE_REASON]
        severity = _section(lines, "=== Error Severity Assessment ===")
        assert severity[-1] == MAY_MISS_ERRORS
    else:
        assert _section(lines, "=== Lock Order Violations ===") == [SEE_THE_SUMMARY]


def test_helgrind_xml_of_a_forked_child_that_ended_is_complete(tmp_path):
    report = _helgrind_xml()

    lines, stderr = _run_helgrind_xml_step(
        tmp_path, "summary", report + _from_a_fork(report)
    )

    assert stderr == ""
    assert _section(lines, "=== Error Severity Assessment ===") == [THREAD_SAFE]


@pytest.mark.parametrize("step", HELGRIND_STEPS)
def test_helgrind_xml_report_is_complete_without_awk(tmp_path, step):
    """A guard: only the list of the errors in the detailed file needs awk."""
    bin_dir = _stand_in(tmp_path / "bin", "awk", "echo broken >&2\nexit 127\n")

    lines, stderr = _run_helgrind_xml_step(
        tmp_path, step, _helgrind_xml(), path_dir=bin_dir
    )

    assert stderr == ""
    if step == "summary":
        assert _section(lines, "=== Error Severity Assessment ===") == [THREAD_SAFE]
    else:
        assert _section(lines, "=== All Detected Race Conditions ===") == [
            "No race conditions found"
        ]


def test_helgrind_text_and_xml_give_the_same_counts_and_grade(tmp_path):
    """The same run, in a text log as PANTHER's default options leave it."""
    kinds = {
        RACE: "Race",
        LOCK_ORDER: "LockOrder",
        HELD_LOCK: "Misc",
        COND_SIGNAL: "Misc",
        SEM_WAIT: "PthAPIerror",
        UNLOCKED: "UnlockUnlocked",
    }
    errors = [*kinds, RACE]
    log_text = _helgrind_log(*errors).replace(
        f"==1== {RACE}", f"{ANNOUNCED_THREADS}==1== {RACE}"
    )
    log_text = HELGRIND_DEBUG_LINES + _with_repeats(log_text, *errors)
    log_text = _with_time_stamps(log_text)
    (tmp_path / "xml").mkdir()

    text, _ = _run_helgrind_step(tmp_path, "summary", log_text)
    xml, _ = _run_helgrind_xml_step(
        tmp_path / "xml", "summary", _helgrind_xml(*[kinds[each] for each in errors])
    )

    counts = [[_after(x, each) for each in TEXT_COUNT_LABELS] for x in (text, xml)]
    grades = [_section(x, "=== Error Severity Assessment ===")[0] for x in (text, xml)]
    assert counts == [["2", "1", "4"]] * 2
    assert grades == ["⚠ Medium severity: 7 thread issues found"] * 2


@pytest.mark.parametrize("complete", [True, False], ids=["complete", "cut"])
def test_helgrind_xml_details_say_none_only_for_a_complete_report(tmp_path, complete):
    lines, stderr = _run_helgrind_xml_step(
        tmp_path, "details", _helgrind_xml(complete=complete)
    )

    assert stderr == ""
    assert _sections(lines, NONE_IN_DETAILS) == {
        title: [none if complete else SEE_THE_SUMMARY]
        for title, none in NONE_IN_DETAILS.items()
    }
    assert not any(line.startswith("Not listed here") for line in lines)


def _not_listed(count):
    """Return what the detailed file says of errors of kinds it does not list."""
    return (
        f"Not listed here: {count} error(s) that are no race, lock order or thread"
        " API error; the summary counts them by kind"
    )


def test_helgrind_xml_details_list_each_error_whole_in_its_section(tmp_path):
    kinds = ["Race", "Misc", "LockOrder", "Race", "FdBadClose", "PthAPIerror"]
    xml_text = _helgrind_xml(*kinds)
    records = [
        f"<error>{part}".splitlines()
        for part in xml_text.partition("<status>\n  <state>FINISHED")[0].split(
            "<error>"
        )[1:]
    ]
    whole = [record[: record.index("</error>") + 1] for record in records]

    lines, stderr = _run_helgrind_xml_step(tmp_path, "details", xml_text)

    assert stderr == ""
    assert _sections(lines, NONE_IN_DETAILS) == {
        "=== All Detected Race Conditions ===": whole[0] + whole[3],
        "=== Lock Order Violations ===": whole[2],
        "=== Thread API Issues ===": whole[1] + whole[5],
    }
    # The kind of a file descriptor's error is the one left out.
    assert lines[2:4] == [_not_listed(1), ""]


def test_helgrind_xml_details_list_an_error_the_report_ends_inside(tmp_path):
    cut = _cut_after(_helgrind_xml("Race"), "Race number 0</text>\n")

    lines, stderr = _run_helgrind_xml_step(tmp_path, "details", cut)

    assert stderr == ""
    races = _section(lines, "=== All Detected Race Conditions ===")
    assert races == cut[cut.index("<error>") :].splitlines()


@pytest.mark.parametrize("step", HELGRIND_STEPS)
def test_helgrind_xml_counts_an_error_the_report_ends_inside_before_its_kind(
    tmp_path, step
):
    """Both files count it: the summary as of another kind, and as an issue."""
    cut = _cut_after(_helgrind_xml("Misc", "Race"), "<kind>Ra")

    lines, stderr = _run_helgrind_xml_step(tmp_path, step, cut)

    assert stderr == ""
    if step == "summary":
        assert _after(lines, "Errors of other kinds:") == "1"
        assert "⚠ Low severity: 2 potential thread issues found" in lines
    else:
        assert lines[2:4] == [_not_listed(1), ""]


def test_helgrind_xml_details_say_when_awk_cannot_list_the_errors(tmp_path):
    bin_dir = _stand_in(tmp_path / "bin", "awk", "exit 2\n")

    lines, stderr = _run_helgrind_xml_step(
        tmp_path, "details", _helgrind_xml("Race"), path_dir=bin_dir
    )

    assert stderr == ""
    assert _section(lines, "=== All Detected Race Conditions ===") == [
        "The errors could not be listed: awk failed on the report"
    ]


HELGRIND_XML_FAILURES = {
    "unreadable": (
        {"xml_mode": 0},
        f"Helgrind XML output file cannot be read (process(es) {PROCESS})"
        " - analysis cannot be performed",
        f"Helgrind XML output file cannot be read (process(es) {PROCESS})"
        " for detailed analysis",
    ),
    "no-copy": (
        {"tmpdir": "/nonexistent"},
        "No temporary file could be created for the Helgrind XML output"
        " - analysis cannot be performed",
        "No temporary file could be created for the detailed analysis of the"
        " Helgrind XML output",
    ),
    "copy-cut-short": (
        {"path_dir": "bin"},
        "The temporary copy of the Helgrind XML output could not be written in full"
        " - analysis cannot be performed",
        "The temporary copy of the Helgrind XML output could not be written in full"
        " for detailed analysis",
    ),
}


@pytest.mark.parametrize("step", HELGRIND_STEPS)
@pytest.mark.parametrize(
    "run, summary, details",
    [
        pytest.param(
            *case, id=name, marks=root_reads_any_mode if name == "unreadable" else ()
        )
        for name, case in HELGRIND_XML_FAILURES.items()
    ],
)
def test_helgrind_xml_steps_report_a_report_they_cannot_read_or_copy(
    tmp_path, step, run, summary, details
):
    if "path_dir" in run:
        # A sed that writes a few lines and fails, as on a full disk.
        script = "head -n 5\ncat > /dev/null\nexit 4\n"
        run = {"path_dir": _stand_in(tmp_path / "bin", "sed", script)}

    lines, stderr = _run_helgrind_xml_step(
        tmp_path, step, _helgrind_xml("Race"), then=NAME_VARIABLES_LEFT_SET, **run
    )

    if step == "summary":
        assert lines[4:] == [summary, "", HELGRIND_COMPLETE]
    else:
        assert lines[2:] == [details]
    assert "syntax error" not in stderr
    assert "is still set" not in stderr


@pytest.mark.parametrize("step", HELGRIND_STEPS)
def test_helgrind_xml_missing_is_reported_as_not_found(tmp_path, step):
    lines, stderr = _run_helgrind_xml_step(tmp_path, step, None)

    assert stderr == ""
    assert any(line.startswith("Helgrind output file not found") for line in lines)
    assert THREAD_SAFE not in lines


@pytest.mark.parametrize("step", HELGRIND_STEPS)
@pytest.mark.parametrize("written", [True, False], ids=["written", "unwritable"])
@pytest.mark.parametrize(
    "run",
    [
        {"log_text": HELGRIND_CLEAN_LOG},
        {"log_text": _helgrind_log(RACE, COND_SIGNAL)},
        {"output_format": "xml", "xml_text": _helgrind_xml()},
        {"output_format": "xml", "xml_text": _helgrind_xml("Race", "Misc")},
    ],
    ids=["text-clean", "text-errors", "xml-clean", "xml-errors"],
)
def test_helgrind_steps_end_in_failure_only_for_a_file_they_cannot_write(
    tmp_path, step, written, run
):
    """A step also leaves none of its variables set, and no copy of the report."""
    marker, output, description = HELGRIND_STEP_FILES[step]
    env = HelgrindEnvironment(
        HelgrindConfig(
            output_format=run.get("output_format", "text"),
            generate_detailed_analysis=True,
        ),
        str(tmp_path / "out"),
        "execution_environment",
        "helgrind",
        EventManager(),
    )

    logs, stderr = _run_step(
        tmp_path,
        env,
        "helgrind",
        marker,
        run.get("log_text", ""),
        run.get("xml_text"),
        then=NAME_VARIABLES_LEFT_SET,
        # A directory where the step's file goes makes every write to it fail.
        before="" if written else f"mkdir /app/logs/{output}\n",
    )

    setup_log = (logs / f"{SERVICE}_exec_env_setup.log").read_text().splitlines()
    failures = [] if written else [f"Failed to generate {description}"]
    assert setup_log == failures + [f"Generated {description}: {logs / output}"]
    assert "is still set" not in stderr
    assert list((tmp_path / "tmp").iterdir()) == []


@pytest.mark.parametrize("output_format", ["text", "xml"])
def test_helgrind_detailed_step_gives_the_command_builder_no_finding(
    tmp_path, capsys, output_format
):
    """A guard: it fails if the step grows past what the builder warns of."""
    _run_helgrind_step(tmp_path, "details", output_format=output_format, xml_text="")

    # The builder prints each command it has a finding on.
    assert "=== Detailed Helgrind Analysis" not in capsys.readouterr().out


# What memcheck's summary says when a complete log or report holds no such error.
NO_ERROR_LINES = {
    "=== Invalid Memory Access Analysis ===": "No invalid memory access detected",
    "=== Uninitialized Value Usage ===": "No uninitialized value usage detected",
}
# What the first section says instead beside an error of another kind.
NO_READ_OR_WRITE = "No invalid read or write detected"


@pytest.mark.parametrize("name", list(UNPROVEN_LOGS))
def test_memcheck_text_summary_says_no_such_error_only_for_a_complete_log(
    tmp_path, name
):
    """A complete log without a leak check keeps both lines."""
    log_text, reasons = UNPROVEN_LOGS[name]
    lines, stderr = _run_text_summary(tmp_path, log_text)

    expected = {
        title: [none if _is_complete(reasons) else SEE_THE_REASON]
        for title, none in NO_ERROR_LINES.items()
    }
    if JUMP in log_text:
        # A bad jump is no read or write, and no less an invalid access.
        expected["=== Invalid Memory Access Analysis ==="] = [JUMPED]
    elif name in OTHERS_IN_UNPROVEN_LOGS:
        expected["=== Invalid Memory Access Analysis ==="] = [NO_READ_OR_WRITE]
    assert stderr == ""
    assert {title: _section(lines, title) for title in NO_ERROR_LINES} == expected


@pytest.mark.parametrize(
    "xml_text",
    [
        *INCOMPLETE_REPORTS.values(),
        CLEAN_REPORT,
        LEAKED,
    ],
    ids=[*INCOMPLETE_REPORTS, "complete", "complete-with-a-leak"],
)
def test_memcheck_xml_summary_says_no_such_error_only_for_a_complete_report(
    tmp_path, xml_text
):
    lines, stderr = _run_analysis(
        tmp_path, _memcheck(tmp_path), "memcheck", "", xml_text
    )

    complete = xml_text in (CLEAN_REPORT, LEAKED)
    assert stderr == ""
    assert {title: _section(lines, title) for title in NO_ERROR_LINES} == {
        title: [none if complete else SEE_THE_REASON]
        for title, none in NO_ERROR_LINES.items()
    }


def _run_file_step(tmp_path, tool, output_format, step, report, before=""):
    """Run a tool's step on a text log or an XML report; return its file's lines."""
    text = output_format == "text"
    if tool == "helgrind":
        env = HelgrindEnvironment(
            HelgrindConfig(
                output_format=output_format, generate_detailed_analysis=True
            ),
            str(tmp_path / "out"),
            "execution_environment",
            "helgrind",
            EventManager(),
        )
        marker, output, _ = HELGRIND_STEP_FILES[step]
    else:
        env = _memcheck(tmp_path, output_format=output_format, leak_check="full")
        marker, output, _ = XML_STEP_FILES[step]
    logs, stderr = _run_step(
        tmp_path,
        env,
        tool,
        marker,
        report if text else "",
        None if text else report,
        before=before,
    )
    assert stderr == ""
    return (logs / output).read_text().splitlines()


# Every line with which a step says that there is no error, or none of a kind.
LINES_THAT_SAY_NONE = {
    ("helgrind", "text", "summary"): [
        *NONE_IN_SUMMARY.values(),
        "None detected",
        "No detailed thread information available",
        THREAD_SAFE,
    ],
    ("helgrind", "text", "details"): [*NONE_IN_DETAILS.values()],
    ("helgrind", "xml", "summary"): [
        *NONE_IN_SUMMARY.values(),
        "No detailed thread information available",
        THREAD_SAFE,
    ],
    ("helgrind", "xml", "details"): [*NONE_IN_DETAILS.values()],
    ("memcheck", "text", "summary"): [
        "No memory leaks detected",
        *NO_ERROR_LINES.values(),
        NO_READ_OR_WRITE,
        CLEAN,
    ],
    ("memcheck", "text", "leak-details"): [
        "No memory leaks found",
        "No definite leak stack traces found",
    ],
    ("memcheck", "xml", "summary"): [
        "No memory leaks detected",
        *NO_ERROR_LINES.values(),
        NO_READ_OR_WRITE,
        CLEAN,
    ],
    ("memcheck", "xml", "leak-details"): [
        "No memory leaks found",
        "No definite leak stack traces found",
    ],
}
FILES = list(LINES_THAT_SAY_NONE)
FILE_IDS = ["-".join(file) for file in FILES]


@pytest.mark.parametrize(
    "tool, module", [("helgrind", helgrind_module), ("memcheck", memcheck_module)]
)
def test_the_table_holds_every_line_that_says_none(tool, module):
    """A guard: it fails when a step gets such a line that the table lacks."""
    written = set(
        re.findall(
            r"(?:✓ )?\bNo(?:ne)? (?:[a-z][\w ]*?)?(?:detected|found|available)"
            r"(?: - program appears [a-z-]+)?",
            inspect.getsource(module),
        )
    )

    assert written == {
        line
        for (of_tool, *_), lines in LINES_THAT_SAY_NONE.items()
        if of_tool == tool
        for line in lines
    }


# Reports without an error that a file neither lists nor counts. Together they
# make each file write each of its lines.
WHOLLY_LISTED = {
    ("helgrind", "text"): [HELGRIND_CLEAN_LOG, _helgrind_log(LOCK_ORDER)],
    ("helgrind", "xml"): [_helgrind_xml()],
    ("memcheck", "text"): [FREED_LOG, _valgrind_text(OVERLAP)],
    ("memcheck", "xml"): [CLEAN_REPORT, _valgrind_xml("Overlap")],
}


@pytest.mark.parametrize("tool, output_format, step", FILES, ids=FILE_IDS)
def test_each_line_that_says_none_is_written_for_a_report_that_shows_it(
    tmp_path, tool, output_format, step
):
    """The step's variables are set beforehand: it reads none that it did not set."""
    stale = "".join(f"{name}=stale\n" for name in STEP_VARIABLES)
    written = set()
    for number, report in enumerate(WHOLLY_LISTED[tool, output_format]):
        folder = tmp_path / str(number)
        folder.mkdir()
        written |= set(
            _run_file_step(folder, tool, output_format, step, report, before=stale)
        )

    expected = set(LINES_THAT_SAY_NONE[tool, output_format, step])
    assert expected - written == set()


A_LATER_KIND = "AKindOfALaterValgrind"
# A complete report, an error it holds, and the line that counts the error in a
# file that does not name it. The error comes first: a listing also holds the
# lines after its own.
REPORTS_WITH_AN_UNLISTED_ERROR = {
    ("helgrind", "text"): [
        (_helgrind_log(HELD_LOCK), HELD_LOCK, _closed_with(1, _closing(1))),
        (_helgrind_log(SEM_WAIT), SEM_WAIT, _closed_with(1, _closing(1))),
        (_helgrind_log(UNLOCKED), UNLOCKED, _closed_with(1, _closing(1))),
        (_helgrind_log(HELD_LOCK, RACE), HELD_LOCK, _closed_with(1, _closing(2))),
        (
            _helgrind_log(HELD_LOCK, LOCK_ORDER),
            HELD_LOCK,
            _closed_with(1, _closing(2)),
        ),
        # The detailed file lists the second one under Thread API Issues.
        (
            _helgrind_log(UNKNOWN_ERROR, COND_SIGNAL),
            UNKNOWN_ERROR,
            _closed_with(1, _closing(2)),
        ),
        (_helgrind_log(UNKNOWN_ERROR), UNKNOWN_ERROR, _closed_with(1, _closing(1))),
        (
            _with_repeats(_helgrind_log(HELD_LOCK), HELD_LOCK),
            HELD_LOCK,
            _closed_with(1, _closing(1)),
        ),
        (
            HELGRIND_CLEAN_LOG + _of_process_2(_helgrind_log(HELD_LOCK)),
            HELD_LOCK,
            _closed_with(2, _closing(1)),
        ),
    ],
    ("helgrind", "xml"): [
        (_helgrind_xml(A_LATER_KIND), A_LATER_KIND, _not_listed(1)),
        (_helgrind_xml("FdNotClosed"), "FdNotClosed", _not_listed(1)),
        (_helgrind_xml(A_LATER_KIND, "Race"), A_LATER_KIND, _not_listed(1)),
        (_helgrind_xml(A_LATER_KIND, "FdBadClose"), A_LATER_KIND, _not_listed(2)),
    ],
    ("memcheck", "text"): [
        (
            _valgrind_text(JUMP),
            JUMP,
            _closed_with(1, "ERROR SUMMARY: 1 errors from 1 contexts"),
        ),
        (
            _valgrind_text(JUMP, READ),
            JUMP,
            _closed_with(1, "ERROR SUMMARY: 2 errors from 2 contexts"),
        ),
        (
            _valgrind_text(READ),
            READ,
            _closed_with(1, "ERROR SUMMARY: 1 errors from 1 contexts"),
        ),
        (
            FREED_LOG + _of_process_2(_valgrind_text(JUMP)),
            JUMP,
            _closed_with(2, "ERROR SUMMARY: 1 errors from 1 contexts"),
        ),
    ],
    ("memcheck", "xml"): [
        (_valgrind_xml("InvalidJump"), "InvalidJump", "Total issues found: 1"),
        (
            _valgrind_xml("InvalidJump", "InvalidRead"),
            "InvalidJump",
            "Total issues found: 2",
        ),
    ],
}


@pytest.mark.parametrize(
    "tool, output_format, step, report, error, counted",
    [
        pytest.param(*file, *case, id=f"{'-'.join(file)}-{number}")
        for file in FILES
        # This file speaks of leaks only, and names no error of another kind.
        if file != ("memcheck", "xml", "leak-details")
        for number, case in enumerate(REPORTS_WITH_AN_UNLISTED_ERROR[file[:2]])
    ],
)
def test_no_file_says_none_and_hides_an_error_it_does_not_list(
    tmp_path, tool, output_format, step, report, error, counted
):
    """Beside a line that says none the file names the error, or counts it."""
    lines = _run_file_step(tmp_path, tool, output_format, step, report)

    says_none = set(LINES_THAT_SAY_NONE[tool, output_format, step]) & set(lines)
    assert says_none.isdisjoint({THREAD_SAFE, CLEAN})
    if output_format == "text":
        # The error may be a misuse whose words the step does not know.
        assert "No thread API issues found" not in says_none
    assert any(error in line for line in lines) or counted in lines


@pytest.mark.parametrize(
    "error, kind",
    [(HELD_LOCK, "Misc"), (SEM_WAIT, "PthAPIerror"), (UNLOCKED, "UnlockUnlocked")],
    ids=["held-lock", "sem-wait", "unlocked"],
)
@pytest.mark.parametrize("step", HELGRIND_STEPS)
@pytest.mark.parametrize("output_format", ["text", "xml"])
def test_helgrind_calls_no_run_with_a_misuse_clean_in_either_format(
    tmp_path, output_format, step, error, kind
):
    """Such a misuse names no pthread_ function in its first line."""
    report = _helgrind_log(error) if output_format == "text" else _helgrind_xml(kind)

    lines = _run_file_step(tmp_path, "helgrind", output_format, step, report)

    assert {THREAD_SAFE, "No thread API issues found"}.isdisjoint(lines)
    if step == "summary":
        assert _after(lines, "Thread API misuse:") == "1"
        assert "⚠ Low severity: 1 potential thread issues found" in lines
    else:
        issues = _section([*lines, ""], "=== Thread API Issues ===")
        if output_format == "text":
            assert issues[:2] == [_closed_with(1, _closing(1)), f"==1== {error}"]
        else:
            assert f"  <kind>{kind}</kind>" in issues


def _of_processes(log_text, pids):
    """Return log_text as each of these processes writes it into the same log."""
    return "".join(log_text.replace("==1==", f"=={pid}==") for pid in pids)


def _more(count):
    """Return what is said of the processes after the five that are named."""
    return f"{count} more process(es) do not show a clean run either"


@pytest.mark.parametrize(
    "clean, cut",
    [(0, 5), (0, 6), (0, 20), (10, 7)],
    ids=["5", "6", "20", "7-after-10-clean-ones"],
)
@pytest.mark.parametrize(
    "tool, step",
    [(tool, step) for tool, output_format, step in FILES if output_format == "text"],
)
def test_text_steps_name_five_cut_processes_once(tmp_path, tool, step, clean, cut):
    """A service can fork many children that are all killed."""
    preamble, clean_log = {
        "helgrind": (HELGRIND_PREAMBLE, HELGRIND_CLEAN_LOG),
        "memcheck": (PREAMBLE, FREED_LOG),
    }[tool]
    cut_pids = range(clean + 1, clean + cut + 1)
    log_text = _of_processes(clean_log, range(1, clean + 1))
    log_text += _of_processes(preamble, cut_pids)

    lines = _run_file_step(tmp_path, tool, "text", step, log_text)

    reasons = [_not_closed(pid) for pid in cut_pids[:5]]
    reasons += [_more(cut - 5)] if cut > 5 else []
    given_in, see, others = {
        ("helgrind", "summary"): (
            "=== Error Severity Assessment ===",
            SEE_THE_REASON,
            [*NONE_IN_SUMMARY, "=== Thread Synchronization Issues ==="],
        ),
        ("helgrind", "details"): (
            "=== Thread API Issues ===",
            SEE_THE_SUMMARY,
            ["=== All Detected Race Conditions ===", "=== Lock Order Violations ==="],
        ),
        ("memcheck", "summary"): (
            "=== Error Severity Assessment ===",
            SEE_THE_REASON,
            ["=== Memory Leak Analysis ===", *NO_ERROR_LINES],
        ),
        ("memcheck", "leak-details"): (
            "=== All Detected Memory Leaks ===",
            "No definite leak stack traces found",
            ["=== Leak Stack Traces ==="],
        ),
    }[tool, step]
    assert _section([*lines, ""], given_in) == reasons
    assert _sections(lines, others) == dict.fromkeys(others, [see])
    assert sum("has no closing" in line for line in lines) == 5


def test_helgrind_names_a_cut_process_before_those_closed_with_errors(tmp_path):
    """The other sections point to its reason, so the limit of five keeps it."""
    log_text = _of_processes(_helgrind_log(RACE), range(1, 6))
    log_text += _of_processes(HELGRIND_PREAMBLE, [6])

    lines, stderr = _run_helgrind_step(tmp_path, "summary", log_text)

    assert stderr == ""
    assert _section(lines, "=== Lock Order Analysis ===") == [SEE_THE_REASON]
    assert _section(lines, "=== Error Severity Assessment ===")[1:] == [
        _not_closed(6),
        *[_closed_with(pid, _closing(1)) for pid in range(1, 5)],
        _more(1),
    ]


@pytest.mark.parametrize(
    "last, reason, no_unset_value",
    [
        (PREAMBLE, _not_closed(6), SEE_THE_REASON),
        (
            PREAMBLE + HEAP_SUMMARY + CLOSED_WITH_0,
            _not_checked(6),
            "No uninitialized value usage detected",
        ),
    ],
    ids=["no-closing-line", "no-leak-check"],
)
def test_memcheck_names_a_process_without_a_leak_result_before_the_others(
    tmp_path, last, reason, no_unset_value
):
    log_text = _of_processes(_valgrind_text(JUMP), range(1, 6))
    log_text += _of_processes(last, [6])

    lines, stderr = _run_text_summary(tmp_path, log_text)

    closed = "ERROR SUMMARY: 1 errors from 1 contexts"
    assert stderr == ""
    assert _section(lines, "=== Memory Leak Analysis ===") == [SEE_THE_REASON]
    assert _section(lines, "=== Uninitialized Value Usage ===") == [no_unset_value]
    assert _section(lines, "=== Error Severity Assessment ===")[2:] == [
        reason,
        *[_closed_with(pid, closed) for pid in range(1, 5)],
        _more(1),
        _in_use(5),
    ]


def _arguments_valgrind_receives(tmp_path, wrapper):
    """Run a wrapper as the entrypoint does, with a stand-in valgrind first on PATH.

    The stand-in prints each argument it receives followed by a NUL byte, which
    no argument can hold, so an argument keeps its carriage returns and
    newlines; the service command in "$@" is the no-op `true`.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stand_in = bin_dir / "valgrind"
    stand_in.write_text('#!/bin/sh\nfor arg in "$@"; do printf "%s\\0" "$arg"; done\n')
    stand_in.chmod(0o755)
    command = wrapper.replace("/usr/bin/valgrind", "valgrind").replace('"$@"', "true")
    result = subprocess.run(
        ["bash", "-c", command],
        capture_output=True,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stderr
    return [os.fsdecode(arg) for arg in result.stdout.split(b"\0")[:-1]]


def test_memcheck_option_values_reach_valgrind_whole(tmp_path):
    env = MemcheckEnvironment(
        MemcheckConfig(
            xml_user_comment="<run>first pass</run>",
            suppression_file="/app/my supps/quic.supp",
        ),
        str(tmp_path / "out"),
        "execution_environment",
        "memcheck",
        EventManager(),
    )
    wrapper = env.to_command(output_file="/app/logs/server_memcheck_log_ts1.log")

    received = _arguments_valgrind_receives(tmp_path, wrapper + ' "$@"')

    assert "--xml-user-comment=<run>first pass</run>" in received
    assert "--suppressions=/app/my supps/quic.supp" in received
    assert received[-1] == "true"


def test_memcheck_option_values_keep_their_line_endings(tmp_path):
    """A carriage return or a newline in an option value reaches valgrind."""
    env = _memcheck(
        tmp_path,
        xml_user_comment="run 1\r",
        additional_parameters=["--log-socket=a\nb", "--sim-hints=c\r\nd"],
    )
    wrapper = env.to_command(output_file="/app/logs/server_memcheck_log_ts1.log")

    received = _arguments_valgrind_receives(tmp_path, wrapper + ' "$@"')

    assert "--xml-user-comment=run 1\r" in received
    assert received[-3:] == ["--log-socket=a\nb", "--sim-hints=c\r\nd", "true"]


def test_helgrind_option_values_reach_valgrind_whole(tmp_path):
    env = HelgrindEnvironment(
        HelgrindConfig(
            suppression_file="/app/my supps/quic.supp",
            additional_parameters=["--fair-sched=yes", "--log-socket=a b"],
        ),
        str(tmp_path / "out"),
        "execution_environment",
        "helgrind",
        EventManager(),
    )
    wrapper = env.to_command(output_file="/app/logs/server_helgrind_log_ts1.log")

    received = _arguments_valgrind_receives(tmp_path, wrapper + ' "$@"')

    assert "--suppressions=/app/my supps/quic.supp" in received
    assert "--log-socket=a b" in received
    assert received[-1] == "true"


# The first line of each kind of error that none of memcheck's four categories
# holds, but for a bad jump and the errors of file descriptors.
OTHER_KINDS_IN_TEXT = {
    "syscall-unaddressable": "Syscall param write(buf) points to unaddressable byte(s)",
    "client-check": "Unaddressable byte(s) found during client check request",
    "core": "Signal handler frame contains unaddressable byte(s)",
    "overlap": OVERLAP,
    "overlap-without-a-size": "Source and destination overlap in strcpy(0x1F, 0x2F)",
    "mempool": "Illegal memory pool address",
    "fishy": "Argument 'size' of function malloc has a fishy (possibly negative)"
    " value: -1",
    "realloc-0": "realloc() with size 0",
    "size-and-alignment": "Invalid size value: 7 alignment value: 8 (size should be"
    " a multiple of alignment)",
    "alignment": "Invalid alignment value: 3 (should be a power of 2)",
    "size-0": "Unsafe allocation with size of zero is implementation-defined",
    "sized-delete": "Mismatched new/delete size value: 8",
    "aligned-delete": "Mismatched new[]/delete[] alignment alloc value: 64 dealloc"
    " value: 32",
}
A_LATER_ERROR = "An error in the words of a later Valgrind"
OPEN_FD = "Open file descriptor 4: /app/logs/keys.log"


def _descriptors(count, of=" (FdBadClose, FdNotClosed, FdBadUse)"):
    """Return what is said of the errors of file descriptors."""
    return f"Not graded as memory errors: {count} file descriptor error(s){of}"


def _unsure(processes):
    """Return what is said when the log lists fewer errors than valgrind counted."""
    return (
        "The number of errors of other kinds can be higher: Valgrind closed"
        f" {processes} process(es) with more errors than the log lists under the same"
        " process number. A forked child is closed with the errors of its parent too,"
        " and a leak record can count without being listed"
    )


def _of_version(version, log_text, arguments=""):
    """Return log_text with the preamble's line that names Valgrind's version.

    arguments are those of the program, which the next line of the preamble names.
    """
    return log_text.replace(
        "==1== Command: ./server",
        f"==1== Using Valgrind-{version} and LibVEX; rerun with -h for copyright"
        f" info\n==1== Command: ./server{arguments}",
    )


def _error(first_line):
    """Return an error of process 1 as valgrind writes it into the text log."""
    return f"==1== {first_line}\n{TEXT_FRAME}==1== \n"


def _closed_log(body, contexts, preamble=PREAMBLE):
    """Return a log of a run that freed every block, with body before its end."""
    return preamble + body + HEAP_SUMMARY + ALL_FREED + f"==1== {_closing(contexts)}\n"


def _run_text(tmp_path, log_text, **config):
    """Run memcheck's text summary step with this configuration; return its lines."""
    lines, stderr = _run_analysis(
        tmp_path,
        _memcheck(tmp_path, output_format="text", **config),
        "memcheck",
        log_text,
        then=NAME_VARIABLES_LEFT_SET,
    )
    assert stderr == ""
    return lines


def _run_xml(tmp_path, xml_text):
    """Run memcheck's XML summary step; return its lines."""
    lines, stderr = _run_xml_step(
        tmp_path, "summary", xml_text, then=NAME_VARIABLES_LEFT_SET
    )
    assert stderr == ""
    return lines


def _xml_with_whats(*errors):
    """Return an XML report with one error per (kind, text of its <what>)."""
    report = _valgrind_xml(*[kind for kind, _ in errors])
    for kind, what in errors:
        report = report.replace(f"<what>{kind} reported here", f"<what>{what}", 1)
    return report


@pytest.mark.parametrize(
    "header", list(OTHER_KINDS_IN_TEXT.values()), ids=list(OTHER_KINDS_IN_TEXT)
)
def test_memcheck_text_counts_and_grades_each_other_kind_medium(tmp_path, header):
    lines = _run_text(tmp_path, _closed_log(_error(header), 1))

    assert [_after(lines, each) for each in COUNT_LABELS] == ["0"] * 4
    assert _after(lines, OTHER_KINDS) == "1"
    assert _section(lines, "=== Error Severity Assessment ===") == [
        _other_kinds(1),
        "   Read their reports in the Memcheck output file",
        _closed_with(1, _closing(1)),
    ]
    assert "Total issues found: 1" in lines


@pytest.mark.parametrize("cut", [False, True], ids=["whole", "cut"])
def test_memcheck_text_grades_a_bad_jump_as_a_bad_read(tmp_path, cut):
    log_text = _closed_log(_error(JUMP), 1)
    lines = _run_text(tmp_path, _cut_after(log_text, TEXT_FRAME) if cut else log_text)

    assert _after(lines, "Invalid read/write operations:") == "0"
    assert _after(lines, OTHER_KINDS) == "1"
    assert _section(lines, "=== Invalid Memory Access Analysis ===") == [JUMPED]
    assert _after(lines, "=== Error Severity Assessment ===") == CRITICAL
    assert "Total issues found: 1" in lines


def test_memcheck_text_counts_an_error_whose_words_it_does_not_know(tmp_path):
    """Valgrind's closing count holds it, so the number does not leave it out."""
    lines = _run_text(
        tmp_path,
        _closed_log(_error(READ) + _error(A_LATER_ERROR) + _error(OVERLAP), 3),
    )

    assert _after(lines, "Invalid read/write operations:") == "1"
    assert _after(lines, OTHER_KINDS) == "2"
    assert CRITICAL in lines
    assert "Total issues found: 3" in lines


@pytest.mark.parametrize(
    "log_text, others",
    [
        # Two processes, each with its preamble.
        (_closed_log(_error(OVERLAP), 1) * 2, 2),
        (
            _closed_log(_error(A_LATER_ERROR), 1)
            + _of_process_2(_closed_log(_error(A_LATER_ERROR), 1)),
            2,
        ),
        # A program another one replaces is not closed, and its errors are not
        # in the count that closes the process.
        (PREAMBLE + _error(OVERLAP) + _closed_log(_error(A_LATER_ERROR), 1), 2),
        # What -s lists again is no error of its own.
        (
            _with_repeats(
                _closed_log(_error(OVERLAP) + _error(A_LATER_ERROR), 2),
                OVERLAP,
                A_LATER_ERROR,
            ),
            2,
        ),
        (_closed_log(_error(OVERLAP) + _error(A_LATER_ERROR), "1,002"), 1002),
        # An error that happens five times is listed once.
        (
            _closed_log(_error(OVERLAP), 1).replace(_closing(1), _closing(5, 1)),
            1,
        ),
        # A forked child, without a preamble, has the number of a closed process.
        (FREED_LOG + _error(OVERLAP), 1),
        # Valgrind counts no error after the limit.
        (_at_limit(_closed_log(_error(OVERLAP) + _error(A_LATER_ERROR), 2)), 2),
        # Without a closing line only the words show an error.
        (PREAMBLE + _error(OVERLAP) + _error(A_LATER_ERROR), 1),
        (_error(OVERLAP), 1),
        # leak_check 'no'.
        (
            PREAMBLE
            + _error(OVERLAP)
            + _error(A_LATER_ERROR)
            + HEAP_SUMMARY
            + f"==1== {_closing(2)}\n",
            2,
        ),
        (
            _closed_log(_error(OVERLAP) + _error(A_LATER_ERROR), 2).replace(
                "==1== ", "==00:00:00:01.234 1== "
            ),
            2,
        ),
    ],
    ids=[
        "number-used-again",
        "two-processes",
        "replaced",
        "repeated",
        "commas",
        "happens-often",
        "number-used-again-by-a-forked-child",
        "limit",
        "cut",
        "quiet",
        "no-leak-check",
        "time-stamps",
    ],
)
def test_memcheck_text_counts_other_kinds_process_by_process(
    tmp_path, log_text, others
):
    lines = _run_text(tmp_path, log_text)

    assert _after(lines, OTHER_KINDS) == str(others)
    assert _after(lines, "=== Error Severity Assessment ===") == _other_kinds(others)
    assert not any("can be higher" in line for line in lines)
    assert f"Total issues found: {others}" in lines


@pytest.mark.parametrize(
    "childs_errors, contexts, others, unsure",
    [([], 1, 0, 1), ([OVERLAP], 2, 1, 1), ([OVERLAP], 1, 1, 0), ([READ], 4, 0, 1)],
    ids=["parents-only", "parents-and-own", "own-only", "more-than-the-parents"],
)
def test_memcheck_text_adds_no_error_a_forked_child_has_from_its_parent(
    tmp_path, childs_errors, contexts, others, unsure
):
    """A forked child writes no preamble, and its count starts at its parent's."""
    parent = _closed_log(_error(READ), 1)
    child = _of_process_2(
        _closed_log("".join(map(_error, childs_errors)), contexts, preamble="")
    )
    lines = _run_text(tmp_path, parent.replace(HEAP_SUMMARY, child + HEAP_SUMMARY))

    reads = 1 + childs_errors.count(READ)
    assert _after(lines, "Invalid read/write operations:") == str(reads)
    assert [line for line in lines if "can be higher" in line] == (
        [_unsure(1)] if unsure else []
    )
    if others:
        assert _after(lines, OTHER_KINDS) == str(others)
    else:
        assert OTHER_KINDS not in lines
    assert f"Total issues found: {reads + others}" in lines


@pytest.mark.parametrize("errors", [[READ], [READ, OVERLAP]], ids=["one", "two"])
def test_memcheck_text_says_in_how_many_processes_the_number_can_be_higher(
    tmp_path, errors
):
    """Each child repeats its parent's errors: their sum would tell nothing."""
    count = len(errors)
    children = _of_processes(_closed_log("", count, preamble=""), range(2, 7))
    parent = _closed_log("".join(map(_error, errors)), count)
    lines = _run_text(tmp_path, parent.replace(HEAP_SUMMARY, children + HEAP_SUMMARY))

    assert [line for line in lines if "can be higher" in line] == [_unsure(5)]
    assert f"Total issues found: {count}" in lines


@pytest.mark.parametrize(
    "header, label",
    [
        (READ, "Invalid read/write operations:"),
        ("Invalid write of size 4", "Invalid read/write operations:"),
        ("Invalid free() / delete / delete[] / realloc()", "Invalid free operations:"),
        ("Mismatched free() / delete / delete []", "Invalid free operations:"),
        (
            "Conditional jump or move depends on uninitialised value(s)",
            "Use of uninitialized values:",
        ),
        ("Use of uninitialised value of size 8", "Use of uninitialized values:"),
        (
            "Syscall param write(buf) points to uninitialised byte(s)",
            "Use of uninitialized values:",
        ),
        (
            "Syscall param exit_group(status) contains uninitialised byte(s)",
            "Use of uninitialized values:",
        ),
        (
            "Uninitialised byte(s) found during client check request",
            "Use of uninitialized values:",
        ),
    ],
    ids=[
        "read",
        "write",
        "free",
        "mismatched-free",
        "condition",
        "value",
        "syscall-points-to",
        "syscall-contains",
        "client-check",
    ],
)
def test_memcheck_text_takes_no_error_of_the_four_categories_for_another_kind(
    tmp_path, header, label
):
    lines = _run_text(tmp_path, _closed_log(_error(header), 1))

    assert OTHER_KINDS not in lines
    assert [_after(lines, each) for each in COUNT_LABELS] == [
        "1" if each == label else "0" for each in COUNT_LABELS
    ]
    assert "Total issues found: 1" in lines


FULL_CHECK = {"leak_check": "full", "show_leak_kinds": "all"}
ALL_COUNT = {**FULL_CHECK, "errors_for_leak_kinds": "all"}
RERUN = "==1== Rerun with --leak-check=full to see details of leaked memory\n"


def _leak_log(contexts, *kinds, records=(), body="", after=""):
    """Return a log of a run that leaves a block of each kind on the heap."""
    left = "16 bytes in 1 blocks"
    return (
        PREAMBLE
        + body
        + HEAP_SUMMARY
        + "".join(_error(_loss_record(kind)) for kind in records)
        + "==1== LEAK SUMMARY:\n"
        + "".join(
            f"==1== {kind:>18}: {left if kind in kinds else NO_BLOCKS}\n"
            for kind in LEAK_TEXT.values()
        )
        + after
        + f"==1== {_closing(contexts)}\n"
    )


@pytest.mark.parametrize(
    "config, log_text, others, more",
    [
        (FULL_CHECK, _leak_log(1, "definitely lost", records=["definitely"]), 0, 0),
        (
            FULL_CHECK,
            _leak_log(
                2, "definitely lost", records=["definitely"], body=_error(A_LATER_ERROR)
            ),
            1,
            0,
        ),
        # Listed, and no error: the default counts neither of these kinds.
        (FULL_CHECK, _leak_log(0, "indirectly lost", records=["indirectly"]), 0, 0),
        (
            FULL_CHECK,
            _leak_log(
                1, "still reachable", records=["still"], body=_error(A_LATER_ERROR)
            ).replace("are still lost", "are still reachable"),
            1,
            0,
        ),
        (
            ALL_COUNT,
            _leak_log(1, "still reachable", records=["still"]).replace(
                "are still lost", "are still reachable"
            ),
            0,
            0,
        ),
        # The last of the options counts.
        (
            {
                **ALL_COUNT,
                "additional_parameters": ["--errors-for-leak-kinds=none"],
            },
            _leak_log(
                1, "definitely lost", records=["definitely"], body=_error(A_LATER_ERROR)
            ),
            1,
            0,
        ),
        # The count lacks a record the setting says it has: it lowers nothing.
        (
            FULL_CHECK,
            _leak_log(
                1, "definitely lost", records=["definitely"], body=_error(OVERLAP)
            ),
            1,
            0,
        ),
        # Counted, and not listed: what else the count holds is not known.
        (
            {**ALL_COUNT, "show_leak_kinds": "definite"},
            _leak_log(2, "still reachable", body=_error(OVERLAP)),
            1,
            1,
        ),
        (
            {"leak_check": "full", "xtree_leak": True},
            _leak_log(1, "possibly lost"),
            0,
            1,
        ),
        # The program requests a check, and frees the block before it ends.
        (
            {**ALL_COUNT, "show_leak_kinds": "definite"},
            _closed_log(
                _error(OVERLAP)
                + "==1== LEAK SUMMARY:\n"
                + "==1==    still reachable: 16 bytes in 1 blocks\n",
                2,
            ),
            1,
            1,
        ),
        # The check at the exit is no full one: it hides none, the first did.
        (
            {"errors_for_leak_kinds": "all"},
            _leak_log(
                2,
                "still reachable",
                body=_error(OVERLAP)
                + "==1== LEAK SUMMARY:\n"
                + "==1==    still reachable: 16 bytes in 1 blocks\n",
                after=RERUN,
            ),
            1,
            1,
        ),
        # A block of a kind that is no error leaves the count exact.
        (FULL_CHECK, _leak_log(1, "still reachable", body=_error(A_LATER_ERROR)), 1, 0),
        # leak_check 'summary', the default, counts no leak as an error.
        (
            {},
            _leak_log(1, "definitely lost", body=_error(A_LATER_ERROR), after=RERUN),
            1,
            0,
        ),
    ],
    ids=[
        "counted",
        "counted-and-another-kind",
        "listed-only",
        "listed-only-and-another-kind",
        "reachable-counted",
        "additional-parameters",
        "less-counted-than-listed",
        "counted-only",
        "xtree",
        "counted-only-before-the-end",
        "counted-only-before-a-summary",
        "neither",
        "summary",
    ],
)
def test_memcheck_text_takes_no_leak_record_for_an_error_of_another_kind(
    tmp_path, config, log_text, others, more
):
    lines = _run_text(tmp_path, log_text, **config)

    leaks = int(_after(lines, "Memory leaks detected:"))
    assert leaks == ("lost: 16 bytes" in log_text)
    assert lines.count(OTHER_KINDS) == (others > 0)
    if others:
        assert _after(lines, OTHER_KINDS) == str(others)
    assert [line for line in lines if "can be higher" in line] == (
        [_unsure(more)] if more else []
    )
    assert f"Total issues found: {leaks + others}" in lines


@pytest.mark.parametrize(
    "header",
    [
        "File descriptor 4: /app/logs/keys.log is already closed",
        "File descriptor 9 was never created",
        "File descriptor 4 was closed already",
        "File descriptor 9 Invalid file descriptor",
        OPEN_FD,
        "Open AF_INET socket 5: 127.0.0.1:4443 <-> unbound",
        "Open AF_UNIX socket 5: /tmp/a.sock",
        "Open pf-16 socket 5:",
        "Open socket 5:",
        "Open file descriptor 6:",
    ],
)
def test_memcheck_text_gives_file_descriptor_errors_a_line_and_no_grade(
    tmp_path, header
):
    log_text = _of_version("3.23.0", _closed_log(_error(header), 1))
    lines = _run_text(tmp_path, log_text)

    assert OTHER_KINDS not in lines
    assert _section(lines, "=== Error Severity Assessment ===") == [
        _closed_with(1, _closing(1)),
        _descriptors(1, of=""),
    ]
    assert "Total issues found: 1" in lines


@pytest.mark.parametrize(
    "version, contexts, others, descriptors",
    [
        ("3.15.0", 0, 0, 0),
        ("3.22.0", 0, 0, 0),
        ("3.9.0", 0, 0, 0),
        # As many other errors as descriptors: they are no descriptor errors.
        ("3.22.0", 2, 2, 0),
        ("3.23.0", 2, 0, 2),
        ("3.23.0", 3, 1, 2),
        ("3.24.0.GIT-1a2b3c-2024", 2, 0, 2),
        ("4.0.0", 2, 0, 2),
        # A log that does not name the version.
        (None, 0, 0, 0),
    ],
)
def test_memcheck_text_counts_open_descriptors_when_the_version_counts_them(
    tmp_path, version, contexts, others, descriptors
):
    """Before 3.23 Valgrind lists them in the same words and does not count them."""
    listed = _error(OPEN_FD) + _error("Open socket 5:")
    log_text = _closed_log(listed, contexts)
    if version:
        log_text = _of_version(version, log_text)
    lines = _run_text(tmp_path, log_text)

    assert lines.count(OTHER_KINDS) == (others > 0)
    if others:
        assert _after(lines, OTHER_KINDS) == str(others)
    assert [line for line in lines if line.startswith("Not graded")] == (
        [_descriptors(descriptors, of="")] if descriptors else []
    )
    assert f"Total issues found: {others + descriptors}" in lines
    assert (CLEAN in lines) == (contexts == 0)


def test_memcheck_text_counts_the_open_descriptor_of_a_forked_child(tmp_path):
    """It writes no preamble: the version is the one its parent wrote."""
    child = _of_process_2(_closed_log(_error(OPEN_FD), 1, preamble=""))
    parent = _of_version("3.23.0", FREED_LOG)
    lines = _run_text(tmp_path, parent.replace(HEAP_SUMMARY, child + HEAP_SUMMARY))

    assert OTHER_KINDS not in lines
    assert _section(lines, "=== Error Severity Assessment ===") == [
        _closed_with(2, _closing(1)),
        _descriptors(1, of=""),
    ]
    assert "Total issues found: 1" in lines


def test_memcheck_text_reads_no_version_in_the_command_of_the_program(tmp_path):
    log_text = _of_version(
        "3.23.0", _closed_log(_error(OPEN_FD), 1), " Using Valgrind-1.0"
    )
    lines = _run_text(tmp_path, log_text)

    assert OTHER_KINDS not in lines
    assert _section(lines, "=== Error Severity Assessment ===") == [
        _closed_with(1, _closing(1)),
        _descriptors(1, of=""),
    ]
    assert "Total issues found: 1" in lines


@pytest.mark.parametrize(
    "contexts, unsure",
    [([1], 0), ([2], 1), ([1, 1], 0), ([0, 2], 1)],
    ids=["alone", "beside-a-missing-error", "in-each-process", "missing-in-one"],
)
def test_memcheck_text_calls_no_open_descriptor_missing_from_a_log_without_a_version(
    tmp_path, contexts, unsure
):
    """Under -q -s a log has a closing line and no preamble. It lists the descriptor."""
    log_text = "".join(
        (_error(OPEN_FD) + f"==1== {_closing(count)}\n").replace("==1==", f"=={pid}==")
        for pid, count in enumerate(contexts, 1)
    )
    lines = _run_text(tmp_path, log_text)

    assert [line for line in lines if "can be higher" in line] == [_unsure(1)] * unsure
    for pid, count in enumerate(contexts, 1):
        assert (_closed_with(pid, _closing(count)) in lines) == (count > 0)
    assert OTHER_KINDS not in lines
    assert "Total issues found: 0" in lines


@pytest.mark.parametrize("contexts, unsure", [(1, 0), (2, 1)], ids=["alone", "beside"])
def test_memcheck_text_counts_an_open_descriptor_beside_a_record_not_listed(
    tmp_path, contexts, unsure
):
    """The log lists the descriptor, so only the leak record is in doubt."""
    log_text = _of_version(
        "3.23.0", _leak_log(contexts, "still reachable", body=_error(OPEN_FD))
    )
    lines = _run_text(
        tmp_path, log_text, **{**ALL_COUNT, "show_leak_kinds": "definite"}
    )

    assert OTHER_KINDS not in lines
    assert _section(lines, "=== Error Severity Assessment ===") == [
        _closed_with(1, _closing(contexts)),
        *([_unsure(1)] if unsure else []),
        _descriptors(1, of=""),
        _in_use(1),
    ]
    assert "Total issues found: 1" in lines


OTHER_KINDS_IN_XML = [
    "Overlap",
    "ClientCheck",
    "CoreMemError",
    "InvalidMemPool",
    "FishyValue",
    "ReallocSizeZero",
    "InvalidSizeAndAlignment",
    "InvalidAlignment",
    "InvalidSize",
    "MismatchedAllocateDeallocateSize",
    "MismatchedAllocateDeallocateAlignment",
    A_LATER_KIND,
]
UNSET_BYTES = [
    ("SyscallParam", "Syscall param write(buf) points to uninitialised byte(s)"),
    (
        "SyscallParam",
        "Syscall param exit_group(status) contains uninitialised byte(s)",
    ),
]
BAD_BUFFER = (
    "SyscallParam",
    "Syscall param write(buf) points to unaddressable byte(s)",
)


def _named(lines):
    """Return the kinds an XML summary names, with their numbers."""
    [_, title, *named] = _section(lines, OTHER_KINDS)
    assert title == "Of these kinds:"
    return named


@pytest.mark.parametrize("kind", OTHER_KINDS_IN_XML)
def test_memcheck_xml_counts_names_and_grades_each_other_kind_medium(tmp_path, kind):
    lines = _run_xml(tmp_path, _valgrind_xml(kind))

    assert [_after(lines, each) for each in COUNT_LABELS] == ["0"] * 4
    assert _after(lines, OTHER_KINDS) == "1"
    assert _named(lines) == [f"1 {kind}"]
    assert _section(lines, "=== Error Severity Assessment ===") == [
        _other_kinds(1),
        "   Read their reports in the Memcheck output file",
    ]
    assert "Total issues found: 1" in lines


def test_memcheck_xml_grades_a_bad_jump_as_a_bad_read(tmp_path):
    lines = _run_xml(tmp_path, _valgrind_xml("InvalidJump"))

    assert _after(lines, "Invalid read/write operations:") == "0"
    assert _named(lines) == ["1 InvalidJump"]
    assert _section(lines, "=== Invalid Memory Access Analysis ===") == [JUMPED]
    assert _after(lines, "=== Error Severity Assessment ===") == CRITICAL
    assert "Total issues found: 1" in lines


def test_memcheck_xml_grades_unset_bytes_of_a_system_call_low(tmp_path):
    """Its text says so: the kind is the same for an address that is not valid."""
    lines = _run_xml(tmp_path, _xml_with_whats(*UNSET_BYTES))

    assert _after(lines, "Use of uninitialized values:") == "2"
    assert "Total uninitialized value issues: 2" in lines
    assert OTHER_KINDS not in lines
    assert LOW.replace("1", "2") in lines
    assert "Total issues found: 2" in lines


def test_memcheck_xml_tells_the_two_texts_of_a_system_call_apart(tmp_path):
    lines = _run_xml(
        tmp_path,
        _xml_with_whats(
            UNSET_BYTES[0], BAD_BUFFER, ("Overlap", OVERLAP), BAD_BUFFER, UNSET_BYTES[1]
        ),
    )

    assert _after(lines, "Use of uninitialized values:") == "2"
    assert _after(lines, OTHER_KINDS) == "3"
    assert _named(lines) == ["1 Overlap", "2 SyscallParam"]
    assert _other_kinds(3) in lines
    assert "Total issues found: 5" in lines


def test_memcheck_xml_counts_a_system_call_the_report_ends_at_with_the_others(tmp_path):
    """What the last error is about was not written: it is no unset byte."""
    report = _cut_after(
        _xml_with_whats(BAD_BUFFER, UNSET_BYTES[0]), "<unique>0x1</unique>\n"
    )
    report += "  <tid>1</tid>\n  <kind>SyscallParam</kind>\n"
    lines = _run_xml(tmp_path, report)

    assert _after(lines, "Use of uninitialized values:") == "0"
    assert _after(lines, OTHER_KINDS) == "2"
    assert "Total issues found: 2" in lines


@pytest.mark.parametrize(
    "name", ["stdstring", "length64", "newarray", "multipleinheritance"]
)
def test_memcheck_xml_takes_no_heuristic_of_the_leak_check_for_an_error(tmp_path, name):
    """A later Valgrind names them in <kind> lines of its leak summary."""
    heuristic = (
        "<leak_summary>\n  <still_reachable>\n    <reachable_heuristic>\n"
        f"      <kind>{name}</kind>\n    </reachable_heuristic>\n"
        "  </still_reachable>\n</leak_summary>\n\n"
    )
    report = _valgrind_xml("Overlap").replace(
        "<errorcounts>", f"{heuristic}<errorcounts>"
    )
    lines = _run_xml(tmp_path, report)

    assert _named(lines) == ["1 Overlap"]
    assert _other_kinds(1) in lines


def test_memcheck_xml_names_other_kinds_of_a_report_that_is_not_utf_8(tmp_path):
    """The grep of macOS finds nothing in a line with such a byte."""
    # The report is copied first: GNU's tr and sed pass the byte on, macOS's do not.
    for tool in ("tr", "sed"):
        in_c_locale = f'LC_ALL=C "{shutil.which(tool)}" "$@"\n'
        bin_dir = _stand_in(tmp_path / "bin", tool, in_c_locale)
    report = _xml_with_whats(
        ("SyscallParam", "Syscall param open(~) points to uninitialised byte(s)"),
        ("Overlap", OVERLAP),
    )
    xml = f"/app/logs/{SERVICE}_memcheck_log_{TIMESTAMP}.log.{PROCESS}.xml"
    # bash may warn of a locale the host does not have, so stderr is not read.
    logs, _ = _run_step(
        tmp_path,
        _memcheck(tmp_path),
        "memcheck",
        "=== Error Severity Assessment ===",
        "",
        report,
        path_dir=bin_dir,
        before=f"tr '~' '\\377' < {xml} > {xml}.new\nmv {xml}.new {xml}\n"
        "export LC_ALL=en_US.UTF-8\n",
    )

    [report_file] = logs.glob("*.xml")
    assert b"open(\xff)" in report_file.read_bytes()
    [summary] = logs.glob(f"{SERVICE}_memcheck_summary_*.txt")
    lines = summary.read_text().splitlines()
    assert _after(lines, "Use of uninitialized values:") == "1"
    assert _named(lines) == ["1 Overlap"]
    assert _other_kinds(1) in lines


def test_memcheck_xml_gives_file_descriptor_errors_a_line_and_no_grade(tmp_path):
    lines = _run_xml(
        tmp_path, _valgrind_xml("FdBadClose", "FdNotClosed", "FdNotClosed", "FdBadUse")
    )

    assert OTHER_KINDS not in lines
    assert _section(lines, "=== Error Severity Assessment ===") == [_descriptors(4)]
    assert "Total issues found: 4" in lines


def test_memcheck_xml_of_an_incomplete_report_names_the_other_kinds(tmp_path):
    report = _cut_after(
        _valgrind_xml("Overlap", "Leak_StillReachable"), "<state>FINISHED</state>\n"
    )
    lines = _run_xml(tmp_path, report)

    assert _named(lines) == ["1 Overlap"]
    assert _section(lines, "=== Error Severity Assessment ===") == [
        _other_kinds(1),
        "   Read their reports in the Memcheck output file",
        INCOMPLETE,
    ]
    assert "Total issues found: 1" in lines


def _in_use_records(count):
    """Return what an XML summary says of the memory in use at the end."""
    return f"Not graded: memory still in use at the end ({count} leak record(s))"


@pytest.mark.parametrize("complete", [True, False], ids=["complete", "incomplete"])
def test_memcheck_xml_gives_memory_still_in_use_a_line_and_no_grade(tmp_path, complete):
    report = _valgrind_xml("Leak_StillReachable", "Leak_StillReachable")
    if not complete:
        report = report.replace("</valgrindoutput>\n", "")
    lines = _run_xml(tmp_path, report)

    assert _section(lines, "=== Error Severity Assessment ===") == [
        _in_use_records(2) if complete else INCOMPLETE
    ]
    assert OTHER_KINDS not in lines
    assert f"Total issues found: {2 if complete else 0}" in lines


@pytest.mark.parametrize(
    "log_text, processes",
    [
        (_valgrind_text(), 1),
        (_valgrind_text() + _of_process_2(_valgrind_text()), 2),
        (_valgrind_text() + _of_process_2(FREED_LOG), 1),
        # The program requests the first check: the one at its exit counts.
        (
            PREAMBLE
            + "==1== LEAK SUMMARY:\n==1==    still reachable: 16 bytes in 1 blocks\n"
            + HEAP_SUMMARY
            + ALL_FREED
            + CLOSED_WITH_0,
            0,
        ),
        (FREED_LOG, 0),
        (_valgrind_text().replace("16 bytes in 1 blocks", BLOCKS_GONE), 0),
    ],
    ids=["one", "two", "one-of-two", "freed-before-the-end", "freed", "gone"],
)
def test_memcheck_text_gives_memory_still_in_use_a_line_and_no_grade(
    tmp_path, log_text, processes
):
    lines = _run_text(tmp_path, log_text)

    assert _section(lines, "=== Error Severity Assessment ===") == [
        CLEAN,
        *([_in_use(processes)] if processes else []),
    ]
    assert "Total issues found: 0" in lines


def test_memcheck_text_says_nothing_of_memory_in_use_in_a_killed_process(tmp_path):
    """A check the program requests says nothing of its end."""
    log_text = PREAMBLE + "==1== LEAK SUMMARY:\n"
    log_text += "==1==    still reachable: 16 bytes in 1 blocks\n"
    lines = _run_text(tmp_path, log_text)

    assert _section(lines, "=== Error Severity Assessment ===") == [_not_closed(1)]


def _heap_summary(size):
    """Return the summary of a heap with this much in use at the exit."""
    return HEAP_SUMMARY.replace(NO_BLOCKS, size)


def _unchecked(size, processes):
    """Return what a text summary says of memory in use without a leak check."""
    return (
        f"Not graded: memory still in use at the end ({size} in {processes} process(es)"
        " without a leak check): it is not known whether it leaked"
    )


UNCHECKED_LOG = PREAMBLE + _heap_summary("48 bytes in 3 blocks") + CLOSED_WITH_0
A_REQUESTED_CHECK = (
    "==1== LEAK SUMMARY:\n==1==    still reachable: 16 bytes in 1 blocks\n"
)


@pytest.mark.parametrize(
    "log_text, pids, said",
    [
        (UNCHECKED_LOG, [1], [_unchecked("48 bytes in 3 blocks", 1)]),
        (
            UNCHECKED_LOG
            + _of_process_2(UNCHECKED_LOG).replace(
                "48 bytes in 3", "1,048 bytes in 1,003"
            ),
            [1, 2],
            [_unchecked("1096 bytes in 1006 blocks", 2)],
        ),
        # Nothing is in use.
        (PREAMBLE + HEAP_SUMMARY + CLOSED_WITH_0, [1], []),
        # A block of no bytes is one.
        (
            UNCHECKED_LOG.replace("48 bytes in 3", "0 bytes in 1"),
            [1],
            [_unchecked("0 bytes in 1 blocks", 1)],
        ),
        # One process is checked at its exit, the other is not.
        (
            _valgrind_text() + _of_process_2(UNCHECKED_LOG),
            [2],
            [_in_use(1), _unchecked("48 bytes in 3 blocks", 1)],
        ),
        # A check the program requests does not tell of the exit.
        (
            UNCHECKED_LOG.replace(PREAMBLE, PREAMBLE + A_REQUESTED_CHECK),
            [1],
            [_unchecked("48 bytes in 3 blocks", 1)],
        ),
    ],
    ids=["one", "two", "none", "of-no-bytes", "beside-a-check", "requested-check"],
)
def test_memcheck_text_says_what_is_in_use_without_a_leak_check(
    tmp_path, log_text, pids, said
):
    lines = _run_text(tmp_path, log_text, leak_check="no")

    assert _section(lines, "=== Error Severity Assessment ===") == [
        *map(_not_checked, pids),
        *said,
    ]
    assert "Total issues found: 0" in lines


def test_memcheck_text_says_nothing_of_the_heap_of_a_killed_process(tmp_path):
    log_text = UNCHECKED_LOG.replace(CLOSED_WITH_0, "")
    lines = _run_text(tmp_path, log_text, leak_check="no")

    assert _section(lines, "=== Error Severity Assessment ===") == [_not_closed(1)]


ACCESS_LINES = [
    (["Overlap"], NO_READ_OR_WRITE),
    (["Overlap", "UninitValue"], NO_READ_OR_WRITE),
    (["Overlap", "InvalidFree"], "No invalid memory access detected"),
    (["InvalidFree"], "No invalid memory access detected"),
    (["UninitValue"], "No invalid memory access detected"),
]


@pytest.mark.parametrize("output_format", ["text", "xml"])
@pytest.mark.parametrize("whole", [True, False], ids=["whole", "cut"])
@pytest.mark.parametrize(
    "kinds, said", ACCESS_LINES, ids=["-".join(kinds) for kinds, _ in ACCESS_LINES]
)
def test_memcheck_rules_out_only_a_read_or_write_beside_errors_of_other_kinds(
    tmp_path, kinds, said, whole, output_format
):
    """Some of these kinds are about an address that is not valid."""
    if output_format == "xml":
        report = _valgrind_xml(*kinds)
        if not whole:
            report = report.replace("</valgrindoutput>\n", "")
        lines = _run_xml(tmp_path, report)
    else:
        errors = "".join(_error(TEXT_OF_KIND[kind]) for kind in kinds)
        log_text = _closed_log(errors, len(kinds)) if whole else PREAMBLE + errors
        lines = _run_text(tmp_path, log_text)

    assert _section(lines, "=== Invalid Memory Access Analysis ===") == [
        said if whole else SEE_THE_REASON
    ]


WORST_GRADES = [
    (["Overlap", "UninitValue"], _other_kinds(1)),
    (["Overlap", "InvalidRead"], CRITICAL),
    (["Overlap", "InvalidJump"], CRITICAL),
    (["InvalidJump", "InvalidFree"], CRITICAL.replace("1", "2")),
    (["Overlap", "Leak_DefinitelyLost"], HIGH),
    (["Overlap", "Leak_PossiblyLost"], MEDIUM),
]
TEXT_OF_KIND = {
    "Overlap": OVERLAP,
    "UninitValue": "Use of uninitialised value of size 8",
    "InvalidRead": READ,
    "InvalidFree": "Invalid free() / delete / delete[] / realloc()",
    "InvalidJump": JUMP,
    "Leak_DefinitelyLost": _loss_record("definitely"),
    "Leak_PossiblyLost": _loss_record("possibly"),
}


@pytest.mark.parametrize("output_format", ["text", "xml"])
@pytest.mark.parametrize(
    "kinds, grade", WORST_GRADES, ids=["-".join(kinds) for kinds, _ in WORST_GRADES]
)
def test_memcheck_shows_the_worst_grade_beside_errors_of_other_kinds(
    tmp_path, kinds, grade, output_format
):
    """Both formats of one run give the same numbers and the same grade."""
    if output_format == "xml":
        lines = _run_xml(tmp_path, _valgrind_xml(*kinds))
    else:
        errors = "".join(_error(TEXT_OF_KIND[kind]) for kind in kinds)
        lines = _run_text(tmp_path, _closed_log(errors, 2), leak_check="full")

    grades = ("🚨", "⚠", "✓")
    others = sum(kind in ("Overlap", "InvalidJump") for kind in kinds)
    assert [line for line in lines if line.startswith(grades)] == [grade]
    assert _after(lines, OTHER_KINDS) == str(others)
    assert "Total issues found: 2" in lines


def test_memcheck_text_reports_a_log_awk_fails_on_the_second_time(tmp_path):
    """The numbers are read apart from the check of the log."""
    bin_dir = _stand_in(
        tmp_path / "bin",
        "awk",
        'case "$1" in *jumps*) exit 2 ;; esac\n' f'exec "{shutil.which("awk")}" "$@"\n',
    )
    lines, stderr = _run_text_step(
        tmp_path,
        "summary",
        _valgrind_text(),
        then=NAME_VARIABLES_LEFT_SET,
        path_dir=bin_dir,
    )

    assert stderr == ""
    assert lines[HEADER_LINES["summary"] :] == NOT_ANALYSED["summary"]
