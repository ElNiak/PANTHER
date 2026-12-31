"""A Docker build's output is logged at ERROR only when it is an error.

``DockerOutputParser.log_docker_output`` reads a build's output lines. A
BuildKit step that fails (``#N ERROR:``) and Buildx's closing ``ERROR:`` line,
once BuildKit progress has started, are errors. Just before the step's failure
line the parser logs the step's first 3 diagnostics (a ``CMake Error``, a
compiler's ``error:``, apt's ``E:``), each with the 2 non-blank lines printed
after it, or the step's last 3 lines when it printed none. A build that ends
with no failed step names, before the closing line and at WARNING, each
step that had not finished, with the time of its last output line; none of its
lines is logged again. Any other line that holds an error word, such
as a CMake probe's ``- Failed`` or a command echoed in a step header, is logged
at DEBUG, and a ``Warning:`` line stays a warning, except a step's own header
or ``Step N/M :`` line, whose ``Warning:`` is part of the command. A cache that
BuildKit cannot import (``docker.cache_from``) is a warning and fails no step:
the build goes on. A legacy (Docker SDK) build's ``Step N/M :`` line sets the
step count at whatever level it is logged, and each build's count and
repeated-line check start afresh.
"""

import logging

import pytest

from panther.core.docker_builder.utils.docker_output_parser import DockerOutputParser

TASK = "build"

# Lines from builds that succeeded
NOISE_LINES = [
    "#9 12.40 -- Performing Test CMAKE_HAVE_LIBC_PTHREAD - Failed",
    "#21 310.2 Warning: make check failed for picotls, continuing...",
    '#13 [deps 7/7] RUN cd picotls && (make check || echo "make check failed'
    ' (non-fatal)")',
    '#36 [base 14/18] RUN if [ ! -f lib/libz3.so ]; then echo "ERROR:'
    ' lib/libz3.so not found - Z3 build may have failed"; exit 1; fi',
    "#17 45.21 #   Failed test 'listen'",
    "#9 39.23 ln: failed to create symbolic link '/etc/resolv.conf': Device or"
    " resource busy",
    "#7 123.0 W: Some index files failed to download. They have been ignored, or"
    " old ones used instead.",
]

# Output lines of the z3 step that failed, after BuildKit's "#36 70.03 " prefix
Z3_STEP_TEXT = [
    "  error: subprocess-exited-with-error",
    "  ",
    "  × Building wheel for z3-solver (pyproject.toml) did not run successfully.",
    "  │ exit code: 1",
    "  ╰─> [82 lines of output]",
    "      running bdist_wheel",
    "      running build",
    "      Configuring Z3",
    "      -- The CXX compiler identification is GNU 9.4.0",
    "      -- Detecting CXX compiler ABI info",
    "      -- Detecting CXX compiler ABI info - failed",
    "      -- Check for working CXX compiler: /usr/bin/c++",
    "      -- Check for working CXX compiler: /usr/bin/c++ - broken",
    "      CMake Error at /tmp/pip-build-env-uzzex8z4/overlay/lib/python3.10/"
    "site-packages/cmake/data/share/cmake-4.3/Modules/CMakeTestCXXCompiler.cmake:73"
    " (message):",
    "        The C++ compiler",
    "      ",
    '          "/usr/bin/c++"',
    "      ",
    "        is not able to compile a simple test program.",
    "      ",
    "        It fails with the following output:",
    "      ",
    "          Change Dir: '/tmp/pip-install-bezrep44/z3-solver_0aa7e229cbc64e38837"
    "afb008e43508e/core/build/CMakeFiles/CMakeScratch/TryCompile-iVhi8C'",
    "      ",
    "          Run Build Command(s): /tmp/pip-build-env-uzzex8z4/overlay/lib/"
    "python3.10/site-packages/cmake/data/bin/cmake -E env VERBOSE=1 /usr/bin/make"
    " -f Makefile cmTC_bb938/fast",
    "          /usr/bin/make  -f CMakeFiles/cmTC_bb938.dir/build.make"
    " CMakeFiles/cmTC_bb938.dir/build",
    "          make[1]: Entering directory '/tmp/pip-install-bezrep44/z3-solver_"
    "0aa7e229cbc64e38837afb008e43508e/core/build/CMakeFiles/CMakeScratch/"
    "TryCompile-iVhi8C'",
    "          Building CXX object CMakeFiles/cmTC_bb938.dir/testCXXCompiler.cxx.o",
    "          /usr/bin/c++   -std=c++20  -o CMakeFiles/cmTC_bb938.dir/"
    "testCXXCompiler.cxx.o -c /tmp/pip-install-bezrep44/z3-solver_0aa7e229cbc64e3"
    "8837afb008e43508e/core/build/CMakeFiles/CMakeScratch/TryCompile-iVhi8C/"
    "testCXXCompiler.cxx",
    "          c++: error: unrecognized command line option ‘-std=c++20’; did you"
    " mean ‘-std=c++2a’?",
    "          make[1]: *** [CMakeFiles/cmTC_bb938.dir/build.make:81:"
    " CMakeFiles/cmTC_bb938.dir/testCXXCompiler.cxx.o] Error 1",
    "          make[1]: Leaving directory '/tmp/pip-install-bezrep44/z3-solver_"
    "0aa7e229cbc64e38837afb008e43508e/core/build/CMakeFiles/CMakeScratch/"
    "TryCompile-iVhi8C'",
]
Z3_STEP_FAILURE = (
    '#36 ERROR: process "/bin/sh -c BUILD_MODE=${BUILD_MODE} python3.10'
    " build_submodules.py --skip-z3 && sudo python3.10 -m pip install"
    ' z3-solver==4.13.4.0" did not complete successfully: exit code: 1'
)

