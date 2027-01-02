"""The GDB script and the outputs gdb registers follow its typed config.

gdb is set up through setup_environment with the real command builder and a
recorder on modify_service_commands that calls through to the real method, so
the service's commands hold what a run would get. The script is the text the
pre-run command writes to the service's script file.
"""

import logging
import os
import re
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml
from pydantic import ValidationError

from panther.config import ConfigurationManager
from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.command_processor.builders import service_builder
from panther.core.command_processor.core.processor import CommandProcessor
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.gdb.config_schema import (
    GdbConfig,
)
from panther.plugins.environments.execution_environment.gdb.gdb import GdbEnvironment
from panther.plugins.environments.network_environment.docker_compose import (
    docker_compose_command_adapter,
)

SERVICE = "server"
TIMESTAMP = "ts1"
LOG_FILE = f"/app/logs/{SERVICE}_gdb_log_{TIMESTAMP}.log"
CORE_FILE = f"/app/logs/{SERVICE}_core_dump_{TIMESTAMP}.core"
SCRIPT_WRITE = re.compile(
    r"cat > /app/logs/"
    + re.escape(f"{SERVICE}_gdb_script_{TIMESTAMP}.gdb")
    + r" << 'EOF'\n(.*?)\nEOF",
    re.S,
)


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Leave no environment subscribed to the process-wide event manager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


def _set_up(tmp_path, config=None, target_platform=None):
    """Set gdb up for one service and return the environment, service and record."""
    env = GdbEnvironment(
        config or GdbConfig(),
        str(tmp_path),
        "execution_environment",
        "gdb",
        EventManager(),
        target_platform=target_platform,
    )
    service = SimpleNamespace(
        service_name=SERVICE,
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
    )
    real = env.modify_service_commands
    recorded = []

    def recorder(target, modification_type, modifications):
        recorded.append(modification_type)
        return real(target, modification_type, modifications)

    env.modify_service_commands = recorder
    env.setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp=TIMESTAMP,
        plugin_manager=MagicMock(),
    )
    assert "gdb_wrapper" in recorded
    return env, service


def _script_lines(service):
    """Return the lines of the GDB script the pre-run commands write."""
    [script] = [
        match.group(1)
        for command in service.run_cmd["pre_run_cmds"]
        for match in SCRIPT_WRITE.finditer(command)
    ]
    return script.split("\n")


def _post_crash_lines(lines):
    """Return the analysis lines after the instruction dump, up to the syscall part."""
    start = lines.index("  x/5i $pc") + 1
    end = lines.index("  echo '\\n--- Syscall Context ---\\n'")
    return lines[start:end]


class TestTheDebugEnvironmentIsSetInTheScript:
    """Each debug variable is one 'set environment' line before the run command."""

    def test_the_default_variables_are_set_before_the_run(self, tmp_path):
        _, service = _set_up(tmp_path)

        lines = _script_lines(service)

        expected = [
            f"set environment CORE_DUMP_FILE={CORE_FILE}",
            "set environment MALLOC_CHECK_=2",
            "set environment LIBC_FATAL_STDERR_=1",
            "set environment SEGFAULT_SIGNALS=all",
        ]
        run = lines.index("run")
        start = lines.index(expected[0])
        assert lines[start : start + len(expected)] == expected
        assert start + len(expected) < run
        assert sum(line.startswith("set environment ") for line in lines) == 4

    def test_asan_options_and_configured_variables_are_set(self, tmp_path):
        config = GdbConfig(
            enable_core_dumps=False,
            enable_asan=True,
            asan_options=["symbolize=1", "detect_leaks=0"],
            debug_env_vars={"MY_VAR": "a b c", "DEPTH": 3},
        )
        _, service = _set_up(tmp_path, config)

        lines = _script_lines(service)

        assert [line for line in lines if line.startswith("set environment ")] == [
            "set environment ASAN_OPTIONS=symbolize=1:detect_leaks=0",
            "set environment MY_VAR=a b c",
            "set environment DEPTH=3",
        ]
        assert lines.index("set environment DEPTH=3") < lines.index("run")

    def test_a_value_with_an_apostrophe_is_set_as_written(self, tmp_path):
        config = GdbConfig(enable_core_dumps=False, debug_env_vars={"GREETING": "it's"})
        _, service = _set_up(tmp_path, config)

        lines = _script_lines(service)

        assert [line for line in lines if line.startswith("set environment ")] == [
            "set environment GREETING=it's"
        ]

    @pytest.mark.parametrize(
        "fields",
        [
            {"debug_env_vars": {"DB_PASS": "two hunter2"}},
            {"debug_env_vars": {"DB_PASSWORD": "it's a #1 > hunter2"}},
            {
                "init_commands": [
                    "set environment MODE a",
                    "set environment DB_PASS hunter2",
                ]
            },
        ],
        ids=["two words", "signs of a shell", "after a harmless one"],
    )
    def test_no_log_line_shows_a_sensitive_value(self, tmp_path, monkeypatch, fields):
        lines = []
        monkeypatch.setattr(logging.Logger, "isEnabledFor", lambda *_: True)
        monkeypatch.setattr(
            logging.Logger,
            "handle",
            lambda _, record: lines.append(record.getMessage()),
        )

        _, service = _set_up(tmp_path, GdbConfig(**fields))
        # As the Docker Compose environment passes them on
        commands = CommandProcessor().process_commands(service.run_cmd)
        adapter = docker_compose_command_adapter.DockerComposeCommandAdapter()
        adapted = adapter.adapt_commands(commands)
        adapter.adapt_commands({"pre_run_cmds": service.run_cmd["pre_run_cmds"]})

        assert "hunter2" in "\n".join(_script_lines(service))
        assert "hunter2" in str(adapted["pre_run_cmds"])
        for start in (
            "Parsed command: cat",
            "Applied modifications",
            "Processing phase",
        ):
            assert [line for line in lines if line.startswith(start)]
        assert [line for line in lines if "hunter2" in line] == []

    def test_no_variables_write_no_environment_section(self, tmp_path):
        config = GdbConfig(enable_core_dumps=False, debug_env_vars={})
        _, service = _set_up(tmp_path, config)

        lines = _script_lines(service)

        assert not any(line.startswith("set environment ") for line in lines)
        assert "# === DEBUGGED PROGRAM ENVIRONMENT ===" not in lines

    @pytest.mark.parametrize(
        "debug_env_vars",
        [
            pytest.param("missing", id="field-missing"),
            pytest.param(None, id="field-none"),
            pytest.param("", id="field-empty-string"),
            pytest.param([], id="field-empty-list"),
            pytest.param(0, id="field-zero"),
            pytest.param(False, id="field-false"),
        ],
    )
    def test_a_config_object_without_debug_variables_sets_none(
        self, tmp_path, debug_env_vars
    ):
        """A config that is not a GdbConfig may lack the field or hold an empty value.

        Such a config is one built by hand, or one the plugin factory passes on
        when it finds no schema for the entry, which it does not for gdb. Its
        script is the one of a GdbConfig with no variables.
        """
        fields = GdbConfig(enable_core_dumps=False).model_dump()
        del fields["debug_env_vars"]
        if debug_env_vars != "missing":
            fields["debug_env_vars"] = debug_env_vars
        _, empty = _set_up(
            tmp_path / "empty", GdbConfig(enable_core_dumps=False, debug_env_vars={})
        )
        EventManager.reset_instance()

        _, service = _set_up(tmp_path / "out", SimpleNamespace(**fields))

        lines = _script_lines(service)
        assert not any(line.startswith("set environment ") for line in lines)
        assert "# === DEBUGGED PROGRAM ENVIRONMENT ===" not in lines
        assert lines == _script_lines(empty)


class TestAConfigObjectWithoutAFieldGetsGdbConfigsDefault:
    """A config object that is not a GdbConfig may lack a field the script needs.

    A config loaded from a file is a GdbConfig and lacks none.
    """

    @pytest.mark.parametrize("backtrace_full", [True, False])
    @pytest.mark.parametrize(
        "field",
        [
            "post_crash_commands",
            "break_on_signals",
            "run_command",
            "max_backtrace_depth",
        ],
    )
    def test_the_script_is_the_one_of_the_default(
        self, tmp_path, field, backtrace_full
    ):
        config = GdbConfig(backtrace_full=backtrace_full)
        fields = config.model_dump()
        del fields[field]
        _, default = _set_up(tmp_path / "default", config)
        EventManager.reset_instance()

        _, service = _set_up(tmp_path / "out", SimpleNamespace(**fields))

        assert _script_lines(service) == _script_lines(default)

    def test_an_empty_list_is_not_a_missing_field(self, tmp_path):
        fields = GdbConfig().model_dump()
        fields.update(break_on_signals=[], post_crash_commands=[])

        _, service = _set_up(tmp_path, SimpleNamespace(**fields))

        lines = _script_lines(service)
        assert _post_crash_lines(lines) == []
        assert not any(line.startswith("handle SIGSEGV ") for line in lines)


