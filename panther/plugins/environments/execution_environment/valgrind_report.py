"""Shell and awk text with which a post-run step reads what Valgrind wrote.

Memcheck and Helgrind write their text log and their XML report through the
same part of Valgrind, so both plugins decide in the same way, and say in the
same words, whether a log or a report is complete. Both leave out in the same way
the list in which Valgrind can repeat each error of a text log.
"""

from typing import Tuple

# What a step says when a process has no complete XML report, between double
# quotes in the shell: xml_report_reader sets cut_short to the numbers of these
# processes and to why.
INCOMPLETE_XML = "The Valgrind XML report is incomplete ($cut_short)"
# The same, for a report that a step reads for errors other than leaks.
INCOMPLETE_XML_MAY_MISS_ERRORS = f"{INCOMPLETE_XML}, so an error can be missing from it"

# The shell variables xml_report_reader sets, which each step that uses it unsets.
XML_REPORT_VARIABLES = (
    "found processes process rest unreadable skip_comment records copy_status"
    " complete cut_short reports unended finished last_byte uncreated"
    " start_tags end_tags ended_runs errors error_ends"
)

# What stands in place of a line that would say that an error is absent, when the
# log or the report does not show that. The summary's last section gives the reason.
SEE_THE_REASON = "Not known, see Error Severity Assessment for the reason"
# The same, in the file of a detailed step.
SEE_THE_SUMMARY = (
    "Not known, see Error Severity Assessment in the summary for the reason"
)

# The awk programs below stand between single quotes in a step, so they hold
# no apostrophe, and no semicolon, which the command builder counts to warn of
# a long command. The awk of a service image may be mawk: they use no {n}, no
# [[:class:]] and no gawk function.

# Sets pid to the process that wrote a line of the text log ('==pid== ', or
# '==time pid== ' under --time-stamp=yes), or to nothing for any other line,
# and text to what follows that prefix. A pattern matched at the start of text
# does not match what the preamble's 'Command:' line quotes.
AWK_READ_PREFIX = r"""{ pid = "" }
match($0, /^==([^=]* )?[0-9]+==/) {
    pid = substr($0, 3, RLENGTH - 4)
    sub(/^.* /, "", pid)
    text = substr($0, RLENGTH + 1)
    sub(/^ /, "", text)
}"""

# The line valgrind closes a process with, up to the last word the steps need:
# a log cut inside its numbers has not closed the process.
_AWK_CLOSING_LINE = "/^ERROR SUMMARY: [0-9,]+ errors from [0-9,]+ contexts/"
_AWK_CLOSED_WITH_0 = "/^ERROR SUMMARY: 0 errors /"

# What valgrind writes in a text log when it stops reporting the errors of a
# process, after 1000 different ones or 10000000 in all. The line it writes when
# it only gives less detail, after 100, names neither. With XML output it has no
# such limit.
_AWK_LIMIT_LINE = r"/^More than [0-9]+ (different|total) errors detected\./"

# After a process's closing line valgrind writes no more text under its number,
# except that -s, or a single -v, lists each error again, below a line of this
# form, and then repeats the closing line. With --show-error-list=all the list
# holds the suppressed errors too.
_AWK_REPEATED_ERROR = (
    r"/^[0-9,]+ errors (\(suppressed by .*\) )?in context [0-9,]+ of [0-9,]+:/"
)

