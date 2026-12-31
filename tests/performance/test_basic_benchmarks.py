"""Basic performance benchmarks with regression detection.

Uses pytest-benchmark for timing and adds explicit upper-bound assertions
so regressions are caught in CI even without --benchmark-compare.
"""

import importlib.util
import subprocess
import sys
import time

import pytest

from panther.plugins.services.service_manager_mixin import (
    RUN_CMD_SCHEMA,
    validate_structure,
)

# Upper bounds (seconds) for regression detection.
# These are generous limits - they should only trip on severe regressions.
VALIDATION_MAX_SECONDS = 0.05  # 50ms per single validation call
IMPORT_MAX_SECONDS = 5.0  # 5s for module imports (includes first-time overhead)

COMMANDS = {
    "pre_compile_cmds": [],
    "compile_cmds": [],
    "post_compile_cmds": [],
    "pre_run_cmds": [],
    "run_cmd": {
        "working_dir": "/path/to/dir",
        "command_binary": "binary",
        "command_args": "args",
        "timeout": 60,
        "environment": {},
    },
    "post_run_cmds": [],
}
TIMED_IMPORT = """
import time
start = time.process_time()
import panther.core.command_processor.core.processor
import panther.core.events.service.emitter
print(time.process_time() - start)
"""

needs_benchmark = pytest.mark.skipif(
    importlib.util.find_spec("pytest_benchmark") is None,
    reason="pytest-benchmark gives the benchmark fixture and is not installed",
)


@pytest.mark.benchmark
@needs_benchmark
def test_validation_performance(benchmark):
    """Benchmark configuration validation performance."""
    result = benchmark(validate_structure, COMMANDS, RUN_CMD_SCHEMA)

    # Assert the validation actually completed
    assert result is not False


@pytest.mark.benchmark
@needs_benchmark
def test_import_performance(benchmark):
    """Benchmark module import performance."""

    def import_modules():
        import panther.core.command_processor.core.processor  # noqa: F401
        import panther.core.events.service.emitter  # noqa: F401

        return True

    result = benchmark(import_modules)
    assert result is True


def test_validation_regression_guard():
    """Standalone regression guard: single validation call must complete fast."""
    start = time.monotonic()
    for _ in range(100):
        validate_structure(COMMANDS, RUN_CMD_SCHEMA)
    elapsed = time.monotonic() - start

    avg = elapsed / 100
    assert avg < VALIDATION_MAX_SECONDS, (
        f"Average validation time {avg:.4f}s exceeds threshold "
        f"{VALIDATION_MAX_SECONDS}s"
    )


def test_import_regression_guard():
    """Standalone regression guard: module imports must complete fast.

    A new interpreter imports them, since this one holds them already, and its
    processor time counts, which other work on the machine does not lengthen.
    """
    imported = subprocess.run(
        [sys.executable, "-c", TIMED_IMPORT],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,  # An import that waits uses no processor time
    )

    elapsed = float(imported.stdout.splitlines()[-1])

    assert (
        elapsed < IMPORT_MAX_SECONDS
    ), f"Import time {elapsed:.4f}s exceeds threshold {IMPORT_MAX_SECONDS}s"