class TestTheScriptReadsTheConfig:
    """The script's signals, catchpoints, commands and backtrace follow the config."""

    def test_the_configured_values_reach_the_script(self, tmp_path):
        config = GdbConfig(
            break_on_signals=["SIGUSR1"],
            break_on_exceptions=False,
            init_commands=["set print elements 4"],
            max_backtrace_depth="7",
            backtrace_full=False,
            run_command="start",
        )
        _, service = _set_up(tmp_path, config)

        lines = _script_lines(service)

        assert "handle SIGUSR1 stop print pass" in lines
        assert not any(line.startswith("handle SIGSEGV ") for line in lines)
        assert "catch throw" not in lines
        assert "set print elements 4" in lines
        assert "  bt 7" in lines
        assert not any(line.startswith("  bt full") for line in lines)
        assert "start" in lines
        assert "run" not in lines

    def test_the_post_crash_commands_are_the_one_list(self, tmp_path):
        _, service = _set_up(tmp_path)

        lines = _script_lines(service)

        assert _post_crash_lines(lines) == [
            "  info registers",
            "  info locals",
            "  info args",
            "  disassemble",
            "  info sharedlibrary",
            "  info files",
            "  info signals",
            "  thread apply all bt",
        ]

    def test_configured_post_crash_commands_replace_the_default(self, tmp_path):
        _, service = _set_up(tmp_path, GdbConfig(post_crash_commands=["bt"]))

        assert _post_crash_lines(_script_lines(service)) == ["  bt"]

    @pytest.mark.parametrize(
        ("backtrace_full", "backtrace"),
        [
            pytest.param(True, "  bt full 50", id="full"),
            pytest.param(False, "  bt 50", id="brief"),
        ],
    )
    def test_the_analysis_logs_the_frames_before_the_instruction_dump(
        self, tmp_path, backtrace_full, backtrace
    ):
        """The frames reach the session log even when the instruction dump fails.

        After a call through a null function pointer the program stops at
        address 0, which the instruction dump cannot read, and that error ends
        the analysis.
        """
        _, service = _set_up(tmp_path, GdbConfig(backtrace_full=backtrace_full))

        lines = _script_lines(service)

        define = lines.index("define analyze_error")
        assert define < lines.index(backtrace) < lines.index("  x/5i $pc")


ERROR_DETECTED = ["  echo '\\n=== ERROR DETECTED ===\\n'"]
PROCESS_STATE = [
    "  echo '\\n--- Process State ---\\n'",
    "  info program",
    "  info proc",
]
REGISTERS = ["  echo '\\n--- Registers ---\\n'", "  info registers"]
MEMORY_LAYOUT = ["  echo '\\n--- Memory Layout ---\\n'", "  info proc mappings"]
FULL_TRACE = ["  echo '\\n--- Full Stack Trace ---\\n'", "  bt full 50"]
THREADS = [
    "  echo '\\n--- Thread Information ---\\n'",
    "  info threads",
    "  thread apply all bt 10",
]
BRIEF_TRACE = ["  echo '\\n--- Stack Trace ---\\n'", "  bt 50"]
INSTRUCTION = ["  echo '\\n--- Current Instruction ---\\n'", "  x/5i $pc"]
POST_CRASH = ["  info locals"]
#: The address stands under _sifields: $_siginfo.si_addr is a GDB error, which would
#: end the analysis and the script before the core file is written.
SIGNAL_INFO = [
    "  echo '\\n--- Syscall Context ---\\n'",
    "  # Try to show syscall information if available",
    "  if ($_siginfo)",
    '    printf "Signal info: si_signo=%d, si_code=%d, si_addr=%p\\n",'
    " $_siginfo.si_signo, $_siginfo.si_code,"
    " $_siginfo._sifields._sigfault.si_addr",
    "  end",
]
OUTPUT_FORMATS = ["minimal", "standard", "detailed"]


def _analysis_block(lines):
    """Return the analyze_error definition, from its define line to its end."""
    start = lines.index("define analyze_error")
    return lines[start : lines.index("end", start) + 1]


def _block_problems(lines):
    """Return what would keep GDB from reading the script's command blocks.

    define, if, while and commands each open a block that a line 'end' closes;
    the body of a python block is Python, read up to its 'end'. A block left
    open, an 'end' with no block and a define with no command are problems.
    """
    problems = []
    open_blocks = []
    in_python = False
    for number, line in enumerate(lines, 1):
        text = line.strip()
        if in_python:
            in_python = text != "end"
            continue
        if not text or text.startswith("#"):
            continue
        if open_blocks:
            open_blocks[-1][2] += 1
        word = text.split(" ", 1)[0]
        if text == "python":
            in_python = True
        elif word in ("define", "if", "while", "commands"):
            open_blocks.append([word, number, 0])
        elif text == "end":
            if not open_blocks:
                problems.append(f"line {number}: an end with no block")
                continue
            opener, start, body = open_blocks.pop()
            # The end line itself was counted as the body's last line.
            if opener == "define" and body == 1:
                problems.append(f"line {start}: a define with no command")
    problems.extend(
        f"line {start}: {opener} never ends" for opener, start, _ in open_blocks
    )
    return problems


class TestTheOutputFormatChoosesTheAnalysisSections:
    """output_format chooses which built-in sections the error analysis prints.

    minimal prints the stack trace and the signal information, standard adds
    the registers and the current instruction, and detailed also prints the
    process state, the memory map and, with backtrace_full, the threads.
    post_crash_commands run at every level, between the built-in sections and
    the signal information.
    """

    @pytest.mark.parametrize(
        ("output_format", "backtrace_full", "sections"),
        [
            pytest.param(
                "minimal",
                True,
                [ERROR_DETECTED, FULL_TRACE, POST_CRASH, SIGNAL_INFO],
                id="minimal-full",
            ),
            pytest.param(
                "minimal",
                False,
                [ERROR_DETECTED, BRIEF_TRACE, POST_CRASH, SIGNAL_INFO],
                id="minimal-brief",
            ),
            pytest.param(
                "standard",
                True,
                [
                    ERROR_DETECTED,
                    REGISTERS,
                    FULL_TRACE,
                    INSTRUCTION,
                    POST_CRASH,
                    SIGNAL_INFO,
                ],
                id="standard-full",
            ),
            pytest.param(
                "standard",
                False,
                [
                    ERROR_DETECTED,
                    REGISTERS,
                    BRIEF_TRACE,
                    INSTRUCTION,
                    POST_CRASH,
                    SIGNAL_INFO,
                ],
                id="standard-brief",
            ),
            pytest.param(
                "detailed",
                True,
                [
                    ERROR_DETECTED,
                    PROCESS_STATE,
                    REGISTERS,
                    MEMORY_LAYOUT,
                    FULL_TRACE,
                    THREADS,
                    INSTRUCTION,
                    POST_CRASH,
                    SIGNAL_INFO,
                ],
                id="detailed-full",
            ),
            pytest.param(
                "detailed",
                False,
                [
                    ERROR_DETECTED,
                    PROCESS_STATE,
                    REGISTERS,
                    MEMORY_LAYOUT,
                    BRIEF_TRACE,
                    INSTRUCTION,
                    POST_CRASH,
                    SIGNAL_INFO,
                ],
                id="detailed-brief",
            ),
        ],
    )
    def test_the_analysis_holds_the_sections_of_its_level(
        self, tmp_path, output_format, backtrace_full, sections
    ):
        config = GdbConfig(
            output_format=output_format,
            backtrace_full=backtrace_full,
            post_crash_commands=["info locals"],
        )
        _, service = _set_up(tmp_path, config)

        block = _analysis_block(_script_lines(service))

        expected = ["define analyze_error"]
        for section in sections:
            expected.extend(section)
        assert block == expected + ["end"]

    @pytest.mark.parametrize(
        ("output_format", "count"),
        [("minimal", 1), ("standard", 2), ("detailed", 2)],
    )
    def test_the_default_post_crash_commands_print_the_registers_at_every_level(
        self, tmp_path, output_format, count
    ):
        """The level leaves out its own register section, not post_crash_commands'."""
        _, service = _set_up(tmp_path, GdbConfig(output_format=output_format))

        block = _analysis_block(_script_lines(service))

        assert block.count("  info registers") == count

    def test_without_auto_backtrace_the_level_changes_nothing(self, tmp_path):
        scripts = []
        for output_format in OUTPUT_FORMATS:
            config = GdbConfig(auto_backtrace=False, output_format=output_format)
            folder = tmp_path / output_format
            folder.mkdir()
            _, service = _set_up(folder, config)
            scripts.append(_script_lines(service))

        assert scripts[0] == scripts[1] == scripts[2]
        assert "define analyze_error" not in scripts[0]

    @pytest.mark.parametrize("backtrace_full", [True, False])
    @pytest.mark.parametrize("output_format", OUTPUT_FORMATS)
    def test_every_block_of_the_script_is_closed_and_no_define_is_empty(
        self, tmp_path, output_format, backtrace_full
    ):
        config = GdbConfig(output_format=output_format, backtrace_full=backtrace_full)
        _, service = _set_up(tmp_path, config)

        assert _block_problems(_script_lines(service)) == []


