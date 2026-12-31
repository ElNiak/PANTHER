"""gperf_heap's post-run steps and wrapper follow its report and filter settings.

Each step is rendered by the real command builder and run under host bash, in
a shell of its own, with a stand-in google-pprof that records its arguments.
"""

import os
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

from panther.config.core.models import ProtocolRole
from panther.config.core.models.environment import ExecutionEnvironmentConfig
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.execution_environment.gperf_heap.config_schema import (
    GperfHeapConfig,
)
from panther.plugins.environments.execution_environment.gperf_heap.gperf_heap import (
    GperfHeapEnvironment,
)

PROFILE_PREFIX = "/app/logs/server_heap_profile_ts1.prof"
TEXT_REPORT_FILE = "/app/logs/server_heap_text_report_ts1.txt"
PDF_FILE = "/app/logs/server_heap_profile_pdf_ts1.pdf"
ANALYSIS = "GPerf heap analysis"
TEXT_REPORT = "GPerf heap text report"
PDF = "GPerf heap PDF"

#: The program each dump names, with a space, followed by the dump's number.
PROGRAM = "/opt/my server/bin/picoquic demo"

#: A dump's memory map: the program's executable mapping, then a library's.
MAP = """
MAPPED_LIBRARIES:
55d0c0a00000-55d0c0a01000 r--p 00000000 08:01 1234                       {program}
55d0c0a01000-55d0c0a02000 r-xp 00001000 08:01 1234                       {program}
7f1200000000-7f1200178000 r-xp 00022000 08:01 99      /usr/lib/libc-2.31.so
"""

#: A google-pprof that records each call's arguments, one per line after a
#: '==' line, and prints a 30-line report.
STAND_IN = """#!/bin/sh
echo "==" >> "{calls}"
printf "<%s>\\n" "$@" >> "{calls}"
i=1
while [ $i -le 30 ]; do
    echo "report line $i"
    i=$((i + 1))
done
"""

#: The options and filters the filter tests set, and the pprof words they give.
FILTERS = {
    "exclude_functions": ["a b", "c|d"],
    "include_only_functions": ["g"],
    "pprof_options": ["--nodecount=50", "--inuse_space"],
}
FILTER_WORDS = [
    "--nodecount=50",
    "--inuse_space",
    "--ignore",
    "a b|c|d",
    "--focus",
    "g",
]


def _set_up(tmp_path, **fields):
    """Set gperf_heap up for one service with the real command builder.

    Returns:
        The service, the environment, and each output registration as a
        (type, path) pair, in order.
    """
    service = SimpleNamespace(
        service_name="server",
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
    )
    env = GperfHeapEnvironment(
        GperfHeapConfig(**fields),
        str(tmp_path),
        "execution_environment",
        "gperf_heap",
        EventManager(),
    )
    registrations = []
    register = env.register_output_file

    def recorder(output_type, file_path, *args, **kwargs):
        registrations.append((output_type, file_path))
        return register(output_type, file_path, *args, **kwargs)

    env.register_output_file = recorder
    env.setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp="ts1",
        plugin_manager=MagicMock(),
    )
    return service, env, registrations


def _steps(service):
    """Map each post-run step's description to the step's text, in order."""
    steps = {}
    for step in service.run_cmd["post_run_cmds"]:
        header = step.splitlines()[0]
        assert header.startswith("# ") and header.endswith(" for server"), header
        steps[header[len("# ") : -len(" for server")]] = step
    return steps


def _registered(registrations, output_type):
    return [path for kind, path in registrations if kind == output_type]


def _dumps_and_pprof(tmp_path):
    """Write two numbered dumps and the stand-in google-pprof.

    Returns:
        The latest dump's path.
    """
    logs = tmp_path / "logs"
    logs.mkdir()
    tools = tmp_path / "tools"
    tools.mkdir()
    pprof = tools / "google-pprof"
    pprof.write_text(STAND_IN.format(calls=tmp_path / "calls.txt"))
    pprof.chmod(0o755)
    for number in ("0001", "0002"):
        (logs / f"server_heap_profile_ts1.prof.{number}.heap").write_text(
            "heap profile: 1: 8 [1: 8] @ heapprofile\n"
            + MAP.format(program=f"{PROGRAM} {number}")
        )
    return logs / "server_heap_profile_ts1.prof.0002.heap"


def _run(tmp_path, step):
    """Run one step in a shell of its own, on the scratch logs directory."""
    subprocess.run(
        ["bash", "-c", step.replace("/app/logs", str(tmp_path / "logs"))],
        check=True,
        capture_output=True,
        env={**os.environ, "PATH": f"{tmp_path / 'tools'}:{os.environ['PATH']}"},
    )


def _calls(tmp_path):
    """Return each stand-in call's arguments, in call order."""
    text = (tmp_path / "calls.txt").read_text()
    return [
        [line[1:-1] for line in call.splitlines()] for call in text.split("==\n")[1:]
    ]


