"""CLI commands for Ivy formal verification and LSP integration.

Provides standalone access to panther_ivy compilation and test execution
without requiring the full experiment pipeline.
"""

import json
import sys
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Callable

import click

from panther.cli.core.base import featured_example, result_on_stdout
from panther.plugins.services.testers.panther_ivy.api.compiler import (
    generate_compile_commands,
    parse_compile_output,
)
from panther.plugins.services.testers.panther_ivy.api.discovery import (
    detect_from_path,
    list_tests,
)
from panther.plugins.services.testers.panther_ivy.api.runner import (
    generate_test_commands,
    parse_test_output,
)

from .ivy_compiler_error import CXX_COMMAND_LINE, first_compiler_error
from .ivy_executor import IvyExecutor, protocol_of_the_models

_PROTOCOL_HELP = "Override auto-detected protocol, in any letter case"
_COMPOSE_SERVICE_HELP = (
    "Docker Compose service name. With --target compose, the commands run in it; "
    "with --target auto, it is tried first if it is running, and otherwise a "
    "warning names it and it is ignored."
)

_COMPILE_TARGET_HELP = (
    "Execution target. In a Compose service, this computer's model is compiled in a "
    "temporary folder, which is then removed, and the service keeps its own model."
)

_TEST_VERSION_HELP = (
    "Version that a QUIC test speaks: iversion, INITIAL_VERSION and TEST_ALPN come "
    "from its version file, as in an experiment. Without it, the tester speaks "
    "version 1, its own default. A test of another protocol takes nothing from it, "
    'and "version_note" in the JSON output says so.'
)
_ITERATIONS_HELP = (
    "Steps of Ivy's inner loop in this one run. With 1, the number compiled into "
    "the test counts. To replay a whole test, set the iterations line of a test "
    "in an experiment configuration."
)

#: What the command of each phase before the test does. It may be the call that
#: starts the container, so a failure is not always the compiler's.
_PHASE_COMMANDS = {
    "setup": "prepares the build folder",
    "compile": "compiles the test",
}


#: How much of each stream of a failed command goes into the JSON output: this
#: many lines from its end, and at most this many characters of them.
_LAST_LINES = 10
_LAST_CHARACTERS = 1000


def _last_output(exec_result, diagnostics) -> dict:
    """Return what the JSON output says of a failure that no diagnostic names.

    Args:
        exec_result: The result of the setup or compile phase that failed.
        diagnostics: What the parser found in its output.

    Returns:
        ``last_output``, the end of what the command wrote on standard output
        and then of what it wrote on standard error, without the command line of
        the C++ compiler; nothing when one of the diagnostics is an error.
    """
    if any(diagnostic.severity == "error" for diagnostic in diagnostics):
        return {}
    ends = [
        "\n".join(text.rstrip().splitlines()[-_LAST_LINES:])[-_LAST_CHARACTERS:]
        for text in (
            CXX_COMMAND_LINE.sub("", stream)
            for stream in (exec_result.stdout, exec_result.stderr)
        )
    ]
    return {"last_output": "\n".join(end for end in ends if end)}


def _compiler_error(exec_result) -> dict:
    """Return what the JSON output says of the compiler's error in a failed compile.

    Args:
        exec_result: The result of the setup or compile phase that failed.

    Returns:
        ``compiler_error``, with the file, the line, the column and the text of the
        first one, whatever follows it; nothing when the output holds none.
    """
    error = first_compiler_error(exec_result.stdout, exec_result.stderr)
    return {"compiler_error": error} if error else {}


def _signal_end(exec_result) -> str:
    """Say that a signal ended the test program, or return "".

    Whether a line on stderr names the signal depends on the shell that started the
    program, so the exit status decides: a negative one when no shell stood
    between, else 128 and the signal's number. An experiment too calls a status of
    128 or above a crash of its tester. It calls a pass with a status from 1 to 127
    inconclusive; here such a status changes no verdict.
    """
    status = exec_result.exit_code
    if 0 <= status < 128:
        return ""
    signal_number = -status if status < 0 else status - 128
    # Linux has 64 signals; a program may also exit with a status above theirs
    named = f" (signal {signal_number})" if 1 <= signal_number <= 64 else ""
    return f"The test program ended with exit status {128 + signal_number}{named}"


def _test_verdict(exec_result) -> dict:
    """Read a test's verdict from its output and its exit status.

    A program that a signal ended cannot vouch for the implementation, whatever it
    printed before. Only a violation that it reported still counts.

    Args:
        exec_result: The result of the run phase.

    Returns:
        "passed", "verdict" and "details", as ``parse_test_output`` returns them.
        The details of a crash name the exit status and then, when the output
        says why the test was inconclusive, or holds nothing of a test, that too.
    """
    verdict = parse_test_output(exec_result.stdout, exec_result.stderr)
    signal_end = _signal_end(exec_result)
    if signal_end and verdict["verdict"] != "NON_COMPLIANT":
        details = signal_end
        # The details of the other verdicts only repeat what the verdict says
        if verdict["verdict"] == "INCONCLUSIVE":
            details += f"; {verdict['details']}"
        return {"passed": False, "verdict": "CRASH", "details": details}
    return verdict