LSQUIC_STEP = [
    "#12 [deps 3/7] RUN cd boringssl && cmake . && make",
    "#12 1.203 -- Detecting C compiler ABI info - done",
    "#12 1.512 CMake Error at boringssl/CMakeLists.txt:59 (message):",
    "#12 1.512   Could not find Go",
    "#12 1.513 -- Configuring incomplete, errors occurred!",
    '#12 ERROR: process "/bin/sh -c cd boringssl && cmake . && make" did not'
    " complete successfully: exit code: 1",
]

SED_STEP = [
    "#5 [2/3] RUN sed -i 's/bgpd=no/bgpd=yes/' /etc/frr/daemons &&     sed -i"
    " 's/zebra=no/zebra=yes/' /etc/frr/daemons",
    "#5 0.072 sed: can't read /etc/frr/daemons: No such file or directory",
    "#5 ERROR: process \"/bin/sh -c sed -i 's/bgpd=no/bgpd=yes/' /etc/frr/daemons"
    " &&     sed -i 's/zebra=no/zebra=yes/' /etc/frr/daemons\" did not complete"
    " successfully: exit code: 2",
]
SED_BUILD_CLOSING = (
    'ERROR: failed to build: failed to solve: process "/bin/sh -c sed -i'
    " 's/bgpd=no/bgpd=yes/' /etc/frr/daemons &&     sed -i"
    " 's/zebra=no/zebra=yes/' /etc/frr/daemons\" did not complete successfully:"
    " exit code: 2"
)


@pytest.fixture
def records():
    """Collect the level and message of every record the parser's logger emits.

    Yields:
        The parser, and the list its ``(level, message)`` pairs are appended to.
    """
    parser = DockerOutputParser()
    collected = []

    class Collect(logging.Handler):
        def emit(self, record):
            collected.append((record.levelno, record.getMessage()))

    handler = Collect()
    previous = parser.logger.level
    parser.logger.addHandler(handler)
    parser.logger.setLevel(logging.DEBUG)
    try:
        yield parser, collected
    finally:
        parser.logger.removeHandler(handler)
        parser.logger.setLevel(previous)


def _stream(lines):
    return [{"stream": line + "\n"} for line in lines]


def _errors(collected):
    return [message for level, message in collected if level == logging.ERROR]


def _warnings(collected):
    return [message for level, message in collected if level == logging.WARNING]


@pytest.mark.parametrize("line", NOISE_LINES)
def test_a_successful_builds_error_word_is_not_an_error(records, line):
    """A line of a build that succeeded is no ERROR record for its error word."""
    parser, collected = records

    parser.log_docker_output(_stream([line, "#9 DONE 1.2s"]), task_name=TASK)

    assert _errors(collected) == []


@pytest.mark.parametrize(
    "line",
    [
        "#9 12.40 -- Performing Test CMAKE_HAVE_LIBC_PTHREAD - Failed",
        "#17 45.21 #   Failed test 'listen'",
    ],
)
def test_an_error_word_line_is_logged_at_debug(records, line):
    """A line whose only sign of trouble is an error word is a DEBUG record."""
    parser, collected = records

    parser.log_docker_output(_stream([line]), task_name=TASK)

    assert (logging.DEBUG, f"{TASK}: {line}") in collected


def test_a_warning_with_an_error_word_stays_a_warning(records):
    """A ``Warning:`` line that also says ``failed`` is a WARNING record."""
    parser, collected = records
    line = "#21 310.2 Warning: make check failed for picotls, continuing..."

    parser.log_docker_output(_stream([line]), task_name=TASK)

    assert (logging.WARNING, f"{TASK}: {line}") in collected


def test_a_failed_steps_cmake_error_is_logged_with_its_cause(records):
    """BoringSSL's CMake error and its cause make one ERROR record."""
    parser, collected = records

    parser.log_docker_output(_stream(LSQUIC_STEP), task_name=TASK)

    causes = [
        message
        for message in _errors(collected)
        if "CMake Error at boringssl/CMakeLists.txt:59 (message):" in message
    ]
    assert len(causes) == 1
    assert "Could not find Go" in causes[0]