# The first line of each kind of error Memcheck reports, as its error printer
# writes it (memcheck/mc_errors.c, and for file descriptors
# coregrind/m_syswrap/syswrap-generic.c, read at 3.15.0 and at each release up
# to 3.26). The kinds a category of the summary counts:
_AWK_LISTED_ERROR = (
    r"/^((Invalid (read|write|free)|Mismatched free|Uninitialised byte"
    r"|Use of uninitialised value|Conditional jump or move depends on uninit)"
    r"|Syscall param .* uninitialised byte)/"
)
_AWK_BAD_JUMP = "/^Jump to the invalid address stated on the next line/"
# The other kinds, those of 3.21 and 3.22 on the last two lines
_AWK_OTHER_ERROR = (
    r"/^((Syscall param .* points to un|Una)ddressable byte"
    r"|[^ ].* contains unaddressable byte|Source and destination overlap in "
    r"|Illegal memory pool address|Argument .* has a fishy "
    r"|[^ ]+\(\) with size 0|Invalid (size|alignment) value: |Unsafe allocation "
    r"|Mismatched .* (size|alignment alloc) value: )/"
)
# An error of a file descriptor under --track-fds
_AWK_DESCRIPTOR_ERROR = (
    "/^File descriptor [0-9]+(: .* is already closed| was | Invalid )/"
)
# A descriptor that is open at the end: an error from 3.23 on, and before that a
# line of a list, which is no error and in no count
_AWK_OPEN_DESCRIPTOR = "/^Open ([^ ]+ socket|socket|file descriptor) [0-9]+/"
# The preamble's line that names the version, which begins after 15 characters
_AWK_VERSION_LINE = "/^Using Valgrind-[0-9]/"

# What each program Memcheck starts on writes first, but not a forked child.
_AWK_MEMCHECK_PREAMBLE = "/^Memcheck, a memory error detector/"

# How a text log names each kind of leak that --errors-for-leak-kinds takes.
_LEAK_KINDS = {
    "definite": "definitely lost",
    "indirect": "indirectly lost",
    "possible": "possibly lost",
    "reachable": "still reachable",
}

# How many processes the reasons name. A service can fork hundreds.
_NAMED_PROCESSES = 5
# The status with which the awk program ends when both an error and a leak
# result can be missing from the log, when only a leak result is, and when only
# an error can be: no awk uses them for a failure of its own.
_INCOMPLETE_LOG = 9
_NO_LEAK_RESULT = 8
_ERRORS_LEFT_OUT = 7


def _awk_number_used_again(first_line: str) -> str:
    """Return the awk rules that notice a process with a closed one's number.

    They set begins to 1 at the first line of a process that has the number of
    one that has closed, and to 0 at any other line. over holds 1 for a number
    whose process has closed, and 2 while valgrind lists its errors again.
    Inside that list an error is a repeated one, so only a first line begins a
    process there. Two things the log does not tell apart: a preamble of a
    number that has not closed is taken for a program that replaced another,
    though the process may have been killed and its number given again; and
    what follows a closing line the program itself asked for is taken for
    another process.

    Args:
        first_line: The awk pattern of what another process writes first: the
            preamble or, after a fork, which leaves the preamble out, a
            heading that no repeated error holds

    Returns:
        str: The awk rules, which read what AWK_READ_PREFIX sets
    """
    return rf"""{{ begins = 0 }}
pid != "" && (pid in over) && text ~ /[^ \t\r]/ {{
    if (text ~ {_AWK_CLOSING_LINE}) over[pid] = 1
    else if (text ~ {_AWK_REPEATED_ERROR}) over[pid] = 2
    else if (over[pid] == 1 || text ~ {first_line}) {{
        delete over[pid]
        begins = 1
    }}
}}"""


def first_reports(log_file: str, first_line: str) -> str:
    """Return the shell command that prints the text log with each error once.

    It leaves out what valgrind writes for a process after its first closing
    line. Up to the first closing line of any process it prints each line as
    it is: a step can run the command several times, and a log can be long.

    Args:
        log_file: Path to the text log valgrind writes
        first_line: See _awk_number_used_again

    Returns:
        str: The command, which a step pipes into what counts or lists errors
    """
    return rf"""LC_ALL=C awk '!closing && !/ERROR SUMMARY: / {{
    print
    next
}}
{{ closing = 1 }}
{AWK_READ_PREFIX}
{_awk_number_used_again(first_line)}
pid == "" || !(pid in over)
pid != "" && !(pid in over) && text ~ {_AWK_CLOSING_LINE} {{ over[pid] = 1 }}
' "{log_file}" 2>/dev/null"""


