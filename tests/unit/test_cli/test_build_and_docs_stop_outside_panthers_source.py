"""``panther build`` and ``panther docs`` stop in a folder that is not PANTHER's.

These commands delete generated folders, install the project they find and
write its documentation. They take the nearest folder upwards that holds a
``pyproject.toml``, so they first make sure that it is PANTHER's own.

``panther_builder.py`` installs PANTHER before there are such commands. It knows
its own folder, so its first start installs PANTHER from every folder.

Every project here is made up and lies in a temporary folder. The commands
that a build would run are replaced and only noted, so nothing is installed.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from panther.cli.commands import build, docs
from panther.cli.commands.web import WEB_RELOAD_CHILD_ENV
from panther.cli.core import base
from panther.cli.core.main import cli
from panther.tools.build_paths import CLEAN_DIRS

_REPO_ROOT = Path(__file__).resolve().parents[3]

_DOCS = [("docs", "build"), ("docs", "serve"), ("docs", "deploy")]
_BUILDS = [("build", name) for name in ("clean", "package", "dev", "test", "install")]
_TESTER = Path("panther", "plugins", "services", "testers", "panther_ivy")


def _project(root: Path, pyproject: str | None) -> Path:
    """Write a project with the output of earlier builds.

    Args:
        root: The folder to make.
        pyproject: The text of its pyproject.toml; None writes none.

    Returns:
        The folder.
    """
    for name in (*CLEAN_DIRS, "made_up.egg-info", "src/__pycache__"):
        (root / name).mkdir(parents=True)
        (root / name / "index.html").write_text(f"{name} of an earlier build\n")
    (root / "src" / "old.pyc").write_text("compiled\n")
    if pyproject is not None:
        (root / "pyproject.toml").write_text(pyproject)
    return root


def _content(root: Path) -> dict:
    """Read everything below a folder: each path with its bytes, None for a folder."""
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Run a command of the CLI in a folder, and note what it would have run.

    The function refuses to start when the command would find a folder outside
    the test's own: a real project above the temporary folder is never touched.
    """
    noted = []

    def run_command(cmd, cwd=None):
        noted.append((list(cmd), cwd))
        return 0

    monkeypatch.setattr(build, "run_command", run_command)
    monkeypatch.setattr(docs, "run_command", run_command)

    def start(folder: Path, *command: str):
        monkeypatch.chdir(folder)
        found = base.find_project_root()
        assert found.resolve().is_relative_to(tmp_path.resolve()), found
        return CliRunner().invoke(cli, list(command)), noted

    return start


def _assert_stopped(result, noted, folder: Path) -> None:
    """Check the exit code, that no command ran, and what the message says."""
    assert result.exit_code == 1, result.output
    assert noted == []
    said = " ".join(result.output.split())
    assert f"nothing was changed: {folder.resolve()} cannot be taken for" in said
    assert "Start this command in a checkout of PANTHER's source" in said


@pytest.mark.parametrize("command", _DOCS + _BUILDS, ids=" ".join)
@pytest.mark.parametrize("below", [".", "src"])
def test_another_project_keeps_everything(tmp_path, run, command, below):
    """In the project's folder, and in one below it, the command changes nothing."""
    root = _project(tmp_path / "other", "[project]\nname = 'other'\n")
    before = _content(tmp_path)

    result, noted = run(root / below, *command)

    _assert_stopped(result, noted, root)
    assert "'other'" in result.output
    assert _content(tmp_path) == before


@pytest.mark.parametrize("command", _DOCS + _BUILDS, ids=" ".join)
def test_a_folder_without_a_project_keeps_everything(tmp_path, run, command):
    """An installed PANTHER can be started anywhere, and its source is not there."""
    root = _project(tmp_path / "plain", None)
    before = _content(tmp_path)

    result, noted = run(root, *command)

    _assert_stopped(result, noted, root)
    assert "neither it nor a folder above it has a pyproject.toml" in result.output
    assert _content(tmp_path) == before