def test_the_z3_steps_cmake_error_is_logged_before_its_failure(records):
    """The z3 step's CMake error is logged, with its cause, before ``#36 ERROR:``."""
    parser, collected = records
    lines = ["#36 70.03 " + text for text in Z3_STEP_TEXT] + [Z3_STEP_FAILURE]

    parser.log_docker_output(_stream(lines), task_name=TASK)

    errors = _errors(collected)
    cmake = [
        index
        for index, message in enumerate(errors)
        if "CMake Error at" in message and "The C++ compiler" in message
    ]
    failure = errors.index(f"{TASK}: {Z3_STEP_FAILURE}")
    assert len(cmake) == 1
    assert cmake[0] < failure


def test_a_failed_step_without_a_diagnostic_logs_its_last_lines(records):
    """A step that printed no diagnostic shows its last output line at ERROR."""
    parser, collected = records

    parser.log_docker_output(_stream(SED_STEP), task_name=TASK)

    assert _errors(collected) == [
        f"{TASK}: failed step output: sed: can't read /etc/frr/daemons: No such"
        " file or directory",
        f"{TASK}: {SED_STEP[-1]}",
    ]


def test_buildkits_failure_lines_are_errors(records):
    """``#N ERROR:`` and Buildx's closing ``ERROR:`` line are ERROR records."""
    parser, collected = records

    parser.log_docker_output(
        _stream(SED_STEP + ["------", SED_BUILD_CLOSING]), task_name=TASK
    )

    errors = _errors(collected)
    assert f"{TASK}: {SED_STEP[-1]}" in errors
    assert f"{TASK}: {SED_BUILD_CLOSING}" in errors


def test_a_buildx_error_before_any_step_is_logged_at_debug(records):
    """A Buildx ``ERROR:`` line printed before any step is a DEBUG record."""
    parser, collected = records
    line = "ERROR: failed to find target default"

    parser.log_docker_output(_stream([line]), task_name=TASK)

    assert (logging.DEBUG, f"{TASK}: {line}") in collected
    assert _errors(collected) == []


def test_a_buildx_error_before_a_later_builds_steps_is_logged_at_debug(records):
    """A former build's steps leave a later build's early ``ERROR:`` at DEBUG."""
    parser, collected = records
    line = "ERROR: failed to find target default"
    parser.log_docker_output(_stream(["#1 [internal] load build definition"]), TASK)

    parser.log_docker_output(_stream([line]), task_name=TASK)

    assert (logging.DEBUG, f"{TASK}: {line}") in collected
    assert _errors(collected) == []


def test_an_error_chunk_given_to_the_parser_is_its_only_error(records):
    """An ``{"error": ...}`` chunk read by the parser is its only ERROR record.

    The chunk is passed to ``log_docker_output`` directly. A failed legacy
    (Docker SDK) build reaches the parser only through
    ``log_and_raise_build_exception``'s replay of its build log, since the SDK
    raises before it returns the build's output.
    """
    parser, collected = records

    parser.log_docker_output(
        [
            {"stream": "Step 1/2 : RUN make\n"},
            {"stream": "error: something\n"},
            {"error": "The command '/bin/sh -c make' returned a non-zero code: 2"},
        ],
        task_name=TASK,
    )

    assert _errors(collected) == [
        f"Error from {TASK}: The command '/bin/sh -c make' returned a non-zero"
        " code: 2"
    ]


def test_only_the_failed_steps_diagnostic_is_an_error(records):
    """With steps interleaved, a step that succeeds leaves no ERROR record."""
    parser, collected = records

    parser.log_docker_output(
        _stream(
            [
                "#7 [deps 2/7] RUN cmake .",
                "#8 [deps 3/7] RUN ./configure",
                "#8 0.402 error: optional plugin missing, building without it",
                "#7 0.512 CMake Error at CMakeLists.txt:12 (message):",
                "#8 0.603 checking for gcc... gcc",
                "#7 0.512   Could not find Go",
                "#8 DONE 2.1s",
                '#7 ERROR: process "/bin/sh -c cmake ." did not complete'
                " successfully: exit code: 1",
            ]
        ),
        task_name=TASK,
    )

    errors = _errors(collected)
    assert any("Could not find Go" in message for message in errors)
    assert not any("optional plugin missing" in message for message in errors)


def test_a_failed_step_shows_none_of_an_earlier_builds_output(records):
    """A build's failed step shows its own output, not a former build's step."""
    parser, collected = records
    parser.log_docker_output(
        _stream(["#5 0.100 error: optional plugin missing", "#5 DONE 0.2s"]),
        task_name=TASK,
    )

    parser.log_docker_output(_stream(SED_STEP), task_name=TASK)

    assert not any(
        "optional plugin missing" in message for message in _errors(collected)
    )


def test_a_raw_output_failure_line_is_an_error(records):
    """A failure line given as raw text, not a dict, is an ERROR record."""
    parser, collected = records

    parser.log_docker_output(list(SED_STEP), task_name=TASK)

    assert f"{TASK}: {SED_STEP[-1]}" in _errors(collected)


