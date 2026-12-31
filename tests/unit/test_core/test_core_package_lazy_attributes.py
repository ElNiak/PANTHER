"""The core package hands out its lazy submodules however they are reached.

``panther.core`` names ``experiment_manager``, ``observer``, ``test_cases``,
``utils`` and ``exceptions`` in ``__all__`` and loads each on first access
through the package's ``__getattr__``. A plain attribute read, a from-import
and ``hasattr`` must each find the submodule before anything has imported it,
and so must a ``mock.patch`` target string through the package. A name the
package does not have must still raise ``AttributeError``, and ``importlib``
stays out of the package's names once a submodule has loaded.

Each case runs in a fresh interpreter that has imported the package but not
the submodule it reads: in this test process the submodules are usually loaded
already, so the package's ``__getattr__`` would never run and the test would
pass whatever it does.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]

#: The package's lazy names that have a submodule, in the order of ``__all__``.
LAZY_NAMES = [
    "experiment_manager",
    "observer",
    "test_cases",
    "utils",
    "exceptions",
]

# Checked after the package import: before it, no submodule can be loaded, so
# the check would hold whatever the package does.
_PRELUDE = (
    "import json, sys\n"
    "import panther.core\n"
    "lazy = {names!r}\n"
    "assert not [n for n in lazy if 'panther.core.' + n in sys.modules]\n"
).format(names=LAZY_NAMES)

# The child starts a new line and prints its report there behind this marker:
# nothing else it writes to stdout is read as the report, and a write before it
# that ends without a newline does not hide it.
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
    """Run one case after the prelude and read the JSON report it prints.

    A child that exits with 0 but prints no report line fails the test here,
    with the end of its output.

    Args:
        case_code: Source that binds ``report`` to a JSON-serialisable value.

    Returns:
        The finished process, and the report read from the line behind the
        marker. When the child's exit code is not 0, None stands for the report.
    """
    print_report = f"print('\\n' + {_REPORT_MARKER!r} + json.dumps(report))\n"
    result = _child_python(_PRELUDE + case_code + print_report)
    if result.returncode != 0:
        return result, None
    for line in result.stdout.splitlines():
        if line.startswith(_REPORT_MARKER):
            return result, json.loads(line[len(_REPORT_MARKER) :])
    pytest.fail(
        f"The child exited with 0 but printed no line that starts with "
        f"{_REPORT_MARKER!r}. The end of its output:\n{_output_tail(result)}"
    )


def _output_tail(result: subprocess.CompletedProcess) -> str:
    """Return the end of a child's output, where its error is named.

    Args:
        result: The finished child process.

    Returns:
        The last characters of its stdout followed by its stderr.
    """
    return (result.stdout + result.stderr)[-_OUTPUT_TAIL:]


# Each form reads one name in a child of its own: a submodule loaded by an
# earlier read would be found without the package's help.
_FORMS = [
    ("attribute-read", "report = getattr(panther.core, {name!r}).__name__\n"),
    (
        "from-import",
        "namespace = {{}}\n"
        "exec('from panther.core import {name}', namespace)\n"
        "report = namespace[{name!r}].__name__\n",
    ),
    (
        "hasattr",
        "found = hasattr(panther.core, {name!r})\n"
        "report = 'panther.core.{name}' if found else None\n",
    ),
]


@pytest.mark.parametrize("name", LAZY_NAMES)
@pytest.mark.parametrize(
    "form", [code for _, code in _FORMS], ids=[form_id for form_id, _ in _FORMS]
)
def test_each_lazy_name_loads_its_submodule_through_the_package(form, name):
    """An attribute read, a from-import and ``hasattr`` each find the submodule."""
    result, report = _report_of(form.format(name=name))

    assert result.returncode == 0, _output_tail(result)
    assert report == f"panther.core.{name}"


def test_a_mock_patch_target_through_the_package_resolves():
    """``mock.patch`` reaches a class of a lazy submodule through the package."""
    code = (
        "from unittest import mock\n"
        "target = 'panther.core.experiment_manager.ExperimentManager'\n"
        "with mock.patch(target) as m:\n"
        "    report = type(m).__name__\n"
    )

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report == "MagicMock"


def test_an_unknown_name_still_raises_attribute_error():
    """A name the package does not have raises AttributeError, as before."""
    code = (
        "try:\n"
        "    panther.core.no_such_submodule\n"
        "except AttributeError as exc:\n"
        "    message = str(exc)\n"
        "else:\n"
        "    message = None\n"
        "report = [message, hasattr(panther.core, 'no_such_submodule')]\n"
    )

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report == [
        "module 'panther.core' has no attribute 'no_such_submodule'",
        False,
    ]


def test_importlib_is_not_a_package_name_once_a_submodule_has_loaded():
    """The package imports ``importlib`` inside ``__getattr__``, not as a global."""
    code = "panther.core.utils\nreport = hasattr(panther.core, 'importlib')\n"

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report is False


def test_the_lazy_names_list_is_the_packages_all():
    """This file's list of lazy names is ``__all__``, so no public name goes unread."""
    code = "report = list(panther.core.__all__)\n"

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report == LAZY_NAMES


def test_every_name_of_all_resolves_through_the_package():
    """Each name ``__all__`` gives is a submodule the package can load."""
    code = (
        "names = list(panther.core.__all__)\n"
        "report = [names, [getattr(panther.core, n).__name__ for n in names]]\n"
    )

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    names, loaded = report
    assert loaded == [f"panther.core.{name}" for name in names]


def test_a_star_import_binds_every_name_of_all():
    """A star-import binds each name of ``__all__`` to its submodule."""
    code = (
        "namespace = {}\n"
        "exec('from panther.core import *', namespace)\n"
        "names = list(panther.core.__all__)\n"
        "bound = sorted(k for k in namespace if k != '__builtins__')\n"
        "report = [names, bound, [namespace[n].__name__ for n in names]]\n"
    )

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    names, bound, loaded = report
    assert bound == sorted(names)
    assert loaded == [f"panther.core.{name}" for name in names]


def test_a_name_of_all_whose_import_fails_raises_that_import_error(tmp_path):
    """A failing submodule import reaches the caller, through ``hasattr`` too."""
    stub_name = "lazy_stub_that_fails_to_import"
    message = f"{stub_name} cannot be imported"
    (tmp_path / f"{stub_name}.py").write_text(f"raise ImportError({message!r})\n")
    # Only the child sees the stub: it joins the package's path and __all__ there.
    code = (
        f"panther.core.__path__.append({str(tmp_path)!r})\n"
        f"panther.core.__all__.append({stub_name!r})\n"
        "report = []\n"
        "for read in (getattr, hasattr):\n"
        "    try:\n"
        f"        read(panther.core, {stub_name!r})\n"
        "    except Exception as exc:\n"
        "        report.append([type(exc).__name__, str(exc)])\n"
        "    else:\n"
        "        report.append(None)\n"
    )

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report == [["ImportError", message], ["ImportError", message]]