SIGTRAP_LINE = "handle SIGTRAP stop print nopass"


def _passed(*signals):
    """Return the 'stop print pass' handle line of each signal, in order."""
    return [f"handle {signal} stop print pass" for signal in signals]


class TestTheStoppingSignalIsPassedOn:
    """A continue after a stop on a stopping signal hands the program the signal.

    The stopping signals are break_on_signals and the built-in list. GDB does
    not pass SIGINT by default: without 'pass' the program would go
    on as if the signal had never come. SIGTRAP is the exception: GDB reports
    each hit of its own breakpoints and catchpoints as a SIGTRAP stop, and
    with 'pass' it would hand the program a SIGTRAP on every resume from one
    of them, which kills a program that does not catch it. GDB's handle
    command changes only the flags it is given, so an entry that reaches
    SIGTRAP by its number or a range sets pass on it: SIGTRAP's line says
    nopass and comes after every handle line the script itself writes; a handle
    line in init_commands, written later, or in post_crash_commands, run later
    inside analyze_error, wins.

    The lines follow the configured entries, then the built-in list, each
    signal once, so two runs of one config write the same script.
    """

    @pytest.mark.parametrize(
        ("break_on_signals", "expected"),
        [
            pytest.param(
                ["SIGSEGV", "SIGINT"],
                _passed("SIGSEGV", "SIGINT", "SIGBUS", "SIGILL", "SIGPIPE", "SIGTERM"),
                id="sigtrap-built-in",
            ),
            pytest.param(
                ["SIGSEGV", "SIGINT", "SIGTRAP"],
                _passed("SIGSEGV", "SIGINT", "SIGBUS", "SIGILL", "SIGPIPE", "SIGTERM"),
                id="sigtrap-configured",
            ),
            pytest.param(
                ["SIGSEGV", "5"],
                _passed("SIGSEGV", "5", "SIGBUS", "SIGILL", "SIGPIPE", "SIGTERM"),
                id="sigtrap-by-number",
            ),
            pytest.param(
                ["1-15"],
                _passed("1-15", "SIGBUS", "SIGILL", "SIGPIPE", "SIGTERM"),
                id="sigtrap-in-a-range",
            ),
            pytest.param(
                ["SIGPIPE", "SIGSEGV", "SIGPIPE"],
                _passed("SIGPIPE", "SIGSEGV", "SIGBUS", "SIGILL", "SIGTERM"),
                id="repeated-entries",
            ),
        ],
    )
    def test_every_stopping_signal_but_sigtrap_is_passed(
        self, tmp_path, break_on_signals, expected
    ):
        config = GdbConfig(break_on_signals=break_on_signals)
        _, service = _set_up(tmp_path, config)

        lines = _script_lines(service)

        # Read in the script's order, not sorted: SIGTRAP's line is the last.
        handled = [line for line in lines if line.startswith("handle ")]
        assert handled == [*expected, SIGTRAP_LINE]


GUARD = "if $_isvoid($_exitcode) && $_isvoid($_exitsignal)"


class TestAStoppedProgramLeavesACoreFile:
    """save_core_dump writes and registers a core file when the program stopped.

    The block after the run writes the core first, so an error in the analysis
    after it cannot skip the core.
    """

    def test_by_default_gdb_writes_the_core_after_the_run(self, tmp_path):
        env, service = _set_up(tmp_path)

        lines = _script_lines(service)

        run = lines.index("run")
        assert lines[run:] == [
            "run",
            GUARD,
            f"generate-core-file {CORE_FILE}",
            "analyze_error",
            "end",
        ]
        assert env.output_files[f"core_dump_{SERVICE}"]["path"] == CORE_FILE

    def test_without_save_core_dump_no_core_is_written_or_registered(self, tmp_path):
        env, service = _set_up(tmp_path, GdbConfig(save_core_dump=False))

        lines = _script_lines(service)

        assert not any("generate-core-file" in line for line in lines)
        run = lines.index("run")
        assert lines[run:] == ["run", GUARD, "analyze_error", "end"]
        assert f"core_dump_{SERVICE}" not in env.output_files
        # CORE_DUMP_FILE follows enable_core_dumps, not save_core_dump.
        assert f"set environment CORE_DUMP_FILE={CORE_FILE}" in lines

    def test_without_enable_core_dumps_no_core_is_written_or_registered(self, tmp_path):
        env, service = _set_up(tmp_path, GdbConfig(enable_core_dumps=False))

        lines = _script_lines(service)

        assert not any("generate-core-file" in line for line in lines)
        run = lines.index("run")
        assert lines[run:] == ["run", GUARD, "analyze_error", "end"]
        assert f"core_dump_{SERVICE}" not in env.output_files
        assert not any("CORE_DUMP_FILE" in line for line in lines)


def _pre_run_text(service):
    """Return the service's pre-run commands joined into one text."""
    return "\n".join(str(command) for command in service.run_cmd["pre_run_cmds"])


def _availability_step(service):
    """Return the pre-run step that checks GDB and sets the core-size limit."""
    [setup] = [
        str(command)
        for command in service.run_cmd["pre_run_cmds"]
        if "# Check GDB availability and setup" in str(command)
    ]
    return setup


SETUP_LOG = f"/app/logs/{SERVICE}_gdb_exec_env_setup.log"


class TestTheCoreLimitFollowsEnableCoreDumps:
    """The setup tries to lift the core-size limit, or sets it to 0 without core dumps.

    Where it cannot lift the hard limit, it lifts the soft one to it.
    The setup never writes the kernel's core pattern, so it needs no sudo.
    """

    def test_by_default_the_setup_lifts_the_limit_once(self, tmp_path):
        _, service = _set_up(tmp_path)

        text = _pre_run_text(service)

        assert text.count("ulimit -c unlimited") == 1
        assert "core_pattern" not in text
        assert "sudo" not in text

    def test_by_default_the_raise_is_the_steps_last_line_and_guarded(self, tmp_path):
        """The raise's failure is caught in the line itself, whoever runs the test."""
        _, service = _set_up(tmp_path)

        assert _availability_step(service).splitlines()[-1] == (
            "ulimit -c unlimited 2>/dev/null"
            f" || {{ echo 'Could not set unlimited core dumps' >> {SETUP_LOG};"
            ' ulimit -Sc "$(ulimit -Hc)"; }'
        )

    @pytest.mark.skipif(
        os.geteuid() == 0,
        reason="root can raise a hard limit, so the raise succeeds",
    )
    @pytest.mark.parametrize("hard_limit", [0, 1000])
    def test_by_default_a_raise_that_fails_lifts_the_soft_limit_to_the_hard_one(
        self, tmp_path, hard_limit
    ):
        """A failed raise is logged, and the step still ends with status 0.

        The command processor makes this step critical, so it must end with
        status 0. Where the hard limit is finite and the shell lacks
        CAP_SYS_RESOURCE the raise fails and changes neither limit: the
        failure goes to the setup log, and the soft limit goes up to the hard
        one.
        """
        _, service = _set_up(tmp_path)
        setup = _availability_step(service)
        logs = tmp_path / "logs"
        logs.mkdir()

        # Without CAP_SYS_RESOURCE no shell can raise a lowered hard limit
        # again, so the step's raise fails. A host whose own hard limit is
        # already lower keeps it, so the limits are compared, not read as
        # hard_limit.
        result = subprocess.run(
            [
                "bash",
                "-c",
                f"ulimit -Sc 0\nulimit -Hc {hard_limit} 2>/dev/null\n"
                "before=$(ulimit -Hc)\n"
                + setup.replace("/app/logs", str(logs))
                + '\necho "status $?"\n'
                'echo "hard $before then $(ulimit -Hc), soft $(ulimit -Sc)"',
            ],
            capture_output=True,
            text=True,
        )

        [status, limits] = result.stdout.splitlines()[-2:]
        assert status == "status 0"
        [before, after, soft] = re.fullmatch(
            r"hard (\d+) then (\d+), soft (\d+)", limits
        ).groups()
        assert after == before
        assert soft == before
        setup_log = logs / SETUP_LOG.rsplit("/", 1)[1]
        assert setup_log.read_text().splitlines()[-1] == (
            "Could not set unlimited core dumps"
        )

    def test_without_core_dumps_the_setup_sets_the_limit_to_0(self, tmp_path):
        _, service = _set_up(tmp_path, GdbConfig(enable_core_dumps=False))

        text = _pre_run_text(service)

        assert "ulimit -c 0" in text
        assert "ulimit -c unlimited" not in text
        assert "core_pattern" not in text
        assert "sudo" not in text

    def test_without_core_dumps_the_soft_and_hard_limits_are_0(self, tmp_path):
        """A plain 'ulimit -c 0' lowers the hard limit as well as the soft one.

        So nothing later in the shell without CAP_SYS_RESOURCE, the service
        among it, can raise the limit again.
        """
        _, service = _set_up(tmp_path, GdbConfig(enable_core_dumps=False))
        setup = _availability_step(service)
        # Checked before bash runs the setup: it must not reach the host's sudo.
        assert "sudo" not in setup
        logs = tmp_path / "logs"
        logs.mkdir()

        result = subprocess.run(
            [
                "bash",
                "-c",
                setup.replace("/app/logs", str(logs)) + "\nulimit -c\nulimit -Hc",
            ],
            check=True,
            capture_output=True,
            text=True,
        )

        assert result.stdout.splitlines()[-2:] == ["0", "0"]