def test_a_raw_output_warning_line_is_a_warning(records):
    """A ``Warning:`` line given as raw text, not a dict, is one WARNING record."""
    parser, collected = records
    line = "#5 0.1 Warning: something failed"

    parser.log_docker_output([line], task_name=TASK)

    warnings = [message for level, message in collected if level == logging.WARNING]
    assert warnings == [f"{TASK}: {line}"]


STEP_FAILURE = (
    '#4 ERROR: process "/bin/sh -c make" did not complete successfully: exit code: 2'
)
DAEMON_EOF = (
    "ERROR: failed to receive status: rpc error: code = Unavailable desc = error"
    " reading from server: EOF"
)


def _step_lines(texts):
    return ["#4 1.0 " + text for text in texts]


def _failed_step(texts):
    return _stream(["#4 [2/3] RUN make"] + _step_lines(texts) + [STEP_FAILURE])


def _shown(entries):
    return [f"{TASK}: failed step output: {entry}" for entry in entries]


def test_a_failed_step_logs_its_first_three_diagnostics_with_two_lines_each(
    records,
):
    """Of five diagnostics, the first three are logged, each with 2 lines."""
    parser, collected = records
    texts = []
    for number in range(1, 6):
        texts += [
            f"main.c:{number}:1: error: fault {number}",
            f"note {number}a",
            f"note {number}b",
            f"note {number}c",
        ]

    parser.log_docker_output(_failed_step(texts), task_name=TASK)

    assert _errors(collected) == _shown(
        [
            f"main.c:{number}:1: error: fault {number} | note {number}a"
            f" | note {number}b"
            for number in range(1, 4)
        ]
    ) + [f"{TASK}: {STEP_FAILURE}"]


def test_a_failed_step_without_a_diagnostic_logs_its_last_three_lines(records):
    """A step that printed 5 lines and no diagnostic shows its last 3, in order."""
    parser, collected = records

    parser.log_docker_output(
        _failed_step([f"line {number}" for number in range(1, 6)]), task_name=TASK
    )

    assert _errors(collected) == _shown(["line 3", "line 4", "line 5"]) + [
        f"{TASK}: {STEP_FAILURE}"
    ]


def test_a_failed_step_keeps_its_first_diagnostics_not_its_later_ones(records):
    """A step's first diagnostics are logged, and the ones after them are not."""
    parser, collected = records
    texts = [
        "CMake Error at CMakeLists.txt:3 (message):",
        "  Could not find Go",
        "-- Configuring incomplete, errors occurred!",
        "error: first build failed",
        "retrying",
        "retrying again",
        "E: Unable to locate package golang",
        "apt failed",
        "giving up",
        "c++: error: no input files",
        "compilation terminated.",
        "make: *** [all] Error 1",
    ]

    parser.log_docker_output(_failed_step(texts), task_name=TASK)

    errors = _errors(collected)
    first = _shown(
        [
            "CMake Error at CMakeLists.txt:3 (message): | Could not find Go"
            " | -- Configuring incomplete, errors occurred!"
        ]
    )
    assert errors[:1] == first
    assert not any("c++: error: no input files" in message for message in errors)


def test_each_of_a_steps_first_diagnostics_has_its_own_next_lines(records):
    """Diagnostics printed one after another each carry their next 2 lines."""
    parser, collected = records
    texts = ["error: one", "error: two", "error: three", "error: four", "after"]

    parser.log_docker_output(_failed_step(texts), task_name=TASK)

    assert _errors(collected) == _shown(
        [
            "error: one | error: two | error: three",
            "error: two | error: three | error: four",
            "error: three | error: four | after",
        ]
    ) + [f"{TASK}: {STEP_FAILURE}"]


@pytest.mark.parametrize(
    "diagnostic",
    [
        "foo.c:12:5: error: 'x' undeclared (first use in this function)",
        "error: could not compile `quiche` due to 2 previous errors",
        "fatal error: zlib.h: No such file or directory",
        "E: Unable to locate package wireshark",
        "CMake Error at boringssl/CMakeLists.txt:59 (message):",
    ],
)
def test_each_diagnostic_form_is_logged_with_its_next_lines(records, diagnostic):
    """A step's only diagnostic is logged with its next 2 lines, whatever its form."""
    parser, collected = records
    texts = [diagnostic, "detail 1", "detail 2", "detail 3", "detail 4"]

    parser.log_docker_output(_failed_step(texts), task_name=TASK)

    assert _errors(collected) == _shown([f"{diagnostic} | detail 1 | detail 2"]) + [
        f"{TASK}: {STEP_FAILURE}"
    ]