def _awk_not_shown(
    first_line: str, checks_leaks: bool, error_lines: Tuple[str, ...]
) -> str:
    """Return the awk program that prints why a log does not show a clean run.

    With error_lines it first prints, on one line, how many lines of the log
    meet each of them. As in first_reports, what valgrind writes for a process
    after its first closing line does not count.

    It prints a line for each process without a closing line, for each one
    whose errors valgrind stopped reporting at its limit, for each one closed
    with errors and, when checks_leaks is set, for each one without a leak
    result after its last HEAP SUMMARY (a check the program requests earlier
    says nothing of its exit). When the first closing line counts 0 errors and a
    later one of the same process counts some, that later line is shown: it
    holds an error the first one does not. Processes that had the same number
    are judged apart: run holds the place in the log's order of the last one
    with a number. It prints nothing when no process fails. Otherwise it names
    five that do and says how many more there are: first those without a
    closing line, then those at the limit or without a leak result, then those
    closed with errors, so that what makes a result unknown is named before the
    rest.

    It ends with status 9 when the log is incomplete: it holds no line of
    Valgrind's, or a process in it, named or not, has no closing line. It ends
    with status 8 when the log is complete and a process, named or not, has no
    leak result, and with status 7 when it is complete and one reached the
    limit, which leaves valgrind's leak check as it is. When both hold, of one
    process or of two, it ends with status 9.

    Args:
        first_line: See _awk_number_used_again
        checks_leaks: Whether the tool checks for leaks at a process's exit
        error_lines: See text_log_check

    Returns:
        str: The awk program
    """
    note_leak_check = (
        r"""text ~ /^HEAP SUMMARY:/ { delete checked[i] }
text ~ /^LEAK SUMMARY:/ || text ~ /^All heap blocks were freed/ { checked[i] = 1 }
"""
        if checks_leaks
        else ""
    )
    say_not_checked = (
        r"""            if (!(i in checked)) {
                reasons = reasons "Process " pid " has no leak check at its exit\n"
                place = 2
                ++unchecked
            }
"""
        if checks_leaks
        else ""
    )
    count_errors = "".join(
        f"{line} {{ ++errors[{kind}] }}\n" for kind, line in enumerate(error_lines)
    )
    counts = ", ".join(f"errors[{kind}] + 0" for kind in range(len(error_lines)))
    print_counts = f"    print {counts}\n" if error_lines else ""
    return rf"""{AWK_READ_PREFIX}
{_awk_number_used_again(first_line)}
pid == "" {{ next }}
!(pid in run) || begins {{
    run[pid] = ++processes
    number[processes] = pid
}}
{{ i = run[pid] }}
(i in closed) {{
    if (closed[i] ~ {_AWK_CLOSED_WITH_0} && text ~ {_AWK_CLOSING_LINE}) closed[i] = text
    next
}}
{count_errors}{note_leak_check}text ~ {_AWK_LIMIT_LINE} {{ limited[i] = 1 }}
text ~ {_AWK_CLOSING_LINE} {{
    closed[i] = text
    over[pid] = 1
}}
END {{
{print_counts}    if (!processes) {{
        print "The log holds no Valgrind line: the run was stopped early, or Valgrind ran with -q"
        exit {_INCOMPLETE_LOG}
    }}
    i = 0
    while (++i <= processes) {{
        pid = number[i]
        reasons = ""
        place = 3
        if (i in limited) {{
            reasons = "Valgrind stopped reporting the errors of process " pid " at its error limit, so errors of any kind can be missing (--error-limit=no turns the limit off)\n"
            place = 2
            ++at_limit
        }}
        if (!(i in closed)) {{
            reasons = "Process " pid " has no closing ERROR SUMMARY line: it was stopped early or replaced by another program, or Valgrind ran with -q\n" reasons
            place = 1
        }}
        else {{
{say_not_checked}            if (closed[i] !~ {_AWK_CLOSED_WITH_0}) reasons = reasons "Valgrind closed process " pid " with: " closed[i] "\n"
        }}
        if (reasons != "") said[place, ++found[place]] = reasons
    }}
    place = 0
    while (++place <= 3) {{
        i = 0
        while (++i <= found[place]) {{
            if (++failed <= {_NAMED_PROCESSES}) printf "%s", said[place, i]
        }}
    }}
    if (failed > {_NAMED_PROCESSES}) print failed - {_NAMED_PROCESSES} " more process(es) do not show a clean run either"
    if (found[1] || (at_limit && unchecked)) exit {_INCOMPLETE_LOG}
    if (unchecked) exit {_NO_LEAK_RESULT}
    if (at_limit) exit {_ERRORS_LEFT_OUT}
}}
"""