def _version_note(test_result) -> dict:
    """Return what the JSON output says of a version that changes nothing.

    Args:
        test_result: The commands of the test, whose ``version_note`` is text.

    Returns:
        ``version_note``, or nothing when there is no such note.
    """
    note = test_result.version_note
    return {"version_note": note} if note else {}


@contextmanager
def _refusals_as_errors():
    """Turn a refusal of the command generators into a command-line error.

    Its message then goes to stderr, and the exit status is 1. The generators
    refuse before anything is compiled or run.
    """
    try:
        yield
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


def _json_alone_on_stdout(command: Callable) -> Callable:
    """Decorator that keeps stdout for the JSON of a command that asks Docker.

    The Docker builder logs what it finds, on stdout unless told otherwise. With
    ``--output json`` its lines go to stderr; with ``--output raw``, which is text
    for a person, they stay where they are.

    Args:
        command: The command's function, which takes ``output``.

    Returns:
        The function, whose log lines go to stderr under ``--output json``.
    """

    @wraps(command)
    def wrapper(*args, **kwargs):
        with result_on_stdout(kwargs["output"] == "json"):
            return command(*args, **kwargs)

    return wrapper


def _output_json(data: dict) -> None:
    """Write JSON to stdout."""
    click.echo(json.dumps(data, indent=2))


def _output_raw(text: str) -> None:
    """Write raw text to stdout."""
    click.echo(text)


@featured_example("panther ivy list-tests --protocol quic")
@click.group()
@click.pass_context
def ivy(ctx):
    """Ivy formal verification and LSP integration.

    Standalone commands for compiling Ivy specifications and running
    formal verification tests. Designed for LSP integration and
    manual use without the full experiment pipeline.

    Examples:
        Compile, list the QUIC tests, build the image, run a test:

        \b
            panther ivy compile protocol-testing/quic/quic_tests/server_tests/quic_server_test_stream.ivy
            panther ivy list-tests --protocol quic
            panther ivy build --build-mode rel-lto
            panther ivy test protocol-testing/quic/quic_tests/server_tests/quic_server_test_stream.ivy
    """  # noqa: D301
    ctx.ensure_object(dict)


@ivy.command()
@click.argument("ivy_file", type=click.Path(exists=True))
@click.option("--protocol", default=None, help=_PROTOCOL_HELP)
@click.option(
    "--version",
    default=None,
    help="Version named in the JSON output; the compile is the same for every version",
)
@click.option("--build-mode", default="", help="Z3 build mode")
@click.option("--test-iters", default=300, type=int, help="Internal Ivy iterations")
@click.option(
    "--target",
    type=click.Choice(["docker", "host", "compose", "auto"]),
    default="auto",
    help=_COMPILE_TARGET_HELP,
)
@click.option(
    "--output",
    type=click.Choice(["json", "raw"]),
    default="json",
    help="Output format",
)
@click.option(
    "--compose-service",
    default=None,
    help=_COMPOSE_SERVICE_HELP,
)
@_json_alone_on_stdout
def compile(
    ivy_file, protocol, version, build_mode, test_iters, target, output, compose_service
):
    """Compile an .ivy file. Primary command for LSP integration.

    Takes the protocol from the file's path. The compile is the same for every
    version of it.
    Outputs structured JSON diagnostics by default.

    When the compile fails, the exit status is 0 all the same: read "status" in
    the JSON output. With --output raw, nothing says so but the text of the
    command that failed, if it printed any.

    When the compile fails and no diagnostic names an error, "last_output" in the
    JSON output holds the last 10 lines of the command's standard output and of
    its standard error, at most 1000 characters of each. The command line of the
    C++ compiler is left out, because it holds the values of environment variables.

    When the C++ compiler or the linker reports an error, "compiler_error" in the
    JSON output holds the "file", "line", "column" and "message" of the first one,
    whatever was printed after it. An error that has no place, such as most of the
    linker's, has null for the first three. In a C++ error, $NAME stands for the value
    of an environment variable whose name starts with PANTHER_, but not for "true",
    "false", one or two characters or a value without a letter or digit. An error that
    Ivy prints as "file.ivy(N): error: ..." is there too, as it is, without a column,
    and not in "diagnostics".
    """
    ivy_path = Path(ivy_file)
    protocol = protocol_of_the_models(protocol, ivy_path)

    # Resolve executor first to get base_path
    executor = IvyExecutor(target=target)
    executor._ivy_file = ivy_path
    if compose_service:
        executor._compose_service = compose_service
    base_path = executor.get_base_path()

    with _refusals_as_errors():
        compile_result = generate_compile_commands(
            ivy_file=ivy_path,
            protocol=protocol,
            version=version,
            build_mode=build_mode,
            test_iters=test_iters,
            base_path=base_path,
        )

    # Execute
    exec_result = executor.execute_compile(compile_result)

    if output == "raw":
        _output_raw(exec_result.stdout)
        if exec_result.stderr:
            _output_raw(exec_result.stderr)
        return

    diagnostics = parse_compile_output(exec_result.stdout, exec_result.stderr)
    has_errors = any(d.severity == "error" for d in diagnostics)
    status = "error" if (exec_result.exit_code != 0 or has_errors) else "success"

    # Auto-detect metadata for output
    try:
        detected = detect_from_path(ivy_path)
        file_protocol = protocol or detected.get("protocol", "")
        file_version = version or detected.get("version", "")
    except ValueError:
        file_protocol = protocol or ""
        file_version = version or ""

    _output_json(
        {
            "status": status,
            "file": str(ivy_file),
            "protocol": file_protocol,
            "version": file_version,
            "target": exec_result.target,
            "diagnostics": [d.to_dict() for d in diagnostics],
            **(_last_output(exec_result, diagnostics) if exec_result.exit_code else {}),
            **(_compiler_error(exec_result) if exec_result.exit_code else {}),
        }
    )