# A build cut short by the BuildKit daemon while steps #12 and #13 ran
CUT_SHORT_BUILD = [
    "#12 [3/5] RUN apt-get install -y foo",
    "#13 [4/5] RUN ./configure",
    "#12 821.4 Err:135 http://archive.ubuntu.com/ubuntu focal/main amd64 foo",
    "#12 821.4   Connection failed [IP: 91.189.92.22 80]",
    "#13 821.5 checking for gcc... gcc",
    "#12 900.0 E: Failed to fetch http://archive.ubuntu.com/foo.deb",
    "#13 900.1 checking whether the C compiler works... yes",
    "#12 900.2 Fetched 12.3 MB in 15min (13.6 kB/s)",
    DAEMON_EOF,
]
CUT_SHORT_ERRORS = [f"{TASK}: {DAEMON_EOF}"]
RUNNING = f"{TASK}: step still running when the build ended: "
CUT_SHORT_RUNNING = [
    f"{RUNNING}#12 [3/5] RUN apt-get install -y foo (last output at 900.2s)",
    f"{RUNNING}#13 [4/5] RUN ./configure (last output at 900.1s)",
]


def _warnings_and_errors(collected):
    return [message for level, message in collected if level >= logging.WARNING]


def test_a_build_ended_without_a_failed_step_names_its_running_steps(records):
    """A build cut short names each running step at WARNING, before its last line."""
    parser, collected = records

    parser.log_docker_output(_stream(CUT_SHORT_BUILD), task_name=TASK)

    assert _warnings_and_errors(collected) == CUT_SHORT_RUNNING + CUT_SHORT_ERRORS


def test_a_running_steps_diagnostic_keeps_the_level_it_arrived_at(records):
    """A cut-short step's apt ``E:`` line stays a DEBUG record, logged once."""
    parser, collected = records
    line = "#12 900.0 E: Failed to fetch http://archive.ubuntu.com/foo.deb"

    parser.log_docker_output(_stream(CUT_SHORT_BUILD), task_name=TASK)

    assert [
        (level, message) for level, message in collected if "Failed to fetch" in message
    ] == [(logging.DEBUG, f"{TASK}: {line}")]


def test_a_build_cut_short_after_a_failed_build_still_names_its_running_steps(
    records,
):
    """A former build's failed step leaves a later build's running steps named."""
    parser, collected = records
    parser.log_docker_output(_stream(SED_STEP), task_name=TASK)
    collected.clear()

    parser.log_docker_output(_stream(CUT_SHORT_BUILD), task_name=TASK)

    assert _errors(collected) == CUT_SHORT_ERRORS
    assert _warnings(collected) == CUT_SHORT_RUNNING


def test_a_second_closing_line_names_the_running_steps_once(records):
    """Each running step is named once, before the first closing line."""
    parser, collected = records

    parser.log_docker_output(_stream(CUT_SHORT_BUILD + [DAEMON_EOF]), task_name=TASK)

    assert _warnings_and_errors(collected) == CUT_SHORT_RUNNING + [
        f"{TASK}: {DAEMON_EOF}",
        f"{TASK}: {DAEMON_EOF}",
    ]


def test_a_healthy_running_steps_error_line_is_no_error_when_the_build_ends(
    records,
):
    """A pip step that recovered from an ``error:`` line is named, not blamed."""
    parser, collected = records
    lines = [
        "#8 [2/2] RUN pip install foo",
        "#8 30.10   error: subprocess-exited-with-error",
        "#8 31.00 Successfully installed foo-1.0",
        DAEMON_EOF,
    ]

    parser.log_docker_output(_stream(lines), task_name=TASK)

    assert _errors(collected) == [f"{TASK}: {DAEMON_EOF}"]
    assert _warnings(collected) == [
        f"{RUNNING}#8 [2/2] RUN pip install foo (last output at 31.00s)"
    ]
    assert (logging.DEBUG, f"{TASK}: {lines[1]}") in collected


def _header(length):
    prefix = "#9 [deps 3/8] RUN apt-get install -y "
    return prefix + "x" * (length - len(prefix))


@pytest.mark.parametrize(
    "header, shown",
    [
        (_header(120), _header(120)),
        (_header(121), _header(117) + "..."),
    ],
    ids=["120 characters", "121 characters"],
)
def test_a_running_steps_header_is_cut_past_120_characters(records, header, shown):
    """A RUN header longer than 120 characters is named by its first 117 and ``...``."""
    parser, collected = records
    lines = [header, "#9 592.1 Get:21 http://archive.ubuntu.com/ubuntu foo", DAEMON_EOF]

    parser.log_docker_output(_stream(lines), task_name=TASK)

    assert _warnings(collected) == [f"{RUNNING}{shown} (last output at 592.1s)"]


def test_a_running_step_with_no_output_line_is_named_by_its_header(records):
    """A step that printed no timed output line is named without a time."""
    parser, collected = records
    lines = [
        "#5 [base 1/4] FROM docker.io/library/ubuntu:20.04",
        "#5 sha256:4f4fb700ef54 1.2MB / 27.5MB 0.3s",
        DAEMON_EOF,
    ]

    parser.log_docker_output(_stream(lines), task_name=TASK)

    assert _warnings(collected) == [
        f"{RUNNING}#5 [base 1/4] FROM docker.io/library/ubuntu:20.04"
    ]


