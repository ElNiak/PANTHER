"""Importing the event system tests leaves ``logging.getLogger`` unpatched.

The event system tests import only ``panther.core.events`` modules, which do not
install LoggerFactory's ``logging.getLogger`` patch. A module-level import of one
that does would run when pytest collects the file, before any test, and turn
propagation, and so ``caplog``, off for every test in that run.
"""

import os
import subprocess
import sys
from pathlib import Path

EVENT_TESTS = Path(__file__).parent / "test_event_system_integration.py"
ROOT = Path(__file__).resolve().parents[3]

# Run in a fresh interpreter, where nothing has patched getLogger yet.
PROBE = """\
import importlib.util
import logging
import sys

before = logging.getLogger
spec = importlib.util.spec_from_file_location("event_tests", sys.argv[1])
spec.loader.exec_module(importlib.util.module_from_spec(spec))
print(logging.getLogger is before)
"""


def test_importing_the_event_tests_leaves_get_logger_unpatched():
    done = subprocess.run(
        [sys.executable, "-c", PROBE, str(EVENT_TESTS)],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.splitlines()[-1] == "True", done.stdout + done.stderr
