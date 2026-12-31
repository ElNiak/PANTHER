"""The plugins package hands out its two submodules however they are reached.

``panther.plugins`` names ``plugin_interface`` and ``plugin_manager`` in
``__all__`` and loads each on first access through the package's
``__getattr__``. A from-import, a star-import, a plain attribute read and a
``mock.patch`` target string through the package must each find the
submodule even before anything has imported it. ``dir()`` must list both
before either loads, and every other name of the package too, while
``inspect.getmembers`` loads both. A name the package does not have must
still raise ``AttributeError``, and ``importlib`` stays out of the package's
names once a submodule has loaded. The ``plugin_creator`` alias, when
``panther.tools.plugins`` cannot be imported, raises ``AttributeError``
caused by the failed import, and lets any other error of that import
through as it is.

Each case runs in a fresh interpreter that has imported the package but
neither submodule: in this test process both submodules are usually loaded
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

# Checked after the package import: before it, neither submodule can be
# loaded, so the check would hold whatever the package does.
_PRELUDE = (
    "import json, sys\n"
    "import panther.plugins\n"
    "assert 'panther.plugins.plugin_manager' not in sys.modules\n"
    "assert 'panther.plugins.plugin_interface' not in sys.modules\n"
)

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

    Args:
        case_code: Source that binds ``report`` to a JSON-serialisable value.

    Returns:
        The finished process, and the report read from its last stdout line,
        or None when the child failed.
    """
    result = _child_python(_PRELUDE + case_code + "print(json.dumps(report))\n")
    if result.returncode != 0:
        return result, None
    return result, json.loads(result.stdout.strip().splitlines()[-1])


def _output_tail(result: subprocess.CompletedProcess) -> str:
    """Return the end of a child's output, where its error is named.

    Args:
        result: The finished child process.

    Returns:
        The last characters of its stdout followed by its stderr.
    """
    return (result.stdout + result.stderr)[-_OUTPUT_TAIL:]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (
            # plugin_interface first: loading plugin_manager loads it on the
            # way, so asked second it would be found without the package's help.
            "from panther.plugins import plugin_interface, plugin_manager\n"
            "report = [plugin_interface.__name__, plugin_manager.__name__]\n",
            ["panther.plugins.plugin_interface", "panther.plugins.plugin_manager"],
        ),
        (
            "namespace = {}\n"
            "exec('from panther.plugins import *', namespace)\n"
            "report = sorted(n for n in namespace if not n.startswith('_'))\n",
            ["plugin_interface", "plugin_manager"],
        ),
        (
            # plugin_interface first, for the same reason as the from-import.
            "import panther.plugins as p\n"
            "report = [p.plugin_interface.__name__, p.plugin_manager.__name__]\n",
            ["panther.plugins.plugin_interface", "panther.plugins.plugin_manager"],
        ),
        (
            "from unittest import mock\n"
            "with mock.patch('panther.plugins.plugin_manager.PluginManager') as m:\n"
            "    report = type(m).__name__\n",
            "MagicMock",
        ),
    ],
    ids=["from-import", "star-import", "attribute-read", "mock-patch-target"],
)
def test_each_public_submodule_imports_from_the_package(code, expected):
    """Every way of reaching a submodule through the package finds it."""
    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report == expected


def test_dir_lists_both_submodules_before_either_loads():
    """``dir()`` names both submodules and hides no global; reading it loads neither."""
    code = (
        "names = ('plugin_interface', 'plugin_manager')\n"
        "listed = [n for n in names if n in dir(panther.plugins)]\n"
        "loaded = [n for n in names if 'panther.plugins.' + n in sys.modules]\n"
        "hidden = sorted(set(vars(panther.plugins)) - set(dir(panther.plugins)))\n"
        "report = [listed, loaded, hidden]\n"
    )

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report == [["plugin_interface", "plugin_manager"], [], []]


def test_inspect_getmembers_loads_both_submodules():
    """``inspect.getmembers`` reads each listed name, so it loads both submodules."""
    code = (
        "import inspect\n"
        "names = ('plugin_interface', 'plugin_manager')\n"
        "members = dict(inspect.getmembers(panther.plugins))\n"
        "found = [n for n in names if n in members]\n"
        "loaded = [n for n in names if 'panther.plugins.' + n in sys.modules]\n"
        "report = [found, loaded]\n"
    )

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report == [
        ["plugin_interface", "plugin_manager"],
        ["plugin_interface", "plugin_manager"],
    ]


def test_an_unknown_name_still_raises_attribute_error():
    """A name the package does not have raises AttributeError, as before."""
    code = (
        "try:\n"
        "    panther.plugins.no_such_submodule\n"
        "except AttributeError as exc:\n"
        "    message = str(exc)\n"
        "else:\n"
        "    message = None\n"
        "report = [message, hasattr(panther.plugins, 'no_such_submodule')]\n"
    )

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report == [
        "module 'panther.plugins' has no attribute 'no_such_submodule'",
        False,
    ]


def test_importlib_is_not_a_package_name_once_a_submodule_has_loaded():
    """The package imports ``importlib`` inside ``__getattr__``, not as a global."""
    code = (
        "panther.plugins.plugin_interface\n"
        "report = hasattr(panther.plugins, 'importlib')\n"
    )

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report is False


def test_a_plugin_creator_that_cannot_load_names_the_import_that_failed():
    """The plugin creator alias raises AttributeError caused by the ImportError.

    With ``panther.tools.plugins`` unimportable, the alias raises the same
    AttributeError as an unknown name, and its traceback names the failed
    import as the direct cause.
    """
    code = (
        "sys.modules['panther.tools.plugins'] = None\n"
        "try:\n"
        "    panther.plugins.plugin_creator\n"
        "except AttributeError as exc:\n"
        "    report = [str(exc), isinstance(exc.__cause__, ImportError)]\n"
        "else:\n"
        "    report = None\n"
    )

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report == [
        "module 'panther.plugins' has no attribute 'plugin_creator'",
        True,
    ]


def test_a_plugin_creator_import_that_fails_otherwise_raises_its_own_error():
    """Only an ImportError becomes AttributeError; another import error passes.

    A finder that raises RuntimeError for ``panther.tools.plugins`` stands in
    for a module that fails at import time with a bug of its own.
    """
    code = (
        "class Broken:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'panther.tools.plugins':\n"
        "            raise RuntimeError('broken at import')\n"
        "sys.modules.pop('panther.tools.plugins.plugin_creator', None)\n"
        "sys.modules.pop('panther.tools.plugins', None)\n"
        "sys.meta_path.insert(0, Broken())\n"
        "try:\n"
        "    panther.plugins.plugin_creator\n"
        "except Exception as exc:\n"
        "    report = [type(exc).__name__, str(exc)]\n"
        "else:\n"
        "    report = None\n"
    )

    result, report = _report_of(code)

    assert result.returncode == 0, _output_tail(result)
    assert report == ["RuntimeError", "broken at import"]