# The breakpoints and catchpoints of a default script, in the order it sets them.
SYSCALL_STOP = "catch syscall socket bind connect listen accept accept4 exit exit_group"
EXCEPTION_STOPS = ["catch throw", "catch catch", "catch rethrow"]
ERROR_STOPS = [
    "break __stack_chk_fail",
    "break abort",
    "break __assert_fail",
    "break malloc_printerr",
]
DEFAULT_STOPS = [
    SYSCALL_STOP,
    *EXCEPTION_STOPS,
    "break __stack_chk_fail",
    "break abort",
    "break _exit",
    "break exit",
    "break __assert_fail",
    "break malloc_printerr",
    "break connect",
    "break bind",
    "break listen",
]
NO_EXCEPTION_STOPS = [stop for stop in DEFAULT_STOPS if stop not in EXCEPTION_STOPS]


def _stop_blocks(lines, user_lines=()):
    """Return (stop, command block) for each break or catch line the script sets.

    A line of user_lines (the configured init_commands) is the user's own stop
    and is left out. Each other stop must be followed directly by 'commands';
    the block is the lines between it and the next 'end'.
    """
    blocks = []
    for index, line in enumerate(lines):
        if not line.startswith(("break ", "catch ")) or line in user_lines:
            continue
        assert lines[index + 1] == "commands", f"{line!r} has no block of its own"
        end = lines.index("end", index + 2)
        blocks.append((line, lines[index + 2 : end]))
    return blocks


class TestEveryStopContinues:
    """Every breakpoint and catchpoint gdb sets has a block that continues.

    So the run goes past the program's first bind, connect or exit and returns
    only when the program ends, stops on a signal, stops at a breakpoint the
    user set in init_commands, or stops at main under run_command 'start'.
    """

    @pytest.mark.parametrize(
        ("config", "stops"),
        [
            pytest.param(GdbConfig(), DEFAULT_STOPS, id="default"),
            pytest.param(
                GdbConfig(break_on_exceptions=False),
                NO_EXCEPTION_STOPS,
                id="no-exceptions",
            ),
            pytest.param(
                GdbConfig(init_commands=["break main"]),
                DEFAULT_STOPS,
                id="init-breakpoint",
            ),
            pytest.param(
                GdbConfig(auto_backtrace=False), DEFAULT_STOPS, id="no-backtrace"
            ),
        ],
    )
    def test_each_stop_has_its_own_block_ending_in_continue(
        self, tmp_path, config, stops
    ):
        _, service = _set_up(tmp_path, config)

        lines = _script_lines(service)
        blocks = _stop_blocks(lines, config.init_commands)

        assert [stop for stop, _ in blocks] == stops
        assert sum(line == "commands" for line in lines) == len(stops)
        for stop, block in blocks:
            assert block[-1] == "  continue", stop
            # Every user command a block calls is defined before the stop.
            for command in block[:-1]:
                assert f"define {command.strip()}" in lines[: lines.index(stop)]

    def test_the_analysis_runs_only_at_the_error_breakpoints(self, tmp_path):
        _, service = _set_up(tmp_path)

        blocks = _stop_blocks(_script_lines(service))

        for stop, block in blocks:
            if stop == SYSCALL_STOP:
                assert block == ["  monitor_syscall", "  continue"]
            elif stop in ERROR_STOPS:
                assert block == ["  analyze_error", "  continue"], stop
            else:
                assert block == ["  continue"], stop

    def test_a_breakpoint_set_by_init_commands_still_stops(self, tmp_path):
        """A user breakpoint where the script sets no stop gets no block.

        An unnumbered 'commands' binds to the last breakpoint set, so none may
        come between the user's breakpoint and the run.
        """
        _, service = _set_up(tmp_path, GdbConfig(init_commands=["break main"]))

        lines = _script_lines(service)

        user_stop = lines.index("break main")
        assert "commands" not in lines[user_stop : lines.index("run")]
        assert lines.index("break listen") < user_stop

    def test_without_auto_backtrace_nothing_calls_the_analysis(self, tmp_path):
        _, service = _set_up(tmp_path, GdbConfig(auto_backtrace=False))

        lines = _script_lines(service)

        assert not any("analyze_error" in line for line in lines)
        assert "define monitor_syscall" in lines
        for stop, block in _stop_blocks(lines):
            if stop != SYSCALL_STOP:
                assert block == ["  continue"], stop


class TestTheSyscallMonitor:
    """gdb logs only the socket lifecycle and exit calls, by their number."""

    def test_the_catchpoint_names_the_lifecycle_calls(self, tmp_path):
        _, service = _set_up(tmp_path)

        lines = _script_lines(service)

        assert SYSCALL_STOP in lines
        assert "catch syscall" not in lines

    @pytest.mark.parametrize(
        ("target_platform", "register"),
        [
            pytest.param(None, "$orig_rax", id="no-platform"),
            pytest.param("linux/amd64", "$orig_rax", id="amd64"),
            pytest.param("linux/arm64", "$x8", id="arm64"),
            pytest.param("linux/arm/v7", "$r7", id="arm32"),
        ],
    )
    def test_the_monitor_prints_the_syscall_number_register(
        self, tmp_path, target_platform, register
    ):
        _, service = _set_up(tmp_path, target_platform=target_platform)

        lines = _script_lines(service)

        [number] = [line for line in lines if 'printf "SYSCALL [' in line]
        assert number.endswith(f"(long){register}")

    @pytest.mark.parametrize(
        "target_platform",
        [
            pytest.param("linux/riscv64", id="riscv64"),
            pytest.param("linux/386", id="i386"),
        ],
    )
    def test_an_unknown_platform_prints_no_register(self, tmp_path, target_platform):
        """A register GDB does not know is an error that would end the script.

        The catchpoint still calls the monitor, and GDB's own stop line names
        the call.
        """
        _, service = _set_up(tmp_path, target_platform=target_platform)

        lines = _script_lines(service)

        start = lines.index("define monitor_syscall")
        body = lines[start + 1 : lines.index("end", start)]
        # Only comment lines: no printf and no register.
        assert body
        assert all(line.startswith("  #") for line in body)
        assert "# Target architecture: unknown" in lines
        [block] = [block for stop, block in _stop_blocks(lines) if stop == SYSCALL_STOP]
        assert block == ["  monitor_syscall", "  continue"]


class TestTheAnalysisWritesIntoTheSessionLog:
    """The error analysis leaves logging on, so later frames reach the log too.

    The post-run extraction takes the stack trace from the session log.
    """

    def test_no_line_turns_logging_off_or_redirects_it(self, tmp_path):
        _, service = _set_up(tmp_path)

        lines = _script_lines(service)

        assert [
            line for line in lines if line.strip().startswith("set logging file")
        ] == [f"set logging file {LOG_FILE}"]
        assert not any("set logging off" in line for line in lines)
        assert not any("set logging redirect" in line for line in lines)
        assert not any("ctime(" in line for line in lines)