@pytest.mark.parametrize("command", _DOCS + _BUILDS, ids=" ".join)
def test_the_ivy_testers_folder_inside_panther_keeps_everything(tmp_path, run, command):
    """It has a pyproject.toml of its own, and stops the search for PANTHER's."""
    root = _project(tmp_path / "checkout", "[project]\nname = 'panther-net'\n")
    tester = _project(root / _TESTER, "[project]\nname = 'panther_ms_ivy'\n")
    before = _content(tmp_path)

    result, noted = run(tester, *command)

    _assert_stopped(result, noted, tester)
    assert _content(tmp_path) == before


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"[project\n", "does not name panther-net"),
        (b"", "it gives no project name"),
        (b"[tool.poetry]\nname = 'panther-net'\n", "it gives no project name"),
        (b"[project]\nversion = '1'\n", "it gives no project name"),
        (b"[project]\nname = 3\n", "it gives no project name"),
        (b"project = 3\n", "its project is not a table"),
        (b"[project]\nname = 'panther-net-too'\n", "'panther-net-too'"),
        (b"# Ren\xe9\n[project]\nname = 'panther-net'\n", "does not name panther-net"),
        (None, "cannot be read"),
    ],
)
def test_a_pyproject_that_does_not_name_panther_stops_too(
    tmp_path, run, content, reason
):
    """What cannot be read is not taken for PANTHER's; None is a folder of that name."""
    root = _project(tmp_path / "odd", None)
    if content is None:
        (root / "pyproject.toml").mkdir()
    else:
        (root / "pyproject.toml").write_bytes(content)
    before = _content(tmp_path)

    result, noted = run(root, "build", "clean")

    _assert_stopped(result, noted, root)
    assert reason in result.output
    assert _content(tmp_path) == before


def test_a_python_without_a_toml_reader_stops_and_says_what_to_install(
    tmp_path, run, monkeypatch
):
    """Python 3.10 has none of its own, and an environment can lack tomli and pip."""
    root = _project(tmp_path / "checkout", "[project]\nname = 'panther-net'\n")
    before = _content(tmp_path)
    for name in ("tomllib", "tomli", "pip._vendor"):
        monkeypatch.setitem(sys.modules, name, None)

    result, noted = run(root, "build", "clean")

    _assert_stopped(result, noted, root)
    assert "install tomli" in result.output
    assert _content(tmp_path) == before


def test_the_message_is_shown_under_debug_too(tmp_path, run):
    """The flag changes how errors are logged."""
    root = _project(tmp_path / "other", "[project]\nname = 'other'\n")

    result, noted = run(root, "--debug", "build", "clean")

    _assert_stopped(result, noted, root)


@pytest.mark.parametrize("command", _DOCS + _BUILDS, ids=" ".join)
@pytest.mark.parametrize("below", [".", "src"])
def test_in_panthers_source_the_command_works_on_its_folder(
    tmp_path, run, command, below
):
    """From the folder itself or below it, in any spelling of the name."""
    root = _project(tmp_path / "checkout", "[project]\nname = 'Panther_Net'\n")

    result, noted = run(root / below, *command)

    assert "Stopped" not in result.output
    assert {cwd for _, cwd in noted} == (set() if command[1] == "clean" else {root})
    assert (root / "site").exists() == (command[1] == "install")


_PIP_STAND_IN = (
    "import json, os, sys\n"
    "command = ' '.join(sys.argv[1:])\n"
    "with open(os.environ['PIP_CALLS'], 'a') as calls:\n"
    "    print(json.dumps([sys.executable, os.getcwd(), command]), file=calls)\n"
    "sys.exit(command == os.environ['PIP_FAILS_AT'])\n"
)


_FIRST_START = (
    "install build wheel setuptools",
    "install --upgrade pip",
    "install .",
    "uninstall --yes panther-net",
    "install --force-reinstall --editable .",
)