def test_a_running_step_whose_header_was_not_read_is_named_by_its_number(records):
    """A step whose output arrived without its header line is named ``#N``."""
    parser, collected = records

    parser.log_docker_output(_stream(["#9 5.000 compiling", DAEMON_EOF]), TASK)

    assert _warnings(collected) == [f"{RUNNING}#9 (last output at 5.000s)"]


@pytest.mark.parametrize("end", ["#7 DONE 0.2s", "#7 CACHED"])
def test_a_finished_steps_diagnostic_is_not_logged_when_the_build_ends(records, end):
    """A step that ended before the build was cut short is neither logged nor named."""
    parser, collected = records
    lines = [
        "#7 [2/3] RUN ./configure",
        "#7 0.100 error: optional plugin missing, building without it",
        end,
        "#8 [3/3] RUN make",
        "#8 5.000 compiling",
        DAEMON_EOF,
    ]

    parser.log_docker_output(_stream(lines), task_name=TASK)

    assert _errors(collected) == [f"{TASK}: {DAEMON_EOF}"]
    assert _warnings(collected) == [
        f"{RUNNING}#8 [3/3] RUN make (last output at 5.000s)"
    ]


def test_after_a_failed_step_the_closing_line_logs_no_other_steps_output(
    records,
):
    """Once a step failed, Buildx's closing line neither logs nor names another step."""
    parser, collected = records
    lines = [
        "#7 [a 2/3] RUN ./configure",
        "#7 0.100 error: optional plugin missing, building without it",
        SED_STEP[0],
        SED_STEP[1],
        SED_STEP[2],
        SED_BUILD_CLOSING,
    ]

    parser.log_docker_output(_stream(lines), task_name=TASK)

    assert _errors(collected) == [
        f"{TASK}: failed step output: sed: can't read /etc/frr/daemons: No such"
        " file or directory",
        f"{TASK}: {SED_STEP[2]}",
        f"{TASK}: {SED_BUILD_CLOSING}",
    ]
    assert _warnings(collected) == []


def test_a_dockerfile_parse_errors_closing_line_is_an_error(records):
    """Buildx's closing ``ERROR:`` line is an error with no step failed or running."""
    parser, collected = records
    closing = (
        "ERROR: failed to solve: dockerfile parse error on line 3: unknown"
        " instruction: FOO"
    )
    lines = [
        '#0 building with "default" instance using docker driver',
        "#1 [internal] load build definition from Dockerfile",
        "#1 transferring dockerfile: 2B done",
        "#1 DONE 0.0s",
        "Dockerfile:3",
        closing,
    ]

    parser.log_docker_output(_stream(lines), task_name=TASK)

    assert _errors(collected) == [f"{TASK}: {closing}"]
    assert _warnings(collected) == []


def _closing(collected):
    return [message for _, message in collected if message.startswith(f"{TASK} ")][-1]


@pytest.mark.parametrize(
    "line",
    [
        "Step 2/5 : RUN make || echo failed",
        "Step 2/5 : RUN echo Warning: no tests",
        "Step 2/5 : RUN echo Sending build context of 3MB",
    ],
    ids=["error word", "warning", "build context"],
)
def test_a_legacy_step_line_counts_whatever_its_command_holds(records, line):
    """A legacy step counts when its command holds words another check looks for."""
    parser, collected = records

    parser.log_docker_output(
        _stream(["Step 1/5 : FROM ubuntu:22.04", line, "Successfully built 0a1b2c"]),
        task_name=TASK,
    )

    assert (
        logging.INFO,
        f"{TASK} [========------------] 40%: Successfully built 0a1b2c",
    ) in collected
    assert _closing(collected) == (
        f"{TASK} complete. Docker build completed: 2/5 steps"
    )


def test_a_legacy_step_line_with_an_error_word_is_logged_at_debug(records):
    """A legacy step line that holds an error word is a DEBUG record."""
    parser, collected = records
    line = "Step 2/5 : RUN make || echo failed"

    parser.log_docker_output(_stream([line]), task_name=TASK)

    assert (logging.DEBUG, f"{TASK}: {line}") in collected


@pytest.mark.parametrize(
    "command, levels",
    [("RUN make", []), ("RUN make || echo failed", [logging.DEBUG])],
    ids=["plain", "error word"],
)
@pytest.mark.parametrize(
    "count",
    [
        "1/0",
        "1000000/2",
        "1/1000000",
        "1" * 400 + "/2",
        "1" * 5000 + "/2",
        "1/" + "1" * 5000,
    ],
    ids=[
        "total of 0",
        "7-digit step",
        "7-digit total",
        "400-digit step",
        "5000-digit step",
        "5000-digit total",
    ],
)
def test_a_step_line_no_dockerfile_gives_is_an_ordinary_line(
    records, count, command, levels
):
    """A step line with an impossible number counts nothing; its words set its level."""
    parser, collected = records
    line = f"Step {count} : {command}"

    parser.log_docker_output(
        _stream(["Step 1/2 : FROM ubuntu:22.04", line, "Successfully built 0a1b2c"]),
        task_name=TASK,
    )

    assert [level for level, message in collected if command in message] == levels
    assert (
        logging.INFO,
        f"{TASK} [==========----------] 50%: Successfully built 0a1b2c",
    ) in collected
    assert _closing(collected) == (
        f"{TASK} complete. Docker build completed: 1/2 steps"
    )