@ivy.command("run-test")
@click.argument("ivy_file", type=click.Path(exists=True))
@click.option("--protocol", default=None, help=_PROTOCOL_HELP)
@click.option("--version", default=None, help=_TEST_VERSION_HELP)
@click.option(
    "--seed",
    type=int,
    default=None,
    help="Seed of the tester's random draws (QUIC: 0 or none picks a new one)",
)
@click.option("--iterations", type=int, default=1, help=_ITERATIONS_HELP)
@click.option("--target-addr", default=None, help="Target service address")
@click.option(
    "--target",
    type=click.Choice(["docker", "host", "compose", "auto"]),
    default="auto",
    help="Execution target",
)
@click.option(
    "--output",
    type=click.Choice(["json", "raw"]),
    default="json",
    help="Output format",
)
@click.option(
    "--compose-service",
    default=None,
    help=_COMPOSE_SERVICE_HELP,
)
@_json_alone_on_stdout
def run_test(
    ivy_file,
    protocol,
    version,
    seed,
    iterations,
    target_addr,
    target,
    output,
    compose_service,
):
    """Run a compiled Ivy test binary.

    A program that a signal ends, or that exits with status 128 or above, gets the
    verdict CRASH, also when it had completed its test; only a violation that it
    reported still counts. An exit status from 1 to 127 after test_completed does
    not change the verdict.
    """
    ivy_path = Path(ivy_file)
    protocol = protocol_of_the_models(protocol, ivy_path)

    executor = IvyExecutor(target=target)
    executor._ivy_file = ivy_path
    if compose_service:
        executor._compose_service = compose_service
    base_path = executor.get_base_path()

    with _refusals_as_errors():
        test_result = generate_test_commands(
            ivy_file=ivy_path,
            protocol=protocol,
            version=version,
            seed=seed,
            iterations=iterations,
            target_addr=target_addr,
            base_path=base_path,
        )

    # Only run the test binary (skip compilation)
    exec_result = executor.execute(test_result.run_commands)

    if output == "raw":
        _output_raw(exec_result.stdout)
        if exec_result.stderr:
            _output_raw(exec_result.stderr)
        if signal_end := _signal_end(exec_result):
            click.echo(signal_end, err=True)
        return

    verdict = _test_verdict(exec_result)

    _output_json(
        {
            "status": "success" if verdict["passed"] else "failure",
            "file": str(ivy_file),
            "verdict": verdict["verdict"],
            "details": verdict["details"],
            **_version_note(test_result),
            "target": exec_result.target,
        }
    )