class TestTheDefaultRunRendersTheLatestDumpToAPdf:
    """generate_pdf, on by default, adds a PDF step and registers its output."""

    def test_the_pdf_is_registered_once_and_rendered_from_the_latest_dump(
        self, tmp_path
    ):
        service, env, registrations = _set_up(tmp_path)

        assert _registered(registrations, "heap_profile_pdf") == [PDF_FILE]
        assert env.output_files["heap_profile_pdf_server"]["path"] == PDF_FILE
        steps = _steps(service)
        assert list(steps) == [ANALYSIS, PDF]
        assert f'if [ -f "{PROFILE_PREFIX}.0001.heap" ]; then' in steps[PDF]

        latest = _dumps_and_pprof(tmp_path)
        _run(tmp_path, steps[PDF])

        assert _calls(tmp_path) == [["--pdf", f"{PROGRAM} 0002", str(latest)]]
        pdf = tmp_path / "logs" / "server_heap_profile_pdf_ts1.pdf"
        assert pdf.read_text().splitlines()[-1] == "report line 30"

    def test_generate_pdf_false_adds_no_pdf_step_and_no_output(self, tmp_path):
        service, env, registrations = _set_up(tmp_path, generate_pdf=False)

        assert list(_steps(service)) == [ANALYSIS]
        assert _registered(registrations, "heap_profile_pdf") == []


class TestGenerateTextReportWritesTheWholeReport:
    """generate_text_report adds a step that keeps every line of pprof's report."""

    def test_the_text_report_is_registered_once_and_holds_every_line(self, tmp_path):
        service, env, registrations = _set_up(
            tmp_path, generate_text_report=True, generate_pdf=False
        )

        assert _registered(registrations, "heap_text_report") == [TEXT_REPORT_FILE]
        steps = _steps(service)
        assert list(steps) == [ANALYSIS, TEXT_REPORT]

        latest = _dumps_and_pprof(tmp_path)
        _run(tmp_path, steps[TEXT_REPORT])

        assert _calls(tmp_path) == [
            ["--text", "--lines", f"{PROGRAM} 0002", str(latest)]
        ]
        report = tmp_path / "logs" / "server_heap_text_report_ts1.txt"
        assert report.read_text().splitlines() == [
            f"report line {number}" for number in range(1, 31)
        ]

    def test_by_default_there_is_no_text_report(self, tmp_path):
        service, env, registrations = _set_up(tmp_path)

        assert TEXT_REPORT not in _steps(service)
        assert _registered(registrations, "heap_text_report") == []


class TestTheFiltersAndOptionsReachEveryPprofCall:
    """The options, then one --ignore and one --focus pattern, in every call."""

    def test_each_step_passes_them_to_pprof_as_whole_arguments(self, tmp_path):
        service, env, registrations = _set_up(
            tmp_path, generate_text_report=True, **FILTERS
        )
        steps = _steps(service)
        assert list(steps) == [ANALYSIS, TEXT_REPORT, PDF]

        latest = _dumps_and_pprof(tmp_path)
        for step in steps.values():
            _run(tmp_path, step)

        program_and_dump = [f"{PROGRAM} 0002", str(latest)]
        assert _calls(tmp_path) == [
            ["--text", "--lines", *FILTER_WORDS, *program_and_dump],
            ["--text", "--lines", *FILTER_WORDS, *program_and_dump],
            ["--pdf", *FILTER_WORDS, *program_and_dump],
        ]

    def test_with_empty_lists_each_call_has_no_extra_word(self, tmp_path):
        service, env, registrations = _set_up(tmp_path, generate_text_report=True)
        steps = _steps(service)

        assert (
            'if report=$(google-pprof --text --lines ${program:+"$program"} '
            '"$latest_profile" 2>/dev/null); then'
        ) in steps[ANALYSIS].splitlines()
        assert (
            'google-pprof --text --lines ${program:+"$program"} "$latest_profile" '
            f"> {TEXT_REPORT_FILE} ||"
        ) in steps[TEXT_REPORT]
        assert (
            'google-pprof --pdf ${program:+"$program"} "$latest_profile" '
            f"> {PDF_FILE} ||"
        ) in steps[PDF]


class TestFieldsTheHeapProfilerDoesNotHave:
    """profile_only_peak sets nothing, and output_format is the inherited field."""

    def test_profile_only_peak_sets_no_heap_variable(self, tmp_path):
        service, env, registrations = _set_up(tmp_path, profile_only_peak=True)

        [write] = [
            command
            for command in service.run_cmd["pre_run_cmds"]
            if "cat > /app/logs/server_exec_env_wrappers.txt" in command
        ]
        assert "HEAP_PROFILE_ONLY_PEAK" not in write

    def test_output_format_is_the_field_every_entry_inherits(self):
        inherited = ExecutionEnvironmentConfig.model_fields["output_format"]
        field = GperfHeapConfig.model_fields["output_format"]

        assert (field.default, field.description) == (
            inherited.default,
            inherited.description,
        )
        assert GperfHeapConfig(output_format="heap").output_format == "heap"