DELIVER_LOOP = [
    "deliveries = 0",
    "while deliveries < 1000:",
    '    exit_code = gdb.parse_and_eval("$_exitcode").type.code',
    '    exit_signal = gdb.parse_and_eval("$_exitsignal").type.code',
    "    if exit_code != gdb.TYPE_CODE_VOID or exit_signal != gdb.TYPE_CODE_VOID:",
    "        break",
    "    deliveries += 1",
    '    gdb.execute("continue")',
]
DELIVER_AND_EXIT = [
    "define deliver_and_exit",
    "  python",
    *DELIVER_LOOP,
    "  end",
    "  echo '\\n=== EXECUTION COMPLETED ===\\n'",
    "  info program",
    "  if !$_isvoid($_exitcode)",
    "    quit $_exitcode",
    "  end",
    "  if !$_isvoid($_exitsignal)",
    "    quit 128 + $_exitsignal",
    "  end",
    "  quit",
    "end",
]


class TestGdbExitsWithTheProgramsStatus:
    """gdb exits with the program's exit code, or 128 plus its fatal signal.

    GDB runs deliver_and_exit after the script, also when a GDB error ended the
    script. It continues the program until it exits or is killed. Each
    continue passes the program the signal it stopped on when that signal is
    one of the script's stopping signals (break_on_signals and the built-in
    list), except SIGTRAP, so a SIGSEGV ends gdb with 139, also after an
    earlier stop at main (run_command 'start') or on a SIGPIPE. The loop is
    GDB Python: GDB runs a breakpoint's commands after a Python continue, not
    after a continue inside a user command's while loop, so the breakpoint and
    catchpoint stops past the first are still logged, and analysed at an error
    breakpoint. At most 1000 continues return, each at a stop with no commands
    of its own.
    """

    def test_the_deliver_step_is_a_python_loop_defined_first(self, tmp_path):
        _, service = _set_up(tmp_path)

        lines = _script_lines(service)

        start = lines.index("define deliver_and_exit")
        assert lines[start : start + len(DELIVER_AND_EXIT)] == DELIVER_AND_EXIT
        # Defined before any line that can fail, the logging lines among them:
        # only comments and blank lines come first.
        assert all(not line or line.startswith("#") for line in lines[:start])
        assert start < lines.index(f"set logging file {LOG_FILE}")
        assert "deliver_and_exit" not in lines

    def test_the_deliver_loop_is_python_that_compiles(self, tmp_path):
        """GDB hands the lines between 'python' and 'end' to Python as written.

        An indented first line would be an IndentationError there, which ends
        deliver_and_exit before its exit lines.
        """
        _, service = _set_up(tmp_path)

        lines = _script_lines(service)

        start = lines.index("  python", lines.index("define deliver_and_exit"))
        body = lines[start + 1 : lines.index("  end", start)]
        assert body
        compile("\n".join(body), "deliver_and_exit", "exec")

    def test_the_command_processor_keeps_the_loops_indentation(self, tmp_path):
        """The processed pre-run step still writes the Python lines as they are."""
        _, service = _set_up(tmp_path)

        processed = CommandProcessor().process_commands(
            {"pre_run_cmds": list(service.run_cmd["pre_run_cmds"])}
        )

        block = "\n".join(["  python", *DELIVER_LOOP, "  end"])
        assert any(block in entry["command"] for entry in processed["pre_run_cmds"])

    def test_without_core_or_analysis_no_block_follows_the_run(self, tmp_path):
        config = GdbConfig(save_core_dump=False, auto_backtrace=False)
        _, service = _set_up(tmp_path, config)

        lines = _script_lines(service)

        assert GUARD not in lines
        assert lines[lines.index("run") :] == ["run"]

    def test_gdb_runs_the_deliver_step_after_the_script(self, tmp_path):
        """A GDB error ends only the script, so the deliver step still runs.

        GDB runs its --command file and its -ex commands in their order on the
        command line: deliver_and_exit runs once the script has ended, at its
        last line or at an error in the analysis after the run.
        """
        env, _ = _set_up(tmp_path)

        script = f"/app/logs/{SERVICE}_gdb_script_{TIMESTAMP}.gdb"
        assert env.to_command(script).endswith(
            f" --command={script} -ex deliver_and_exit --args"
        )


def _run_post_run(service, logs):
    """Run the service's post-run commands under bash, with /app/logs in logs."""
    for command in service.run_cmd["post_run_cmds"]:
        subprocess.run(
            ["bash", "-c", str(command).replace("/app/logs", str(logs))],
            check=True,
            capture_output=True,
        )


def _write_session_log(logs):
    """Write the session log a crashed run would leave."""
    logs.mkdir()
    log = logs / f"{SERVICE}_gdb_log_{TIMESTAMP}.log"
    log.write_text("Program received signal SIGSEGV\n#0  main () at server.c:10\n")
    return log


class TestTheSessionLogIsKeptOnlyWhenAsked:
    """save_gdb_log keeps the log as an output; false removes it after the trace."""

    def test_by_default_the_log_is_registered_and_kept(self, tmp_path):
        env, service = _set_up(tmp_path / "out")
        logs = tmp_path / "logs"
        log = _write_session_log(logs)

        assert env.output_files[f"gdb_log_{SERVICE}"]["path"] == LOG_FILE
        assert not any(
            "grep -A 50" in command for command in service.run_cmd["pre_run_cmds"]
        )
        _run_post_run(service, logs)

        assert log.exists()
        assert (
            "#0  main () at server.c:10"
            in (logs / f"{SERVICE}_stack_trace_{TIMESTAMP}.trace").read_text()
        )

    def test_without_save_gdb_log_the_log_goes_after_the_trace(self, tmp_path):
        env, service = _set_up(tmp_path / "out", GdbConfig(save_gdb_log=False))
        logs = tmp_path / "logs"
        log = _write_session_log(logs)

        assert f"gdb_log_{SERVICE}" not in env.output_files
        assert f"set logging file {LOG_FILE}" in _script_lines(service)
        post_run = [str(command) for command in service.run_cmd["post_run_cmds"]]
        assert len(post_run) == 2
        assert "grep -A 50" in post_run[0]
        assert f"rm -f {LOG_FILE}" in post_run[1]
        _run_post_run(service, logs)

        assert not log.exists()
        assert (
            "#0  main () at server.c:10"
            in (logs / f"{SERVICE}_stack_trace_{TIMESTAMP}.trace").read_text()
        )

    def test_without_a_backtrace_an_unkept_log_still_goes(self, tmp_path):
        config = GdbConfig(save_gdb_log=False, auto_backtrace=False)
        env, service = _set_up(tmp_path / "out", config)
        logs = tmp_path / "logs"
        log = _write_session_log(logs)

        post_run = [str(command) for command in service.run_cmd["post_run_cmds"]]
        assert len(post_run) == 1
        assert f"rm -f {LOG_FILE}" in post_run[0]
        _run_post_run(service, logs)

        assert not log.exists()
        assert not (logs / f"{SERVICE}_stack_trace_{TIMESTAMP}.trace").exists()


class TestTheTraceIsWrittenAfresh:
    """The post-run extraction replaces whatever the trace file held."""

    def test_the_extracted_frames_replace_an_earlier_trace(self, tmp_path):
        _, service = _set_up(tmp_path / "out")
        logs = tmp_path / "logs"
        _write_session_log(logs)
        trace = logs / f"{SERVICE}_stack_trace_{TIMESTAMP}.trace"
        trace.write_text("earlier text\n")

        _run_post_run(service, logs)

        assert trace.read_text() == "#0  main () at server.c:10\n"

    def test_with_no_frame_in_the_log_the_trace_says_so(self, tmp_path):
        _, service = _set_up(tmp_path / "out")
        logs = tmp_path / "logs"
        logs.mkdir()
        (logs / f"{SERVICE}_gdb_log_{TIMESTAMP}.log").write_text("no frames here\n")
        trace = logs / f"{SERVICE}_stack_trace_{TIMESTAMP}.trace"
        trace.write_text("earlier text\n")

        _run_post_run(service, logs)

        assert trace.read_text() == "No stack trace found\n"