@ivy.command()
@click.argument("ivy_file", type=click.Path(exists=True))
@click.option("--protocol", default=None, help=_PROTOCOL_HELP)
@click.option("--version", default=None, help=_TEST_VERSION_HELP)
@click.option(
    "--seed",
    type=int,
    default=None,
    help="Seed of the tester's random draws (QUIC: 0 or none picks a new one)",
)
@click.option("--iterations", type=int, default=1, help=_ITERATIONS_HELP)
@click.option("--target-addr", default=None, help="Target service address")
@click.option("--build-mode", default="", help="Z3 build mode")
@click.option("--test-iters", default=300, type=int, help="Internal Ivy iterations")
@click.option(
    "--target",
    type=click.Choice(["docker", "host", "compose", "auto"]),
    default="auto",
    help=_COMPILE_TARGET_HELP,
)
@click.option(
    "--output",
    type=click.Choice(["json", "raw"]),
    default="json",
    help="Output format",
)
@click.option(
    "--compose-service",
    default=None,
    help=_COMPOSE_SERVICE_HELP,
)
@_json_alone_on_stdout
def test(
    ivy_file,
    protocol,
    version,
    seed,
    iterations,
    target_addr,
    build_mode,
    test_iters,
    target,
    output,
    compose_service,
):
    """Full test cycle: compile + run + analyze.

    Compiles the Ivy specification, runs the test binary, and analyzes results.

    When the setup or the compile fails, the test is not run, and the exit status
    is 0 all the same: read "details" in the JSON output, or standard error with
    --output raw. When no compile diagnostic names an error then, "last_output" in
    the JSON output holds the last 10 lines of the command's standard output and of
    its standard error, at most 1000 characters of each, without the command line
    of the C++ compiler. An error of the C++ compiler, the linker or Ivy's parser is in
    "compiler_error", as "panther ivy compile --help" tells.

    A program that a signal ends, or that exits with status 128 or above, gets the
    verdict CRASH, also when it had completed its test; only a violation that it
    reported still counts. An exit status from 1 to 127 after test_completed does
    not change the verdict.
    """
    ivy_path = Path(ivy_file)
    protocol = protocol_of_the_models(protocol, ivy_path)

    executor = IvyExecutor(target=target)
    executor._ivy_file = ivy_path
    if compose_service:
        executor._compose_service = compose_service
    base_path = executor.get_base_path()

    with _refusals_as_errors():
        test_result = generate_test_commands(
            ivy_file=ivy_path,
            protocol=protocol,
            version=version,
            seed=seed,
            iterations=iterations,
            target_addr=target_addr,
            build_mode=build_mode,
            test_iters=test_iters,
            base_path=base_path,
        )

    exec_result = executor.execute_test(test_result)
    not_run = None
    if executor.failed_phase is not None:
        not_run = (
            f"The command that {_PHASE_COMMANDS[executor.failed_phase]} ended with "
            f"exit status {exec_result.exit_code}, so the test was not run"
        )

    if output == "raw":
        _output_raw(exec_result.stdout)
        if exec_result.stderr:
            _output_raw(exec_result.stderr)
        if said := not_run or _signal_end(exec_result):
            click.echo(said, err=True)
        return

    # Parse both compilation and test output
    compile_diags = parse_compile_output(exec_result.stdout, exec_result.stderr)
    if not_run:
        # The output is not the test's: it holds no verdict on it.
        verdict = {"passed": False, "verdict": "INCONCLUSIVE", "details": not_run}
    else:
        verdict = _test_verdict(exec_result)

    _output_json(
        {
            "status": "success" if verdict["passed"] else "failure",
            "file": str(ivy_file),
            "verdict": verdict["verdict"],
            "details": verdict["details"],
            **_version_note(test_result),
            "compile_diagnostics": [d.to_dict() for d in compile_diags],
            **(_last_output(exec_result, compile_diags) if not_run else {}),
            **(_compiler_error(exec_result) if not_run else {}),
            "target": exec_result.target,
        }
    )


@ivy.command("list-tests")
@click.option("--protocol", default=None, help="Filter by protocol, in any letter case")
@click.option("--version", default=None, help="Filter by version")
@click.option(
    "--output",
    type=click.Choice(["json", "raw"]),
    default="json",
    help="Output format",
)
def list_tests_cmd(protocol, version, output):
    """List available Ivy test specifications."""
    tests = list_tests(protocol=protocol_of_the_models(protocol), version=version)

    if output == "raw":
        for t in tests:
            _output_raw(f"{t.name}  {t.protocol}/{t.version}  [{t.role}]  {t.ivy_file}")
        if not tests:
            _output_raw("No tests found.")
        return

    _output_json(
        {
            "tests": [t.to_dict() for t in tests],
        }
    )


@ivy.command()
@click.option("--build-mode", default="", help="Z3 build mode")
@click.option("--force/--no-force", default=False, help="Force rebuild")
@click.option(
    "--output",
    type=click.Choice(["json", "raw"]),
    default="json",
    help="Output format",
)
@_json_alone_on_stdout
def build(build_mode, force, output):
    """Build or ensure the panther_ivy Docker image exists."""
    executor = IvyExecutor(target="docker")

    try:
        image = executor.ensure_docker_image(build_mode=build_mode, force=force)
        if output == "raw":
            _output_raw(f"Docker image ready: {image}")
            return
        _output_json(
            {
                "status": "success",
                "image": image,
            }
        )
    except RuntimeError as e:
        if output == "raw":
            _output_raw(f"Build failed: {e}")
            sys.exit(1)
        _output_json(
            {
                "status": "error",
                "message": str(e),
            }
        )
        sys.exit(1)