def text_log_check(
    log_file: str,
    first_line: str,
    checks_leaks: bool,
    see: str,
    error_lines: Tuple[str, ...] = (),
) -> str:
    """Return the shell lines with which each text step first reads the log.

    They set not_shown to the lines that say why the log does not show that
    the program is free of errors, or to nothing when it does show it. They
    set may_miss to see when an error can be missing from the log, because it
    is incomplete or valgrind reached its error limit, and to nothing for any
    other log, whatever it reports: it stands in place of a line that says
    that an error is absent. They set leaks_unknown to see for an incomplete
    log and, when checks_leaks is set, also for a complete one in which a
    process has no leak check at its exit: it stands in place of a line that
    says that no memory leaked. The limit alone does not set it, since
    valgrind still checks for leaks. With error_lines they set counted to the
    number of errors of each kind, with a blank between two numbers; an error
    that valgrind lists again counts once. They set awk_status to 1 or more
    when awk failed, and the other variables then say nothing. They leave
    not_shown unset for a log that is missing or cannot be read. The step
    unsets the variables.

    Args:
        log_file: Path to the text log valgrind writes
        first_line: See _awk_number_used_again
        checks_leaks: Whether the tool checks for leaks at a process's exit
        see: The line that says where the reasons stand: SEE_THE_REASON or
            SEE_THE_SUMMARY
        error_lines: For each kind of error to count, the awk condition that
            the first line of such an error meets, on what AWK_READ_PREFIX sets

    Returns:
        str: The shell lines
    """
    # The counts are the first line of what awk prints.
    take_counts = (
        """
    counted=$(echo "$not_shown" | head -n 1)
    not_shown=$(echo "$not_shown" | tail -n +2)"""
        if error_lines
        else ""
    )
    # Each 'then' has its own line: one more semicolon and the command builder
    # warns of the length of Memcheck's leak step.
    return f"""awk_status=0
may_miss=""
leaks_unknown=""
if [ -f "{log_file}" ] && [ -r "{log_file}" ]
then
    not_shown=$(LC_ALL=C awk '{_awk_not_shown(first_line, checks_leaks, error_lines)}' "{log_file}") || awk_status=$?{take_counts}
    if [ "$awk_status" = {_INCOMPLETE_LOG} ] || [ "$awk_status" = {_NO_LEAK_RESULT} ] || [ "$awk_status" = {_ERRORS_LEFT_OUT} ]
    then
        [ "$awk_status" = {_ERRORS_LEFT_OUT} ] || leaks_unknown="{see}"
        [ "$awk_status" = {_NO_LEAK_RESULT} ] || may_miss="{see}"
        awk_status=0
    fi
fi"""


def xml_report_file(log_file: str, process: str) -> str:
    """Return the name of the XML report of one process.

    Valgrind puts the number of the process where the name holds '%p', and opens
    a file of its own for each process that a fork makes. In one file for all, a
    process that was killed would leave no mark when another one ends after it.

    Args:
        log_file: Path to the text log valgrind writes
        process: What stands for the process number: '%p' for valgrind, a
            pattern or a variable for the shell

    Returns:
        str: The path
    """
    return f"{log_file}.{process}.xml"


def remove_earlier_xml_reports(log_file: str, setup_log: str) -> str:
    """Return the setup command that deletes the XML reports of an earlier start.

    A container that starts again uses the same log name, and its processes can
    have other numbers. Valgrind then does not write over each file of the
    earlier start, and a step would read the ones that are left as this run's.

    Args:
        log_file: Path to the text log valgrind writes
        setup_log: Path to the service's setup log, which gets a WARNING when a
            file cannot be deleted

    Returns:
        str: The shell command, which always ends with status 0
    """
    return f"""
# Valgrind writes one XML report for each process: delete those of an earlier start
rm -f "{log_file}".[0-9]*.xml || echo "WARNING: an XML report of an earlier start could not be deleted: the summary reads it too" >> {setup_log}
"""