NO_TRACE = "No stack trace found"
NO_SIGNAL = "; by then gdb had recorded no crash signal"
BY_PANTHER = f"{NO_TRACE}: PANTHER stopped the program"
BY_RUN_TIMEOUT = f"{NO_TRACE}: the run timeout ended the program"
BY_GDB_LIMIT = f"{NO_TRACE}: gdb's time limit (execution_timeout) ended the program"
STARTS = "Current working directory: /app"
ASKED = "PANTHER's stop request: passed on to the command"
ENDED = "PANTHER's stop request: the command ended with status "
STOPPED = f"{ENDED}124"
TIMED_OUT = "WARNING: Command timed out after 30"
INNER = (
    "WARNING: Command ended with status 124 after {} s, before the run timeout"
    " (600): an inner timeout or a SIGKILL"
)
SIGSEGV = 'Thread 2 "net" received signal SIGSEGV, Segmentation fault.\n'
ANALYSIS = "'\n=== ERROR DETECTED ===\n'"


class TestAMissingTraceSaysWhoEndedTheProgram:
    """A stop and a time limit end gdb itself, which then leaves no frame."""

    @pytest.mark.parametrize(
        ("started", "session", "said"),
        [
            ([ASKED, STOPPED], "", BY_PANTHER + NO_SIGNAL),
            ([TIMED_OUT], "", BY_RUN_TIMEOUT + NO_SIGNAL),
            ([INNER.format(300)], "", BY_GDB_LIMIT + NO_SIGNAL),
            ([INNER.format(299)], "", NO_TRACE),
            (["All commands executed successfully."], "", NO_TRACE),
            ([], "", NO_TRACE),
            # A signal without a stop is no news of who ended the program
            ([], SIGSEGV, NO_TRACE),
            (
                [STOPPED],
                SIGSEGV,
                f"{BY_PANTHER}; by then gdb had recorded SIGSEGV, but no stack trace",
            ),
            (
                [TIMED_OUT],
                SIGSEGV,
                f"{BY_RUN_TIMEOUT}; by then gdb had recorded SIGSEGV,"
                " but no stack trace",
            ),
            (
                [STOPPED],
                "Program received signal SIG34, Real-time event 34.\n",
                f"{BY_PANTHER}; by then gdb had recorded SIG34, but no stack trace",
            ),
            # The stop itself can send the program a SIGTERM
            (
                [STOPPED],
                f"{SIGSEGV}Program received signal SIGTERM, Terminated.\n",
                f"{BY_PANTHER}; by then gdb had recorded SIGSEGV, but no stack trace",
            ),
            (
                [STOPPED],
                "Program received signal SIGTERM, Terminated.\n",
                BY_PANTHER + NO_SIGNAL,
            ),
            (
                [STOPPED],
                f"Program received signal SIGTERM, Terminated.\n{ANALYSIS}",
                BY_PANTHER + NO_SIGNAL,
            ),
            (
                [STOPPED],
                SIGSEGV + ANALYSIS,
                f"{BY_PANTHER}; by then gdb had recorded SIGSEGV, but no stack trace",
            ),
            (
                [STOPPED],
                f"Program received signal SIGPIPE, Broken pipe.\n{SIGSEGV}",
                f"{BY_PANTHER}; by then gdb had recorded SIGSEGV, but no stack trace",
            ),
            (
                [STOPPED],
                f"$1 = \x00\xff\n{SIGSEGV}",
                f"{BY_PANTHER}; by then gdb had recorded SIGSEGV, but no stack trace",
            ),
            # An abort is analysed at a breakpoint, before any signal
            (
                [STOPPED],
                ANALYSIS,
                f"{BY_PANTHER}; by then gdb had begun to analyse an error,"
                " but had written no stack trace",
            ),
            # It ended by itself while PANTHER asked
            ([ASKED, f"{ENDED}0"], "", NO_TRACE),
            ([ASKED, f"{ENDED}139"], SIGSEGV, NO_TRACE),
            # Only the last start of a restarted container counts
            ([STOPPED, STARTS], "", NO_TRACE),
            ([STOPPED, STARTS, TIMED_OUT], "", BY_RUN_TIMEOUT + NO_SIGNAL),
            # A command that only holds the words is no such line
            ([f"Running command: echo {STOPPED}"], "", NO_TRACE),
        ],
        ids=[
            "panther",
            "run-timeout",
            "gdb-limit",
            "a-124-before-gdb-limit",
            "its-own-end",
            "nothing-logged",
            "a-signal-and-no-stop",
            "panther-after-a-signal",
            "run-timeout-after-a-signal",
            "a-real-time-signal",
            "a-signal-before-the-stops-own",
            "the-stops-own-signal",
            "the-analysis-of-the-stops-own-signal",
            "a-signal-and-its-analysis",
            "the-last-of-two-signals",
            "a-signal-beside-binary-bytes",
            "panther-in-the-analysis",
            "its-own-end-at-the-request",
            "a-crash-at-the-request",
            "an-earlier-start",
            "the-last-start",
            "words-in-a-command",
        ],
    )
    def test_the_file_names_the_end(self, tmp_path, started, session, said):
        """The sentence follows the start script's log and gdb's log."""
        _, service = _set_up(tmp_path / "out")

        assert self.trace(tmp_path, service, started, session) == f"{said}\n"

    @pytest.mark.parametrize("before", ["", "$1 = \x00\xff\n"], ids=["text", "binary"])
    def test_a_trace_stays_as_it_is(self, tmp_path, before):
        """Frames that gdb wrote before the stop are the trace."""
        _, service = _set_up(tmp_path / "out")
        frames = "#0  work () at server.c:10\n#1  main () at server.c:20\n"
        session = before + SIGSEGV + frames

        assert self.trace(tmp_path, service, [STOPPED], session) == frames

    def test_bytes_in_the_start_scripts_log_hide_nothing(self, tmp_path):
        """A NUL byte does not make grep skip that log."""
        _, service = _set_up(tmp_path / "out")

        said = self.trace(tmp_path, service, ["\x00", STOPPED], "")

        assert said == f"{BY_PANTHER}{NO_SIGNAL}\n"

    def test_the_command_builder_finds_no_fault_with_the_step(
        self, tmp_path, capsys, caplog
    ):
        """It reports a command with many semicolons as a syntax error."""
        # The handler stands on the builder's logger, so a logger above it that
        # does not propagate hides nothing
        builder_log = logging.getLogger(service_builder.__name__)
        caplog.set_level(logging.WARNING, logger=builder_log.name)
        builder_log.addHandler(caplog.handler)
        try:
            _set_up(tmp_path / "out")
        finally:
            builder_log.removeHandler(caplog.handler)

        shown = capsys.readouterr()
        complaints = [
            record.getMessage()
            for record in caplog.records
            if record.name == builder_log.name
        ]
        assert "SHELL SYNTAX ERROR" not in shown.out + shown.err
        assert complaints == []

    def test_without_a_limit_gdb_is_not_named(self, tmp_path):
        """With execution_timeout 0 an early 124 has another cause."""
        _, service = _set_up(tmp_path / "out", GdbConfig(execution_timeout=0))

        said = self.trace(tmp_path, service, [INNER.format(301)], "")

        assert said == f"{NO_TRACE}\n"

    def test_without_a_start_scripts_log_the_file_says_only_no_trace(self, tmp_path):
        """A start script that keeps no such log changes nothing."""
        _, service = _set_up(tmp_path / "out")

        assert self.trace(tmp_path, service, None, SIGSEGV) == f"{NO_TRACE}\n"

    @staticmethod
    def trace(tmp_path, service, started, session):
        """Return the trace file that the two logs give."""
        logs = tmp_path / "logs"
        logs.mkdir()
        (logs / f"{SERVICE}_gdb_log_{TIMESTAMP}.log").write_bytes(
            session.encode("latin-1")
        )
        if started is not None:
            (logs / f"{SERVICE}_entrypoint.log").write_text(
                "".join(
                    f"[2026-01-02 03:04:05] {line}\n" for line in [STARTS, *started]
                )
            )
        _run_post_run(service, logs)
        return (logs / f"{SERVICE}_stack_trace_{TIMESTAMP}.trace").read_text()


# Each value holds 'function ' or '() {' somewhere other than the start of a
# command's first line: (settings, text the pre-run commands then hold).
VALUES_THAT_READ_LIKE_A_SHELL_FUNCTION = [
    pytest.param(
        {"debug_env_vars": {"F": "my function call"}},
        "F=my function call",
        id="debug_env_vars-words",
    ),
    pytest.param(
        {"debug_env_vars": {"F": "x() { :; }"}},
        "F=x() { :; }",
        id="debug_env_vars-definition",
    ),
    pytest.param(
        {"init_commands": ["skip function foo"]},
        "skip function foo",
        id="init_commands",
    ),
    pytest.param(
        {"post_crash_commands": ["echo function x"]},
        "echo function x",
        id="post_crash_commands",
    ),
    pytest.param(
        {"enable_asan": True, "asan_options": ["x=function y"]},
        "ASAN_OPTIONS=x=function y",
        id="asan_options",
    ),
    pytest.param(
        {"run_command": "run function x"},
        "run function x",
        id="run_command",
    ),
    pytest.param(
        {"break_on_signals": ["SIGSEGV", "function x"]},
        "function x",
        id="break_on_signals",
    ),
    pytest.param(
        {"gdb_binary": "/opt/function x/gdb"},
        "/opt/function x/gdb",
        id="gdb_binary",
    ),
]