def test_a_step_line_with_six_digit_numbers_counts(records):
    """The longest numbers a step line is read with are six digits long."""
    parser, collected = records

    parser.log_docker_output(_stream(["Step 100000/200000 : RUN make"]), TASK)

    assert _closing(collected) == (
        f"{TASK} complete. Docker build completed: 100000/200000 steps"
    )


def test_a_build_without_step_lines_reports_no_earlier_builds_steps(records):
    """A Buildx build read after a legacy one shows none of the legacy count."""
    parser, collected = records
    parser.log_docker_output(
        _stream(["Step 1/2 : FROM ubuntu:22.04", "Step 2/2 : RUN make"]), TASK
    )
    first = _closing(collected)
    collected.clear()

    parser.log_docker_output(
        _stream(["#1 [1/1] RUN make", "#1 DONE 0.2s", "Successfully built 0a1b2c"]),
        TASK,
    )

    assert first == f"{TASK} complete. Docker build completed: 2/2 steps"
    assert (
        logging.INFO,
        f"{TASK} [--------------------] 0%: Successfully built 0a1b2c",
    ) in collected
    assert _closing(collected) == f"{TASK} complete. Docker build completed"


def test_a_builds_first_line_is_logged_when_the_last_build_ended_on_it(records):
    """A line is a repeat only within one build, not of the former build's last."""
    parser, collected = records
    line = "Successfully tagged panther:latest"
    parser.log_docker_output(_stream([line, line]), TASK)
    first = [message for _, message in collected if line in message]
    collected.clear()

    parser.log_docker_output(_stream([line]), TASK)

    assert len(first) == 1
    assert [message for _, message in collected if line in message] == first


# BuildKit's lines for a cache source that cannot be reached; it then builds on
CACHE_IMPORT = "#5 importing cache manifest from localhost:1/panther-cache:none"
CACHE_IMPORT_FAILURE = (
    "#5 ERROR: failed to configure registry cache importer: failed to do request:"
    ' Head "https://localhost:1/v2/panther-cache/manifests/none": dial tcp [::1]:1:'
    " i/o timeout"
)
FAILED_CACHE_IMPORT = [
    "#1 [internal] load build definition from Dockerfile",
    "#1 DONE 0.0s",
    "#4 [1/2] FROM docker.io/library/ubuntu:20.04",
    "#4 DONE 0.0s",
    CACHE_IMPORT,
    CACHE_IMPORT_FAILURE,
]


@pytest.mark.parametrize("as_items", [_stream, list], ids=["stream", "raw"])
def test_a_failed_cache_import_of_a_build_that_succeeds_is_a_warning(records, as_items):
    """A build that goes on without its cache logs one WARNING and no ERROR."""
    parser, collected = records
    lines = FAILED_CACHE_IMPORT + [
        "#6 [2/2] RUN echo built",
        "#6 0.200 built",
        "#6 DONE 0.3s",
        "#7 exporting to image",
        "#7 exporting layers done",
        "#7 DONE 0.1s",
        "------",
        " > importing cache manifest from localhost:1/panther-cache:none:",
        "------",
    ]

    parser.log_docker_output(as_items(lines), task_name=TASK)

    assert _warnings_and_errors(collected) == [f"{TASK}: {CACHE_IMPORT_FAILURE}"]
    assert _errors(collected) == []


def test_a_step_that_fails_after_a_failed_cache_import_is_an_error(records):
    """The step's output, its failure line and the closing line stay errors."""
    parser, collected = records
    failure = STEP_FAILURE.replace("#4 ", "#6 ")
    cause = failure.removeprefix("#6 ERROR: ")
    closing = f"ERROR: failed to build: failed to solve: {cause}"
    lines = FAILED_CACHE_IMPORT + [
        "#6 [2/2] RUN make",
        "#6 0.200 make: *** No targets specified and no makefile found.  Stop.",
        failure,
        closing,
    ]

    parser.log_docker_output(_stream(lines), task_name=TASK)

    assert _warnings(collected) == [f"{TASK}: {CACHE_IMPORT_FAILURE}"]
    assert _errors(collected) == [
        f"{TASK}: failed step output: make: *** No targets specified and no makefile"
        " found.  Stop.",
        f"{TASK}: {failure}",
        f"{TASK}: {closing}",
    ]


def test_a_build_cut_short_after_a_failed_cache_import_names_its_running_steps(
    records,
):
    """A failed cache import is no failed step: the running steps are still named."""
    parser, collected = records

    parser.log_docker_output(
        _stream([CACHE_IMPORT, CACHE_IMPORT_FAILURE] + CUT_SHORT_BUILD), task_name=TASK
    )

    assert (
        _warnings(collected) == [f"{TASK}: {CACHE_IMPORT_FAILURE}"] + CUT_SHORT_RUNNING
    )
    assert _errors(collected) == CUT_SHORT_ERRORS