def first_lines(command: str, limit: int, output_file: str, source: str) -> str:
    """Return the shell lines that write the first lines a command prints.

    A line after them says how many more the command printed, if any. They set
    listed and unlisted, which the step unsets.

    Args:
        command: The shell command that prints the list
        limit: How many lines to write
        output_file: Path to the file to write to
        source: What holds the whole list, 'log' or 'report'

    Returns:
        str: The shell lines, indented for the body of an if in an if
    """
    # sed prints the number of all lines after the first ones, in one pass.
    return f"""        listed=$({command} | LC_ALL=C sed -n -e "1,{limit}p" -e "\\$=")
        [ -z "$listed" ] || echo "${{listed%$'\\n'*}}" >> {output_file} 2>/dev/null
        unlisted=$((${{listed##*$'\\n'}} - {limit}))
        [ "$unlisted" -le 0 ] || echo "Not listed here: $unlisted more line(s), see the full {source}" >> {output_file}"""


def xml_report_reader(log_file: str, tool: str) -> str:
    """Return the shell lines with which each XML step reads Valgrind's reports.

    Valgrind writes one report for each process (see xml_report_file). The lines set
    found to how many files with such a name there are, processes to the numbers in
    their names, from the lowest on, and unreadable to those of a file that cannot be
    read. When all can be read, they write one copy of all reports, one after the
    other, to a file mktemp creates under TMPDIR (/tmp when unset), name it in records,
    and every later read of the reports reads that copy. The copy holds no NUL byte,
    since grep reads a stream holding one as binary, and leaves out each preamble's
    <usercomment>: Valgrind does not escape the comment, so it may hold any tag. The sed
    script in skip_comment drops a line holding the whole comment, and otherwise the
    lines from its start to the next line that closes it. That is exact for a one-line
    comment, the only kind Memcheck's xml_user_comment accepts; a comment of several
    lines (passed through additional_parameters) in which a line other than the last
    closes the tag leaves the lines after that one in the copy.

    copy_status is 0 when as many reports were read as there are files and the whole
    copy was written, and not 0 for example on a full disk. A step gives a result only
    then, and only when it could count in the copy (see COUNTED). A failed read of a
    report is not checked and gives a short copy, which the end-tag check calls
    incomplete.

    They set complete to yes when each process has a complete report, and to no
    otherwise. A report is complete when three things hold. Its last non-blank line,
    blanks and carriage returns around it ignored, is '</valgrindoutput>'. It holds no
    more start tags, and no more FINISHED statuses, than such end tags. And each error
    in it is closed. The last two fail only when two processes with the same number
    write into one file at the same time, as two can that each are the first of a PID
    namespace. When one starts after the other has ended, Valgrind empties the file
    first: nothing is left of the earlier report, and nothing here can show that. It
    does so too for a process that runs another program under --trace-children=yes.

    They set cut_short to how many processes have no complete report, and their
    numbers, the text INCOMPLETE_XML shows, or to nothing. Such a process was stopped
    early, or still runs, or another program took its place: Valgrind does not follow a
    program that a process starts in its own place, so the child of a system() or
    posix_spawn() call has such a report too, and the report does not tell these apart.
    Valgrind ends a process that a fork made and that cannot create its report. It says
    so in the text log, with the name of the file, and cut_short then holds that number
    too. complete is also no when the text log cannot be read.

    The copy keeps the errors of a report that is not complete, but leaves out the kind
    line of its leak records: their number is not known, and no step counts or lists
    them. When mktemp fails, records is empty, no copy is made and copy_status, complete
    and cut_short are not set. The step deletes the copy, also a partial one, with
    DELETE_XML_COPY, and unsets the variables (XML_REPORT_VARIABLES). A shell function
    would do the same, but the command processor reads a step whose first line is a
    function header as the start of a construct and, unless that step ends with '}',
    joins the steps after it to it until one does.

    Args:
        log_file: Path to the text log valgrind writes
        tool: The name the copy's file name starts with

    Returns:
        str: The shell lines
    """
    report = xml_report_file(log_file, "$process")
    # A 'then' or 'do' has its own line, no variable stands outside quotes, and no
    # quoted $() holds quotes: the command builder warns of more than five
    # semicolons, and of a name that is not quoted as it reads it.
    return f"""# The number of each process stands in the name of its report. Nothing here goes
# through a file of the shell's own, as a here-string does: on a full disk the
# loops would then read nothing.
found=0
processes=""
for process in "{log_file}".[0-9]*.xml
do
    if [ -e "$process" ] || [ -L "$process" ]
    then
        found=$((found + 1))
        process=${{process%.xml}}
        processes="$processes${{process##*.}}"$'\n'
    fi
done
processes=$(echo "$processes" | sort -n)
unreadable=""
rest="$processes"
while [ -n "$rest" ]
do
    process=${{rest%%$'\n'*}}
    rest=${{rest#"$process"}}
    rest=${{rest#$'\n'}}
    [ -z "$process" ] || [[ -f "{report}" && -r "{report}" ]] || unreadable="$unreadable $process"
done
records=""
if [ "$found" -gt 0 ] && [ -z "$unreadable" ]
then
    # Every read uses one copy of the reports, without NUL bytes (grep reads a
    # stream holding one as binary) and without the user comment.
    records=$(mktemp "${{TMPDIR:-/tmp}}/{tool}-records.XXXXXX")
fi
if [ -n "$records" ]
then
    # Valgrind does not escape the user comment in the preamble: leave its
    # lines out, so every count and check reads Valgrind records only.
    skip_comment="/<usercomment>.*<\\/usercomment>/d;/<usercomment>/,/<\\/usercomment>/d"
    copy_status=0
    complete=yes
    reports=0
    unended=0
    cut_short=""
    rest="$processes"
    while [ -n "$rest" ]
    do
        process=${{rest%%$'\n'*}}
        rest=${{rest#"$process"}}
        rest=${{rest#$'\n'}}
        [ -n "$process" ] || continue
        reports=$((reports + 1))
        tr -d "\\000" < "{report}" | sed "$skip_comment" > "$records.one"
        # The status of sed: not 0 when it could not write the whole copy
        [ "${{PIPESTATUS[1]}}" = 0 ] || copy_status=1
        # A report that was cut can end inside a line: the next one starts its own
        last_byte=$(tail -c 1 "$records.one")
        [ -z "$last_byte" ] || echo >> "$records.one" || copy_status=1
        # Valgrind writes </valgrindoutput> last, after every error record.
        finished=no
        if grep -v "^[[:space:]]*$" "$records.one" | tail -n 1 | grep -q "^[[:space:]]*</valgrindoutput>[[:space:]]*$"
        then
            start_tags=$(grep -c "<valgrindoutput>" "$records.one")
            end_tags=$(grep -c "</valgrindoutput>" "$records.one")
            ended_runs=$(grep -c "<state>FINISHED</state>" "$records.one")
            errors=$(grep -c "<error>" "$records.one")
            error_ends=$(grep -c "</error>" "$records.one")
            if [ "$end_tags" -ge "$start_tags" ] && [ "$end_tags" -ge "$ended_runs" ] && [ "$error_ends" -ge "$errors" ]
            then
                finished=yes
            fi
        fi
        if [ "$finished" = yes ]
        then
            cat "$records.one" >> "$records" || copy_status=1
        else
            # Its leak check did not complete: count none of its leak records
            sed "/<kind>Leak_/d" "$records.one" >> "$records" || copy_status=1
            complete=no
            unended=$((unended + 1))
            cut_short="$cut_short $process"
        fi
    done
    # No result without a report from each file that is there
    [ "$reports" = "$found" ] || copy_status=1
    [ -z "$cut_short" ] || cut_short="$unended of $reports process(es) did not finish, or another program replaced them:$cut_short"
    # A process that Valgrind ended before it had a report: the text log names the file
    if uncreated=$(LC_ALL=C sed -e "/Cannot create XML file /!d" -e "s/^.*[.]\\([0-9][0-9]*\\)[.]xml'.*/\\1/" "{log_file}")
    then
        uncreated=${{uncreated//$'\n'/ }}
        [ -z "$uncreated" ] || uncreated="Valgrind ended each process that could not create its report: $uncreated"
    else
        uncreated="the text log, which names a process that could not create its report, cannot be read"
    fi
    if [ -n "$uncreated" ]
    then
        complete=no
        cut_short="${{cut_short:+$cut_short, and }}$uncreated"
    fi
fi"""