class TestAValueThatReadsLikeAShellFunctionKeepsThePostRunSteps:
    """Only a command's first line can open a shell function.

    A value holding 'function ' or '() {' inside the script or the availability
    check leaves the stack trace extraction and the log removal in post-run,
    where they run after gdb, and makes no pre-run step a function definition.
    """

    @pytest.mark.parametrize(
        ("settings", "text"), VALUES_THAT_READ_LIKE_A_SHELL_FUNCTION
    )
    def test_the_trace_steps_stay_in_post_run(self, tmp_path, settings, text):
        _, default = _set_up(tmp_path / "default", GdbConfig(save_gdb_log=False))
        EventManager.reset_instance()
        _, service = _set_up(
            tmp_path / "out", GdbConfig(save_gdb_log=False, **settings)
        )

        pre_run = [str(command) for command in service.run_cmd["pre_run_cmds"]]
        post_run = [str(command) for command in service.run_cmd["post_run_cmds"]]
        assert any(text in command for command in pre_run)
        assert len(post_run) == 2
        assert "grep -A 50" in post_run[0]
        assert f"rm -f {LOG_FILE}" in post_run[1]
        assert not any(
            "grep -A 50" in command or f"rm -f {LOG_FILE}" in command
            for command in pre_run
        )
        assert len(pre_run) == len(default.run_cmd["pre_run_cmds"])

    @pytest.mark.parametrize(
        ("settings", "text"), VALUES_THAT_READ_LIKE_A_SHELL_FUNCTION
    )
    def test_no_pre_run_step_is_a_function_definition(self, tmp_path, settings, text):
        """The processed pre-run steps are the default's, none a definition.

        Every case asserts that processing leaves as many pre-run steps as a
        default set-up gives. A value that merges the later steps into the
        script write leaves fewer, so every case fails on such a merge,
        including the values that hold 'function ' but no '() {' and so never
        set the function flag. Processing the default's set-up pre-run steps
        again must keep their number too, so a merge in this processing that
        also merges the default's own steps cannot hide behind the comparison.
        A merge during set-up moves the trace steps out of post-run, which the
        test above checks.
        """
        _, default = _set_up(tmp_path / "default", GdbConfig(save_gdb_log=False))
        EventManager.reset_instance()
        _, service = _set_up(
            tmp_path / "out", GdbConfig(save_gdb_log=False, **settings)
        )

        processed = CommandProcessor().process_commands(
            {"pre_run_cmds": list(service.run_cmd["pre_run_cmds"])}
        )
        processed_default = CommandProcessor().process_commands(
            {"pre_run_cmds": list(default.run_cmd["pre_run_cmds"])}
        )

        assert any(text in entry["command"] for entry in processed["pre_run_cmds"])
        assert len(processed_default["pre_run_cmds"]) == len(
            default.run_cmd["pre_run_cmds"]
        )
        assert len(processed["pre_run_cmds"]) == len(processed_default["pre_run_cmds"])
        assert not any(
            entry["metadata"]["is_function_definition"]
            for entry in processed["pre_run_cmds"]
        )


SERVICES = {
    "server": {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
        "ports": ["4443:4443"],
    },
    "client": {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {
            "name": "quic",
            "version": "rfc9000",
            "role": "client",
            "target": "server",
        },
    },
}

LINE_BREAKS = [
    pytest.param({"BAD\nNAME": "1"}, "BAD\nNAME", id="newline-in-name"),
    pytest.param({"BAD\rNAME": "1"}, "BAD\rNAME", id="return-in-name"),
    pytest.param({"MY_VAR": "a\nshell echo x"}, "MY_VAR", id="newline-in-value"),
    pytest.param({"MY_VAR": "a\rb"}, "MY_VAR", id="return-in-value"),
]


def _refusal(name, reason="a name or value may not contain"):
    """Match the refusal's message naming the variable, not only the input's repr."""
    return "debug_env_vars " + re.escape(repr(name)) + ": " + re.escape(reason)