def _start_builder(
    tmp_path: Path,
    folder: Path,
    installed: bool,
    *,
    script: Path | None = None,
    command: str = "package-dev",
    fails_at: str = "",
):
    """Run a made-up checkout's panther_builder.py in a child.

    Args:
        tmp_path: The test's folder.
        folder: The child's working directory.
        installed: Whether a ``panther`` command is on PATH.
        script: The script as the command names it; None is its absolute path.
        command: The script's command.
        fails_at: The pip command that ends with exit code 1.

    Returns:
        The finished child, and the calls of a stand-in for pip: the Python, the
        folder and the command of each.
    """
    source = tmp_path / "checkout"
    for name in ("panther_builder.py", "panther/tools/build_paths.py"):
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes((_REPO_ROOT / name).read_bytes())
    stand_ins = tmp_path / "stand-ins"
    commands = tmp_path / "commands"
    stand_ins.mkdir()
    commands.mkdir()
    (stand_ins / "pip.py").write_text(_PIP_STAND_IN)
    if installed:
        panther = commands / "panther"
        panther.write_text(
            f"#!/bin/sh\nPYTHONPATH='{stand_ins}:{_REPO_ROOT}' exec '{sys.executable}'"
            " -c 'from panther.cli.core.main import cli; cli()' \"$@\"\n"
        )
        panther.chmod(0o755)
    calls = tmp_path / "pip-calls"
    calls.touch()
    env = {k: v for k, v in os.environ.items() if k != WEB_RELOAD_CHILD_ENV}
    env.update(PATH=str(commands), PYTHONPATH=str(stand_ins), PIP_CALLS=str(calls))
    env.update(PYTHONDONTWRITEBYTECODE="1", PIP_FAILS_AT=fails_at)
    done = subprocess.run(
        [sys.executable, str(script or source / "panther_builder.py"), command],
        cwd=folder,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return done, [tuple(json.loads(call)) for call in calls.read_text().splitlines()]


def _pip_calls(root: Path, *commands: str) -> list:
    """Give the calls of pip in a folder, with the Python that runs this test."""
    return [(sys.executable, str(root.resolve()), command) for command in commands]


@pytest.mark.parametrize("installed", [False, True], ids=["first-start", "later"])
def test_the_builder_script_still_installs_a_checkout(tmp_path, installed):
    """Its first start runs without the CLI; a later one hands over to it."""
    root = _project(tmp_path / "checkout", "[project]\nname = 'panther-net'\n")

    done, calls = _start_builder(tmp_path, root, installed)

    assert done.returncode == 0, done.stdout + done.stderr
    assert ("CLI not installed" in done.stdout) == (not installed)
    assert calls[-1:] == _pip_calls(root, _FIRST_START[-1])
    assert not (root / "build").exists()


@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
@pytest.mark.parametrize("start", ["checkout", "checkout/src", "other", "plain"])
def test_the_builder_scripts_first_start_installs_panther_from_any_folder(
    tmp_path, start, relative
):
    """Pip works in PANTHER's folder, and finds the Ivy tester's from there."""
    root = _project(tmp_path / "checkout", "[project]\nname = 'panther-net'\n")
    tester = _project(root / _TESTER, "[project]\nname = 'panther_ms_ivy'\n")
    _project(tmp_path / "other", "[project]\nname = 'other'\n")
    _project(tmp_path / "plain", None)
    before = {name: _content(tmp_path / name) for name in ("other", "plain")}

    folder, script = tmp_path / start, root / "panther_builder.py"
    if relative:
        script = Path(os.path.relpath(script, folder))
    done, calls = _start_builder(tmp_path, folder, False, script=script)

    assert done.returncode == 0, done.stdout + done.stderr
    last = f"install --editable {tester.resolve()}"
    assert calls == _pip_calls(root, *_FIRST_START, last)
    assert before == {name: _content(tmp_path / name) for name in before}


@pytest.mark.parametrize("command", ["clean", "package-dev"])
@pytest.mark.parametrize("start", ["checkout", "other"])
def test_a_link_to_the_builder_script_works_on_panthers_folder(
    tmp_path, start, command
):
    """The link lies in another project, which keeps the output of its builds."""
    root = _project(tmp_path / "checkout", "[project]\nname = 'panther-net'\n")
    tester = _project(root / _TESTER, "[project]\nname = 'panther_ms_ivy'\n")
    other = _project(tmp_path / "other", "[project]\nname = 'other'\n")
    link = other / "panther_builder.py"
    link.symlink_to(root / "panther_builder.py")
    before = _content(other)
    del before["panther_builder.py"]

    done, calls = _start_builder(
        tmp_path, tmp_path / start, False, script=link, command=command
    )

    assert done.returncode == 0, done.stdout + done.stderr
    after = _content(other)
    del after["panther_builder.py"]
    assert after == before
    for name in (*CLEAN_DIRS, "made_up.egg-info", "src/__pycache__"):
        assert not (root / name).exists(), name
    install = (*_FIRST_START, f"install --editable {tester.resolve()}")
    assert calls == _pip_calls(root, *(install if command == "package-dev" else ()))


@pytest.mark.parametrize("step", range(len(_FIRST_START)), ids=_FIRST_START.__getitem__)
def test_the_builder_script_stops_when_pip_fails(tmp_path, step):
    """Nothing after the failed step is run, and PANTHER is not called installed."""
    root = _project(tmp_path / "checkout", "[project]\nname = 'panther-net'\n")

    done, calls = _start_builder(tmp_path, root, False, fails_at=_FIRST_START[step])

    assert done.returncode == 1, done.stdout + done.stderr
    assert calls == _pip_calls(root, *_FIRST_START[: step + 1])
    assert "PANTHER installed" not in done.stdout


def test_the_builder_script_passes_the_stop_on(tmp_path):
    """Started in another project, it hands over to the CLI, which stops there."""
    _project(tmp_path / "checkout", "[project]\nname = 'panther-net'\n")
    other = _project(tmp_path / "other", "[project]\nname = 'other'\n")
    before = _content(other)

    done, calls = _start_builder(tmp_path, other, installed=True)

    assert done.returncode == 1, done.stdout + done.stderr
    assert "cannot be taken for PANTHER's source folder" in done.stdout + done.stderr
    assert calls == []
    assert _content(other) == before