# Stands after an assignment from "grep -c", which ends with 1 for no line and with
# more when it could not read the copy: copy_status then keeps the step from giving a
# result. It sees the last program of a pipe only: where an earlier one reads the copy,
# the step looks at PIPESTATUS instead.
COUNTED = '|| [ $? = 1 ] || copy_status="not read"'

# Deletes the copy xml_report_reader makes, also a partial one.
DELETE_XML_COPY = '[ -z "$records" ] || rm -f "$records" "$records.one"'


def _awk_other_errors(first_line: str, counted_leak_kinds: str) -> str:
    """Return the awk program that counts what Memcheck's categories leave out.

    It prints five numbers on one line: the errors of other kinds, bad jumps
    included; the bad jumps; the errors of file descriptors; the processes
    closed with more errors than are listed under their number, when that does
    not show an error of another kind; and the processes closed with a block
    still in use after their leak check. A comma follows, and then, when
    processes closed without a leak check at their exit had blocks in use, how
    many bytes, blocks and processes that were.

    An error counts by its first line. That alone would leave out a kind whose
    words are not known, so the program compares, process by process, the
    number of contexts in valgrind's closing line with the errors the log lists
    for the process. What the count has beyond them are errors of other kinds,
    with three exceptions.

    - A forked child has its parent's errors from before the fork in its count,
      and the log lists them under the parent's number. It writes no preamble:
      only a process that wrote one is compared.
    - A leak record is in the count when --errors-for-leak-kinds has its kind,
      and in the log when --show-leak-kinds does and there is no --xtree-leak.
      When blocks of a counted kind are lost and no record of the kind is
      listed, what the count has beyond the list is not known. A leak check
      that is not full counts no record, and says so below its LEAK SUMMARY.
    - A process without a closing line has no count.

    Valgrind neither lists nor counts an error it meets after its error limit,
    so a process that reached it is compared like any other. When a program
    replaces another in one process, the count starts again at its preamble.

    An open file descriptor is an error from Valgrind 3.23 on. Older versions
    list it in the same words and do not count it, so the version in the
    preamble decides, for the processes a fork makes too. A log under -q names no
    version. There it counts as none, but it is taken off what the closing line
    has beyond the list, since the log does list it.

    Args:
        first_line: See _awk_number_used_again
        counted_leak_kinds: See other_errors_reader

    Returns:
        str: The awk program
    """
    kinds = [kind.strip() for kind in counted_leak_kinds.split(",")]
    leak_records = "".join(
        rf"""text ~ /^[0-9].* blocks are {name} in loss record / {{
    ++listed[i]
    recorded[i, "{kind}"] = 1
}}
text ~ /^ *{name}: .* in [1-9]/ && !((i, "{kind}") in recorded) {{ hides[i] = 1 }}
"""
        for kind, name in _LEAK_KINDS.items()
        if kind in kinds or "all" in kinds
    )
    return rf"""{AWK_READ_PREFIX}
{_awk_number_used_again(first_line)}
pid == "" {{ next }}
!(pid in run) || begins || text ~ {_AWK_MEMCHECK_PREAMBLE} {{ run[pid] = ++processes }}
{{ i = run[pid] }}
(i in closed) {{
    if (closed[i] ~ {_AWK_CLOSED_WITH_0} && text ~ {_AWK_CLOSING_LINE}) closed[i] = text
    next
}}
text ~ {_AWK_MEMCHECK_PREAMBLE} {{ compared[i] = 1 }}
text ~ {_AWK_VERSION_LINE} {{
    split(substr(text, 16), version, /[^0-9]+/)
    open_is_error = (version[1] * 1000 + version[2] >= 3023)
}}
text ~ {_AWK_LISTED_ERROR} {{ ++listed[i] }}
text ~ {_AWK_BAD_JUMP} {{
    ++listed[i]
    ++jumps
    ++others
}}
text ~ {_AWK_OTHER_ERROR} {{
    ++listed[i]
    ++others
}}
text ~ {_AWK_DESCRIPTOR_ERROR} || (open_is_error && text ~ {_AWK_OPEN_DESCRIPTOR}) {{
    ++listed[i]
    ++descriptors
}}
open_is_error == "" && text ~ {_AWK_OPEN_DESCRIPTOR} {{ ++open[i] }}
text ~ /^(HEAP|LEAK) SUMMARY:/ {{
    if (i in hides) hidden[i] = 1
    delete in_use[i]
    delete unchecked[i]
}}
text ~ /^ *in use at exit: .* in [1-9]/ {{
    sub(/^ *in use at exit: /, "", text)
    gsub(/,/, "", text)
    unchecked[i] = text
}}
{leak_records}text ~ /^ *still reachable: .* in [1-9]/ {{ in_use[i] = 1 }}
text ~ /^Rerun with --leak-check=full to see details/ {{ delete hides[i] }}
text ~ {_AWK_CLOSING_LINE} {{
    closed[i] = text
    over[pid] = 1
}}
END {{
    i = 0
    while (++i <= processes) {{
        if (!(i in closed)) continue
        if (i in in_use) ++left
        if (i in unchecked) {{
            split(unchecked[i], size, " ")
            bytes += size[1]
            blocks += size[4]
            ++heaps
        }}
        more = closed[i]
        sub(/^.* errors from /, "", more)
        sub(/ contexts.*$/, "", more)
        gsub(/,/, "", more)
        more -= listed[i] + open[i]
        if (more <= 0) continue
        if (!(i in compared) || (i in hides) || (i in hidden)) ++unsure
        else others += more
    }}
    printf "%d %d %d %d %d,", others, jumps, descriptors, unsure, left
    if (heaps) printf "%.0f bytes in %.0f blocks in %d process(es)", bytes, blocks, heaps
}}
"""