def _load_the_gdb_entry(tmp_path, monkeypatch, settings):
    """Load an experiment file whose one test has one gdb entry with the settings."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    test = {
        "name": "t1",
        "network_environment": {"type": "docker_compose"},
        "execution_environment": [{"type": "gdb", **settings}],
        "services": SERVICES,
        "steps": {"wait": 5},
    }
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump({"tests": [test]}))
    _, experiment = ConfigurationManager().load_full_config(str(path))
    [entry] = experiment.tests[0].execution_environment
    return entry


class TestALineBreakInADebugVariableIsRefused:
    """A debug_env_vars name or value with a newline or return fails at load."""

    @pytest.mark.parametrize("variables, name", LINE_BREAKS)
    def test_gdb_config_refuses_it(self, variables, name):
        with pytest.raises(ValidationError, match=_refusal(name)):
            GdbConfig(debug_env_vars=variables)

    @pytest.mark.parametrize("variables, name", LINE_BREAKS)
    def test_the_experiment_load_refuses_it(
        self, tmp_path, monkeypatch, variables, name
    ):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        test = {
            "name": "t1",
            "network_environment": {"type": "docker_compose"},
            "execution_environment": [{"type": "gdb", "debug_env_vars": variables}],
            "services": SERVICES,
            "steps": {"wait": 5},
        }
        path = tmp_path / "experiment.yaml"
        path.write_text(yaml.safe_dump({"tests": [test]}))

        with pytest.raises(ValidationError, match=_refusal(name)):
            ConfigurationManager().load_full_config(str(path))

    def test_one_line_values_of_any_type_still_load(self):
        config = GdbConfig(debug_env_vars={"MY_VAR": "a b c", "DEPTH": 3})

        assert config.debug_env_vars == {"MY_VAR": "a b c", "DEPTH": 3}


NOT_A_STRING = "a name must be a string, and this is the name as YAML reads it"
NO_NAME = "a name may not be empty or only white space"
BAD_NAMES = [
    pytest.param(42, NOT_A_STRING, id="integer"),
    pytest.param(1.5, NOT_A_STRING, id="float"),
    pytest.param(True, NOT_A_STRING, id="true"),
    pytest.param(False, NOT_A_STRING, id="false"),
    pytest.param(None, NOT_A_STRING, id="null"),
    pytest.param("", NO_NAME, id="empty"),
    pytest.param("\t", NO_NAME, id="tab-only"),
    pytest.param(" \t ", NO_NAME, id="white-space-only"),
    pytest.param("A B", "a name may not contain a space or '='", id="space"),
    pytest.param("A ", "a name may not contain a space or '='", id="space-at-end"),
    pytest.param("A=B", "a name may not contain a space or '='", id="equals"),
]


class TestADebugVariableNameGdbCannotSetIsRefused:
    """A debug_env_vars name that is no string, empty, or split by GDB fails at load.

    GDB's 'set environment' ends the name at the first space or '='; an empty
    name, or one of white space only, is an error, which ends the script before
    it starts the program.
    """

    @pytest.mark.parametrize("name, reason", BAD_NAMES)
    def test_gdb_config_refuses_it(self, name, reason):
        with pytest.raises(ValidationError, match=_refusal(name, reason)):
            GdbConfig(debug_env_vars={"FINE": "1", name: "x"})

    @pytest.mark.parametrize("name, reason", BAD_NAMES)
    def test_the_experiment_load_refuses_it(self, tmp_path, monkeypatch, name, reason):
        settings = {"debug_env_vars": {"FINE": "1", name: "x"}}

        with pytest.raises(ValidationError, match=_refusal(name, reason)):
            _load_the_gdb_entry(tmp_path, monkeypatch, settings)

    def test_a_quoted_name_that_reads_as_a_number_or_a_boolean_loads(
        self, tmp_path, monkeypatch
    ):
        variables = {"42": "x", "ON": "1", "true": "2"}

        entry = _load_the_gdb_entry(
            tmp_path, monkeypatch, {"debug_env_vars": variables}
        )

        assert entry.debug_env_vars == variables


ASAN_LINE_BREAKS = [
    pytest.param(["a=1", "b=2\nshell echo x"], "b=2\nshell echo x", id="newline"),
    pytest.param(["a=1\rb=2"], "a=1\rb=2", id="return"),
    pytest.param(["a=1", "b=2\nEOF"], "b=2\nEOF", id="heredoc-end"),
]


class TestALineBreakInAnAsanOptionIsRefused:
    """An asan_options entry with a newline or return fails at load.

    The entries are joined into one 'set environment ASAN_OPTIONS=...' line of the
    script, which a shell here-document writes.
    """

    @pytest.mark.parametrize("options, entry", ASAN_LINE_BREAKS)
    def test_gdb_config_refuses_it(self, options, entry):
        with pytest.raises(
            ValidationError, match=r"asan_options.*" + re.escape(repr(entry))
        ):
            GdbConfig(asan_options=options)

    @pytest.mark.parametrize("options, entry", ASAN_LINE_BREAKS)
    def test_the_experiment_load_refuses_it(
        self, tmp_path, monkeypatch, options, entry
    ):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        test = {
            "name": "t1",
            "network_environment": {"type": "docker_compose"},
            "execution_environment": [
                {"type": "gdb", "enable_asan": True, "asan_options": options}
            ],
            "services": SERVICES,
            "steps": {"wait": 5},
        }
        path = tmp_path / "experiment.yaml"
        path.write_text(yaml.safe_dump({"tests": [test]}))

        with pytest.raises(
            ValidationError, match=r"asan_options.*" + re.escape(repr(entry))
        ):
            ConfigurationManager().load_full_config(str(path))

    def test_one_line_options_still_load(self):
        config = GdbConfig(asan_options=["detect_leaks=1", "halt_on_error=0"])

        assert config.asan_options == ["detect_leaks=1", "halt_on_error=0"]


COMMAND_LISTS = ["break_on_signals", "init_commands", "post_crash_commands"]
ENTRY_LINE_BREAKS = [
    pytest.param("SIGSEGV\nEOF\necho INJECTED", id="heredoc-end"),
    pytest.param("SIGSEGV\n", id="newline-at-end"),
    pytest.param("SIGSEGV\rx", id="return"),
]


class TestALineBreakInACommandIsRefused:
    """A signal name or GDB command with a newline or return fails at load.

    Each is one line of the script, which a shell here-document writes: a line
    that reads EOF would end the document, and the shell would run the rest.
    """

    @pytest.mark.parametrize("entry", ENTRY_LINE_BREAKS)
    @pytest.mark.parametrize("field", COMMAND_LISTS)
    def test_gdb_config_refuses_a_list_entry(self, field, entry):
        with pytest.raises(
            ValidationError,
            match=f"{field} entry {re.escape(repr(entry))}: an entry may not contain",
        ):
            GdbConfig(**{field: ["SIGABRT", entry]})

    @pytest.mark.parametrize("entry", ENTRY_LINE_BREAKS)
    def test_gdb_config_refuses_a_run_command(self, entry):
        with pytest.raises(
            ValidationError,
            match=f"run_command {re.escape(repr(entry))}: the command may not contain",
        ):
            GdbConfig(run_command=entry)

    @pytest.mark.parametrize("field", [*COMMAND_LISTS, "run_command"])
    def test_the_experiment_load_refuses_it(self, tmp_path, monkeypatch, field):
        value = "run\nEOF\necho INJECTED"
        settings = {field: value if field == "run_command" else [value]}

        with pytest.raises(ValidationError, match=f"{field} .*may not contain"):
            _load_the_gdb_entry(tmp_path, monkeypatch, settings)

    @pytest.mark.parametrize(
        "settings, value",
        [
            pytest.param(
                {"init_commands": ["set height 0", "EOF", "echo INJECTED"]},
                "init_commands entry 'EOF'",
                id="init_commands",
            ),
            pytest.param({"run_command": "EOF"}, "run_command 'EOF'", id="run_command"),
        ],
    )
    def test_the_line_that_ends_the_here_document_is_refused(
        self, tmp_path, monkeypatch, settings, value
    ):
        """Both fields' values are whole lines of the script."""
        reason = f"{value}: this line would end the script"
        with pytest.raises(ValidationError, match=reason):
            GdbConfig(**settings)
        with pytest.raises(ValidationError, match=reason):
            _load_the_gdb_entry(tmp_path, monkeypatch, settings)

    @pytest.mark.parametrize(
        "settings",
        [
            pytest.param({"init_commands": ["EOF "]}, id="space-after"),
            pytest.param({"init_commands": [" EOF"]}, id="space-before"),
            pytest.param({"init_commands": ["echo EOF"]}, id="inside-a-line"),
            pytest.param({"run_command": "run EOF"}, id="in-the-run-command"),
            pytest.param({"post_crash_commands": ["EOF"]}, id="post_crash_commands"),
            pytest.param({"break_on_signals": ["EOF"]}, id="break_on_signals"),
        ],
    )
    def test_another_line_with_that_word_leaves_the_script_whole(
        self, tmp_path, settings
    ):
        _, service = _set_up(tmp_path, GdbConfig(**settings))

        [write] = [
            command["command"]
            for command in CommandProcessor().process_commands(
                {"pre_run_cmds": list(service.run_cmd["pre_run_cmds"])}
            )["pre_run_cmds"]
            if command["command"].startswith("cat > ")
        ]
        lines = write.rstrip("\n").split("\n")
        assert [number for number, line in enumerate(lines, 1) if line == "EOF"] == [
            len(lines)
        ]

    def test_a_block_loads_as_one_entry_for_each_line(self, tmp_path):
        block = ["break main", "commands", "  silent", "  python", "print(1)", "end"]
        config = GdbConfig(init_commands=[*block, "end"])

        _, service = _set_up(tmp_path, config)

        assert "\n".join([*block, "end"]) in "\n".join(_script_lines(service))


class TestANegativeOrBooleanExecutionTimeoutIsRefused:
    """execution_timeout is 0 (no timeout) or a positive number of seconds.

    The sign and the type are checked before the integer conversion, so a
    boolean gets this field's own message rather than the conversion's.
    """

    @pytest.mark.parametrize(
        "timeout",
        [
            pytest.param(-1, id="negative"),
            pytest.param("-0.5", id="negative-decimal-string"),
            pytest.param(True, id="boolean"),
        ],
    )
    def test_gdb_config_refuses_it(self, timeout):
        with pytest.raises(
            ValidationError,
            match=re.escape(
                f"execution_timeout must be a non-negative integer, not {timeout!r}"
            ),
        ):
            GdbConfig(execution_timeout=timeout)

    @pytest.mark.parametrize("timeout", [0, 300])
    def test_zero_and_a_positive_timeout_still_load(self, timeout):
        assert GdbConfig(execution_timeout=timeout).execution_timeout == timeout

    @pytest.mark.parametrize(
        ("timeout", "refusal"),
        [
            pytest.param("0.5", "with fractional part", id="fractional"),
            pytest.param("1.5e400", "is out of range", id="too-large-for-a-float"),
        ],
    )
    def test_gdb_config_refuses_a_decimal_string_that_is_not_a_whole_number(
        self, timeout, refusal
    ):
        # Truncated, '0.5' would be 0, and gdb would run with no timeout.
        with pytest.raises(ValidationError, match=refusal):
            GdbConfig(execution_timeout=timeout)

    @pytest.mark.parametrize(
        "timeout",
        [
            pytest.param("-1_0", id="underscore"),
            pytest.param("-\u0661\u0660", id="arabic-indic-digits"),
        ],
    )
    def test_a_negative_spelling_the_conversion_refuses_gets_its_refusal(self, timeout):
        # float() reads both as -10, but the integer conversion reads only
        # ASCII digits without an underscore, so the refusal names the
        # spelling, as it does for '1_0'.
        with pytest.raises(
            ValidationError,
            match=re.escape(
                f"Invalid integer value '{timeout}' for field 'execution_timeout'"
            ),
        ):
            GdbConfig(execution_timeout=timeout)

    def test_a_negative_number_between_no_break_spaces_gets_the_sign_message(self):
        # The surrounding whitespace, of any script, is dropped before the
        # spelling is read, as the integer conversion drops it. Read as a
        # spelling, '-0.5' would get the conversion's fractional-part refusal.
        timeout = "\u00a0-0.5\u00a0"

        with pytest.raises(
            ValidationError,
            match=re.escape(
                f"execution_timeout must be a non-negative integer, not {timeout!r}"
            ),
        ):
            GdbConfig(execution_timeout=timeout)

    def test_the_schema_gives_the_timeout_a_minimum_of_zero(self):
        schema = GdbConfig.model_json_schema()

        assert schema["properties"]["execution_timeout"]["minimum"] == 0