def test_a_failed_cache_import_that_printed_a_line_is_no_running_step(records):
    """The import has ended: only the step that still ran is named."""
    parser, collected = records
    lines = [
        CACHE_IMPORT,
        "#5 0.201 error: i/o timeout",
        "#5 0.202 retrying in 1s",
        CACHE_IMPORT_FAILURE,
        "#6 [2/2] RUN make",
        "#6 1.000 cc -c main.c",
        DAEMON_EOF,
    ]

    parser.log_docker_output(_stream(lines), task_name=TASK)

    assert _warnings(collected) == [
        f"{TASK}: {CACHE_IMPORT_FAILURE}",
        f"{RUNNING}#6 [2/2] RUN make (last output at 1.000s)",
    ]
    assert _errors(collected) == CUT_SHORT_ERRORS


def test_a_failed_step_with_the_number_of_an_earlier_builds_import_is_an_error(
    records,
):
    """A former build's cache import does not soften a later build's failed step."""
    parser, collected = records
    parser.log_docker_output(_stream(FAILED_CACHE_IMPORT), task_name=TASK)
    collected.clear()

    parser.log_docker_output(_stream(SED_STEP), task_name=TASK)

    assert f"{TASK}: {SED_STEP[-1]}" in _errors(collected)
    assert _warnings(collected) == []


def test_a_base_image_that_is_not_found_is_an_error(records):
    """An ``[internal]`` step has no ``n/m`` count, and its failure is an error."""
    parser, collected = records
    failure = "#2 ERROR: docker.io/frrouting/frr:10.2.1: not found"
    closing = (
        "ERROR: failed to build: failed to solve: frrouting/frr:10.2.1: failed to"
        " resolve source metadata for docker.io/frrouting/frr:10.2.1:"
        " docker.io/frrouting/frr:10.2.1: not found"
    )
    lines = [
        "#2 [internal] load metadata for docker.io/frrouting/frr:10.2.1",
        "#2 ...",
        "#3 [auth] frrouting/frr:pull token for registry-1.docker.io",
        "#3 DONE 0.0s",
        "#2 [internal] load metadata for docker.io/frrouting/frr:10.2.1",
        failure,
        "------",
        " > [internal] load metadata for docker.io/frrouting/frr:10.2.1:",
        "------",
        closing,
    ]

    parser.log_docker_output(_stream(lines), task_name=TASK)

    assert _errors(collected) == [f"{TASK}: {failure}", f"{TASK}: {closing}"]


def test_a_buildkit_header_whose_command_echoes_a_warning_is_no_warning(records):
    """Only what the step prints is a warning, not the command in its header."""
    parser, collected = records
    header = (
        "#8 [base 3/4] RUN make &&     (make check || echo"
        ' "Warning: make check failed for $DEP_NAME, continuing...")'
    )
    printed = "#8 310.2 Warning: make check failed for picotls, continuing..."

    parser.log_docker_output(_stream([header, printed, "#8 DONE 311.0s"]), TASK)

    assert (logging.DEBUG, f"{TASK}: {header}") in collected
    assert _warnings_and_errors(collected) == [f"{TASK}: {printed}"]


def test_a_legacy_step_whose_command_echoes_a_warning_is_a_step_line(records):
    """A legacy step line is a progress line; what it prints and its failure stay."""
    parser, collected = records
    error = (
        "The command '/bin/sh -c echo \"Warning: no tests\" && exit 2' returned a"
        " non-zero code: 2"
    )

    parser.log_docker_output(
        [
            {"stream": 'Step 2/5 : RUN echo "Warning: no tests" && exit 2'},
            {"stream": "\n"},
            {"stream": " ---> Running in 47aea86f03f0\n"},
            {"stream": "Warning: no tests\n"},
            {"error": error},
        ],
        task_name=TASK,
    )

    assert (
        logging.INFO,
        f"{TASK} [========------------] 40%: Step 2/5: RUN echo"
        ' "Warning: no tests" && exit 2',
    ) in collected
    assert _warnings(collected) == [f"{TASK}: Warning: no tests"]
    assert _errors(collected) == [f"Error from {TASK}: {error}"]


def test_a_printed_chunk_that_starts_like_a_step_line_keeps_its_warning(records):
    """A step's own line comes alone: more lines in one item were printed."""
    parser, collected = records

    parser.log_docker_output(
        [
            {"stream": "Step 3/9 : unpack\nWarning: disk nearly full\ndone\n"},
            {"stream": "Step 6/9 : unpack\ndone\n"},
        ],
        task_name=TASK,
    )

    assert collected[:2] == [
        (
            logging.WARNING,
            f"{TASK}: Step 3/9 : unpack\nWarning: disk nearly full\ndone",
        ),
        (logging.INFO, f"{TASK} [=============-------] 67%: Step 6/9: unpack"),
    ]
