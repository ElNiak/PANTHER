"""The config package hands out its lazy ``core`` subpackage however it is reached.

``panther.config`` names ``core`` in ``__all__`` and loads it on first access
through the package's ``__getattr__``. A plain attribute read, a from-import,
``hasattr`` and a ``mock.patch`` target string through the package must each
find the subpackage before anything has imported it. A name the package does
not have must still raise ``AttributeError``, and ``importlib`` stays out of
the package's names once ``core`` has loaded.

Each case runs in a fresh interpreter that has imported the package but not
``panther.config.core``: in this test process the subpackage is usually loaded
already, so the package's ``__getattr__`` would never run for it and the test
would pass whatever it does.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]

# Checked after the package import: before it, the subpackage cannot be loaded,
# so the check would hold whatever the package does.
_PRELUDE = (
    "import json, sys\n"
    "import panther.config\n"
    "assert 'panther.config.core' not in sys.modules\n"
)

# The child prints its report on a line of its own behind this marker, so that
# anything else it writes to stdout, before or after, is not read as the report.
_REPORT_MARKER = "LAZY-ATTRIBUTE-REPORT:"

# A RecursionError's traceback repeats the same frames for about 90,000
# characters; its last lines name the error.
_OUTPUT_TAIL = 2000


def _child_python(code: str) -> subprocess.CompletedProcess:
    """Run ``code`` in a fresh interpreter that imports this checkout's panther.

    Args:
        code: Source passed to ``python -c``.

    Returns:
        The finished process, with text stdout and stderr.
    """
    env = dict(os.environ)
    # This checkout first, then whatever the test process was given.
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(_REPO_ROOT), os.environ.get("PYTHONPATH")])
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _report_of(case_code: str) -> tuple[subprocess.CompletedProcess, object]:
    """Run one case after the prelude and read the report it prints.

    Args:
        case_code: Source that binds ``report`` to a JSON-serialisable value.

    Returns:
        The finished process, and the report read from the line behind the
        marker, or None when the child failed or printed no such line.
    """
    result = _child_python(
        _PRELUDE + case_code + f"print({_REPORT_MARKER!r} + json.dumps(report))\n"
    )
    if result.returncode != 0:
        return result, None
    for line in result.stdout.splitlines():
        if line.startswith(_REPORT_MARKER):
            return result, json.loads(line[len(_REPORT_MARKER) :])
    return result, None


def _output_tail(result: subprocess.CompletedProcess) -> str:
    """Return the end of a child's output, where its error is named.

    Args:
        result: The finished child process.

    Returns:
        The last characters of its stdout followed by its stderr.
    """
    return (result.stdout + result.stderr)[-_OUTPUT_TAIL:]


# Each form reads the name in a child of its own: a subpackage loaded by an
# earlier read would be found without the package's help.
_FORMS = [
    ("attribute-read", "report = panther.config.core.__name__\n"),
    (
        "from-import",
        "namespace = {}\n"
        "exec('from panther.config import core', namespace)\n"
        "report = namespace['core'].__name__\n",
    ),
    (
        "hasattr",
        "found = hasattr(panther.config, 'core')\n"
        "report = 'panther.config.core' if found else None\n",
    ),
]


@pytest.mark.parametrize(
    "form", [code for _, code in _FORMS], ids=[form_id for form_id, _ in _FORMS]
)
def test_core_loads_through_the_package(form):
    """An attribute read, a from-import and ``hasattr`` each find ``core``."""
    result, report = _report_of(form)

    assert result.returncode == 0, _output_tail(result)
    assert report == "panther.config.core"


def test_a_mock_patch_target_through_the_package_resolves():
    """``mock.patch`` reaches a class below ``core`` through the package."""
    code = (
        "from unittest import mock\n"
        "target = 'panther.config.core.manager.ConfigurationManager'\n"
        "with mock.patch(target) as m:\n"
        "    report = type(m).__name__\n"
    )

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report == "MagicMock"


def test_an_unknown_name_still_raises_attribute_error():
    """A name the package does not have raises AttributeError, as before.

    A guard of the branch beside ``core``'s: it passes with or without the
    ``core`` repair, and fails if the unknown-name message changes.
    """
    code = (
        "try:\n"
        "    panther.config.no_such_name\n"
        "except AttributeError as exc:\n"
        "    message = str(exc)\n"
        "else:\n"
        "    message = None\n"
        "report = [message, hasattr(panther.config, 'no_such_name')]\n"
    )

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report == [
        "module 'panther.config' has no attribute 'no_such_name'",
        False,
    ]


def test_importlib_is_not_a_package_name_once_core_has_loaded():
    """The package imports ``importlib`` inside ``__getattr__``, not as a global.

    A pin of the package's namespace: without the ``core`` repair it fails only
    because reading ``core`` recurses, so its own property is shown by a copy
    that imports ``importlib`` at the package's top level instead.
    """
    code = "panther.config.core\nreport = hasattr(panther.config, 'importlib')\n"

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report is False
