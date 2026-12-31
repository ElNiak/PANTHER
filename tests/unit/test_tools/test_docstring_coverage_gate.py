"""The docstring coverage gate: the checker, and the pre-commit hook that runs it.

The hook runs ``check_docstring_coverage.py`` as a script, with its defaults,
whenever a commit touches a package ``__init__.py`` under ``panther/``. The
script fails the commit when fewer than 95% of those files carry a module
docstring.
"""

import importlib
import inspect
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from panther.tools.docs_gen.check_docstring_coverage import check_docstring_coverage

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = "panther/tools/docs_gen/check_docstring_coverage.py"
_DOCSTRING = '"""A package docstring long enough to count."""\n'


def _package_tree(root: Path, documented: int, undocumented: int) -> Path:
    """Write a package tree with the given numbers of documented ``__init__.py``.

    Args:
        root: Directory to write the tree under.
        documented: How many packages get a module docstring.
        undocumented: How many packages get none.

    Returns:
        The tree's top directory, to pass as the package to scan.
    """
    top = root / "pkg"
    for i in range(documented + undocumented):
        package = top / f"sub{i}"
        package.mkdir(parents=True)
        body = _DOCSTRING if i < documented else "VALUE = 1\n"
        (package / "__init__.py").write_text(body)
    return top


def _hook() -> dict:
    """Return the docstring coverage hook from the repository's pre-commit config.

    Returns:
        The hook's mapping from the ``repo: local`` block.
    """
    config = yaml.safe_load((_REPO_ROOT / ".pre-commit-config.yaml").read_text())
    local = [repo for repo in config["repos"] if repo["repo"] == "local"]
    hooks = [
        hook
        for repo in local
        for hook in repo["hooks"]
        if _SCRIPT in hook.get("entry", "")
    ]
    assert len(hooks) == 1, hooks
    return hooks[0]


def test_default_threshold_is_95_percent(monkeypatch):
    """Run without ``--threshold``, as the hook runs it, the script uses 0.95.

    The script's ``main`` passes its own ``--threshold`` option, whose default
    is set on the argument parser, independently of the checker function's
    default. So the parser's default is read by spying on the threshold that
    ``main`` hands to the checker; the function's default, which only
    in-process callers get, is pinned beside it.
    """
    script = importlib.import_module("panther.tools.docs_gen.check_docstring_coverage")
    received = []

    def spy(package_dir, threshold):
        received.append(threshold)
        return True, 1.0, []

    monkeypatch.setattr(script, "check_docstring_coverage", spy)
    monkeypatch.setattr(sys, "argv", [_SCRIPT])

    script.main()

    assert received == [0.95]
    threshold = inspect.signature(check_docstring_coverage).parameters["threshold"]
    assert threshold.default == 0.95


@pytest.mark.parametrize(
    ("documented", "undocumented", "passed"),
    [(18, 2, False), (19, 1, True), (20, 0, True)],
)
def test_checker_fails_below_the_threshold(tmp_path, documented, undocumented, passed):
    """90% fails; exactly 95% and 100% pass."""
    top = _package_tree(tmp_path, documented, undocumented)

    result, ratio, missing = check_docstring_coverage(str(top))

    assert result is passed
    assert ratio == documented / (documented + undocumented)
    assert len(missing) == undocumented


@pytest.mark.parametrize(
    ("documented", "undocumented", "extra_args", "returncode"),
    [
        (18, 2, (), 1),
        (19, 1, (), 0),
        (37, 2, (), 1),
        (18, 2, ("--threshold", "0.9"), 0),
    ],
)
def test_script_exit_status_follows_the_threshold(
    tmp_path, documented, undocumented, extra_args, returncode
):
    """Run as a script, as the hook runs it, the checker exits 1 below 95%.

    37 of 39 is about 94.9%, just below the default, so it must fail. With
    ``--threshold 0.9``, 18 of 20 meets the threshold and passes: the script
    uses the threshold it was given.
    """
    top = _package_tree(tmp_path, documented, undocumented)

    result = subprocess.run(
        [sys.executable, _SCRIPT, "--package", str(top), *extra_args],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == returncode, result.stdout + result.stderr


def test_hook_runs_the_script_with_its_defaults_at_the_pre_commit_stage():
    """The hook calls the script directly, not through the panther package."""
    hook = _hook()

    assert shlex.split(hook["entry"]) == ["python", _SCRIPT]
    assert hook["language"] == "system"
    assert hook["pass_filenames"] is False
    assert hook["stages"] == ["pre-commit"]


@pytest.mark.parametrize(
    ("path", "matched"),
    [
        ("panther/__init__.py", True),
        ("panther/core/test_cases/mixins/__init__.py", True),
        ("panther/core/experiment_manager.py", False),
        ("tests/unit/__init__.py", False),
    ],
)
def test_hook_runs_when_a_package_init_is_committed(path, matched):
    """The hook's files pattern selects package ``__init__.py`` files under panther/."""
    assert bool(re.search(_hook()["files"], path)) is matched