def other_errors_reader(log_file: str, first_line: str, counted_leak_kinds: str) -> str:
    """Return the shell lines that count what Memcheck's four categories leave out.

    They stand after those of text_log_check. They set other_errors to the
    number of errors of other kinds, bad jumps included; jumps to that of the
    bad jumps; fd_errors to that of the errors of file descriptors; unsure to
    the number of processes that can have more errors of other kinds than the
    log shows; and in_use to the number of processes closed with a block still
    in use after their leak check. They set unchecked to the memory in use at
    the exit of the processes without a leak check, 'B bytes in N blocks in P
    process(es)', or to nothing when there is none. _awk_other_errors says
    where each number comes from. When awk fails they set awk_status, as those
    of text_log_check do. They leave the variables unset for a log that is
    missing, cannot be read or was not analysed. The step unsets the variables.

    Args:
        log_file: Path to the text log valgrind writes
        first_line: See _awk_number_used_again
        counted_leak_kinds: The value valgrind gets for --errors-for-leak-kinds

    Returns:
        str: The shell lines
    """
    # What follows the comma is taken off first, then each number from the end.
    return f"""if [ "$awk_status" = 0 ] && [ -f "{log_file}" ] && [ -r "{log_file}" ]
then
    other_errors=$(LC_ALL=C awk '{_awk_other_errors(first_line, counted_leak_kinds)}' "{log_file}") || awk_status=$?
    unchecked=${{other_errors#*,}}
    other_errors=${{other_errors%%,*}}
    in_use=${{other_errors##* }}
    other_errors=${{other_errors% *}}
    unsure=${{other_errors##* }}
    other_errors=${{other_errors% *}}
    fd_errors=${{other_errors##* }}
    other_errors=${{other_errors% *}}
    jumps=${{other_errors##* }}
    other_errors=${{other_errors% *}}
fi"""
