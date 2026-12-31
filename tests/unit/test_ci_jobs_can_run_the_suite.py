"""The test suite starts where CI runs it, with what its tests need.

NiceGUI comes with the optional web extra. Without it the suite still starts,
although pytest.ini sets NiceGUI's own main_file under --strict-config, and each
web-app test file is skipped with a reason that names the extra and the file. The CI
jobs that run a whole folder of tests check out the Ivy submodule and install the
tests and web extras. Each has a time limit, and so has each unit test it runs. The
jobs that run the unit tests name their system and the number of their workers. The
performance job takes its times in one process and keeps its two result files.
tests/README.md names each folder of tests that no workflow runs.
"""

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"

#: The words every skipped web-app test file gives as its reason.
NO_NICEGUI = "NiceGUI (the web extra) is not installed"

#: One web-app test file of each kind, relative to tests/.
WEB_APP_FILES = (
    "unit/test_webapp/test_app.py",
    "integration/test_dashboard_browser.py",
    "e2e/test_webapp_e2e.py",
)

#: (workflow file, job) of every CI job that runs a whole folder of tests.
SUITE_JOBS = (
    ("ci.yml", "comprehensive-testing"),
    ("ci.yml", "fast-validation"),
    ("ci.yml", "performance-analysis"),
    ("unittests_codecov.yml", "run"),
)

#: The minutes each of these jobs may take.
MINUTES = {
    ("ci.yml", "comprehensive-testing"): 120,
    ("ci.yml", "fast-validation"): 60,
    ("ci.yml", "performance-analysis"): 15,
    ("unittests_codecov.yml", "run"): 120,
}

#: The system and the pytest workers of each job that runs the unit tests. The
#: comments in the workflows say why neither is left to GitHub or to pytest-xdist.
UNIT_TEST_JOBS = {
    ("ci.yml", "comprehensive-testing"): (["ubuntu-24.04"], {"4"}),
    ("ci.yml", "fast-validation"): (["ubuntu-24.04"], {"4"}),
    ("unittests_codecov.yml", "run"): (["ubuntu-24.04"], {"4"}),
}

#: The options that stop a unit test after 3 minutes. The others go on, with two
#: bounds: the -x of fast-validation ends its run at the first test that fails, and
#: pytest-xdist ends a run that has lost more than 4 workers for each it started.
LIMIT_PER_TEST = ["--timeout=180", "--timeout-method=signal"]

#: The pytest options whose value, the next word, can look like a test path.
OPTIONS_BEFORE_A_PATH = frozenset(
    "-c -k -m --config-file --rootdir --confcutdir --basetemp --ignore --ignore-glob "
    "--deselect --junit-xml --junitxml --log-file --cov --cov-config "
    "--benchmark-json".split()
)

#: The words that start pytest, by their last path part.
PYTEST = frozenset({"pytest", "py.test", "-mpytest"})

#: The words before "pytest" that make a command name it and not run it.
NAMES_PYTEST = frozenset("install uninstall add show which command echo grep".split())

#: The options with which pytest prints a text and runs no test.
PRINTS_A_TEXT = frozenset({"--version", "--help", "-h"})


def _pytest(*args, **env):
    """Run a child pytest from the repository root.

    The child keeps --strict-config and drops the other addopts: "-n auto"
    needs pytest-xdist, which one of the workflows that run this file does not
    install.
    """
    inherited = {
        name: value for name, value in os.environ.items() if name != "PYTEST_ADDOPTS"
    }
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=--strict-config",
            "-o",
            "log_file=",
            "-p",
            "no:cacheprovider",
            "-rs",
            *args,
        ],
        cwd=ROOT,
        env=inherited | env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.fixture
def pytest_without_nicegui(tmp_path):
    """Return a child pytest in which NiceGUI is absent, in its workers too."""
    # Every Python process imports sitecustomize as it starts, a worker of
    # pytest-xdist as well, so the refusal reaches them all.
    (tmp_path / "sitecustomize.py").write_text(
        "import sys\n\nsys.modules['nicegui'] = None\n", encoding="utf-8"
    )
    paths = [str(tmp_path), os.environ.get("PYTHONPATH", "")]

    def run(*args):
        return _pytest(*args, PYTHONPATH=os.pathsep.join(filter(None, paths)))

    return run


def _jobs(workflow):
    return yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"]


def _commands(job):
    """Return the shell text of each step of a job that has one."""
    # A job that calls a reusable workflow has no steps.
    return [step["run"] for step in job.get("steps", []) if "run" in step]


def _installed(job):
    """Return the words of each line of a job that starts with pip install."""
    return [
        word
        for command in _commands(job)
        for line in command.splitlines()
        if line.strip().startswith(("pip install", "pip3 install"))
        for word in shlex.split(line)
    ]


def _systems(job):
    """Return the labels of the systems that a job runs on."""
    if job["runs-on"] == "${{ matrix.os }}":
        return job["strategy"]["matrix"]["os"]
    return [job["runs-on"]]


def _workers(args):
    """Return the workers that the words of a pytest command name, or None.

    pytest.ini gives -n auto; the command line comes after it, and the last wins.
    """
    named = re.findall(r" (?:-n|--numprocesses)[ =]?(\S+)", " ".join(args))
    return named[-1] if named else None


def _simple_commands(text):
    """Return the words of each command of a shell text, split at ; | & ( ) < >."""
    commands = []
    for line in text.replace("\\\n", " ").splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            words = list(lexer)
        except ValueError:  # a quoted string that goes on over the next lines
            words = line.split()
        commands.append([])
        for word in words:
            if word and set(word) <= set(lexer.punctuation_chars):
                commands.append([])
            else:
                commands[-1].append(word)
    return commands


def _pytest_commands(text):
    """Return the words of each command that runs pytest, from pytest on.

    Whatever stands before the word pytest is accepted ("python -m", "timeout
    60", a setting of the environment), but the words of NAMES_PYTEST: a new way
    to start pytest is found, and so is a command that only names it in a way
    not listed there.
    """
    commands = []
    for words in _simple_commands(text):
        at = next(
            (i for i, word in enumerate(words) if PurePosixPath(word).name in PYTEST),
            None,
        )
        if at is None or NAMES_PYTEST.intersection(words[:at]):
            continue
        if not PRINTS_A_TEXT.intersection(words[at:]):
            commands.append(words[at:])
    return commands


def _runs_a_test_folder(text):
    """Say whether a shell text runs pytest on tests/ or on a folder below it.

    A path is a word that starts with tests/, names a .py file or holds a
    variable. A pytest without one runs the whole of tests/, which pytest.ini
    names, whatever its other words are; so a folder written from another place
    than the repository root (cd tests && pytest unit/) is found too. Several
    files given by a pattern (tests/unit/test_*.py) are a folder.

    Not found: a pytest inside a quoted string (bash -c "..."), a script, make
    or tox; a folder held in a variable, or given beside a path under tests/ and
    not written from the repository root.
    """
    for args in _pytest_commands(text):
        given = [
            PurePosixPath(word.split("::")[0])
            for before, word in zip(args, args[1:])
            if before not in OPTIONS_BEFORE_A_PATH and not word.startswith("-")
        ]
        below_tests = [path for path in given if path.parts[:1] in ((), ("tests",))]
        files = [path for path in given if ".py" in path.name or "$" in str(path)]
        folders = [path for path in below_tests if ".py" not in path.name]
        patterns = [path for path in files if "*" in path.name]
        if folders or patterns or not (below_tests or files):
            return True
    return False


def test_the_suite_starts_without_nicegui(pytest_without_nicegui):
    run = pytest_without_nicegui("tests/unit/test_docker_version.py")

    assert run.returncode == pytest.ExitCode.OK, run.stdout + run.stderr
    assert "1 passed" in run.stdout


@pytest.mark.parametrize("workers", [0, 1], ids=["no-worker", "one-worker"])
def test_each_web_app_test_file_is_skipped_by_name_without_nicegui(
    workers, pytest_without_nicegui
):
    # pytest-xdist reports collection skips with equal texts only once.
    distribute = []
    if workers:
        pytest.importorskip("xdist")
        distribute = ["-n", str(workers)]

    run = pytest_without_nicegui(*distribute, *(f"tests/{f}" for f in WEB_APP_FILES))

    assert run.returncode == pytest.ExitCode.NO_TESTS_COLLECTED, run.stdout + run.stderr
    skips = [line for line in run.stdout.splitlines() if NO_NICEGUI in line]
    assert len(skips) == len(WEB_APP_FILES), run.stdout
    for test_file in WEB_APP_FILES:
        assert any(test_file in line for line in skips), run.stdout
    assert f"{len(WEB_APP_FILES)} skipped" in run.stdout


def test_a_web_app_test_file_runs_with_nicegui():
    pytest.importorskip("nicegui", reason=NO_NICEGUI)

    run = _pytest(
        "tests/unit/test_webapp/test_results_chart_numbers_unnamed_tests_from_one.py"
    )

    assert run.returncode == pytest.ExitCode.OK, run.stdout + run.stderr
    assert "1 passed" in run.stdout
    assert NO_NICEGUI not in run.stdout


@pytest.mark.parametrize(
    "command",
    [
        "pytest",
        "pytest tests",
        "pytest tests/",
        "pytest ./tests/ -v",
        "pytest tests/ -n auto",
        "pytest tests/unit/ -n auto",
        "pytest -n auto \\\n  tests/unit",
        'pytest -n auto -m "not (slow or requires_docker)"',
        "pytest --junit-xml out/results.xml",
        "python -m pytest tests/unit",
        "timeout 60 pytest tests/unit",
        "CI=1 .venv/bin/pytest tests/unit",
        "cd . && pytest tests/unit || true  # don't fail",
        "pip install pytest; pytest tests/unit",
        "py.test tests/unit",
        "python -mpytest tests/unit",
        "pytest tests/unit/test_*.py",
        "cd tests && pytest unit/",
        "pytest -n auto --html out/report.html",
        "pytest -o cache_dir=/tmp/x --cov-report xml:out/coverage.xml",
        "pytest -k 'a/b'",
    ],
)
def test_a_command_that_runs_a_test_folder_is_found(command):
    assert _runs_a_test_folder(command)


@pytest.mark.parametrize(
    "command",
    [
        "pip install pytest black",
        "python -m pip install pytest",
        "pytest tests/unit/test_docker_version.py -v",
        "pytest tests/unit/test_docker_version.py::test_x --ignore tests/e2e",
        'pytest "$file" -v -o "addopts=" || true',
        "ls tests/unit",
        "# pytest tests/unit",
        "pip show pytest",
        "command -v pytest",
        "pytest --version",
        "pytest -m tests tests/unit/test_docker_version.py",
        "pytest 'tests/unit/test_docker_version.py::test_x[a/b]'",
    ],
)
def test_a_command_that_runs_no_test_folder_is_not_found(command):
    assert not _runs_a_test_folder(command)


def test_a_job_without_steps_has_no_commands():
    assert _commands({"uses": "./.github/workflows/ci.yml"}) == []


def test_these_ci_jobs_run_a_whole_folder_of_tests():
    found = [
        (path.name, name)
        for path in WORKFLOWS.iterdir()
        if path.suffix in (".yml", ".yaml")
        for name, job in _jobs(path.name).items()
        if any(_runs_a_test_folder(command) for command in _commands(job))
    ]

    assert sorted(found) == list(SUITE_JOBS)


def test_the_readme_names_each_folder_of_tests_that_no_workflow_runs():
    run = {
        PurePosixPath(word).parts[1]
        for workflow, job in SUITE_JOBS
        for command in _commands(_jobs(workflow)[job])
        for args in _pytest_commands(command)
        for word in args
        if PurePosixPath(word).parts[:1] == ("tests",)
    }
    on_disk = {
        path.relative_to(ROOT / "tests").parts[0]
        for path in (ROOT / "tests").glob("*/**/test_*.py")
    } - {
        "fixtures",
        "tests_ressources",
    }  # shared helpers and data
    readme = (ROOT / "tests" / "README.md").read_text(encoding="utf-8")
    [named] = re.findall(r"No workflow runs (.*?)\.", readme, re.DOTALL)

    assert set(re.findall(r"`tests/(\w+)`", named)) == on_disk - run


@pytest.mark.parametrize("workflow, job", SUITE_JOBS)
def test_a_ci_job_that_runs_the_suite_checks_out_the_ivy_submodule(workflow, job):
    [checkout] = [
        step
        for step in _jobs(workflow)[job]["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    ]

    # Not "recursive": the job needs the submodule, not the submodule's own.
    assert checkout.get("with", {}).get("submodules") is True


@pytest.mark.parametrize("workflow, job", SUITE_JOBS)
def test_a_ci_job_that_runs_the_suite_installs_the_tests_and_web_extras(workflow, job):
    installed = _installed(_jobs(workflow)[job])

    assert ".[tests,web]" in installed
    # Imported by a tested module and named by none of the project's extras.
    assert "defusedxml" in installed


def test_each_ci_job_that_runs_pytest_has_a_time_limit():
    without = [
        (path.name, name)
        for path in WORKFLOWS.iterdir()
        if path.suffix in (".yml", ".yaml")
        for name, job in _jobs(path.name).items()
        if any(_pytest_commands(command) for command in _commands(job))
        and "timeout-minutes" not in job
    ]

    assert without == []


def test_the_ci_jobs_that_run_the_suite_may_take_these_minutes():
    found = {
        (workflow, job): _jobs(workflow)[job].get("timeout-minutes")
        for workflow, job in SUITE_JOBS
    }

    assert found == MINUTES


def test_the_ci_jobs_that_run_the_unit_tests_have_a_fixed_system_and_4_workers():
    found = {}
    for workflow, name in SUITE_JOBS:
        job = _jobs(workflow)[name]
        calls = [args for text in _commands(job) for args in _pytest_commands(text)]
        if any(word.startswith("tests/unit") for args in calls for word in args):
            workers = {_workers(args) for args in calls}
            found[workflow, name] = (_systems(job), workers)

    assert found == UNIT_TEST_JOBS


def test_only_the_ci_commands_that_run_the_unit_tests_stop_one_that_hangs():
    # Every pytest command of these jobs, so that a new one is seen: one step runs
    # the unit tests and other tests in turn, and one without a path runs them all.
    # "-o timeout=" gives a limit too, and "-p no:timeout" takes each away.
    found = [
        (
            job,
            [word for word in args if PurePosixPath(word).parts[:1] == ("tests",)],
            [word for word in args if "timeout" in word],
        )
        for workflow, job in SUITE_JOBS
        for command in _commands(_jobs(workflow)[job])
        for args in _pytest_commands(command)
    ]

    assert found == [
        ("comprehensive-testing", ["tests/unit/"], LIMIT_PER_TEST),
        ("comprehensive-testing", ["tests/property_based/"], []),
        ("comprehensive-testing", ["tests/integration/"], []),
        ("fast-validation", ["tests/unit/"], LIMIT_PER_TEST),
        ("performance-analysis", ["tests/performance/"], []),
        ("run", ["tests/unit"], LIMIT_PER_TEST),
    ]
    # Set in an env block or by a command, these would reach each pytest of a job.
    for workflow in {workflow for workflow, _ in SUITE_JOBS}:
        settings = str(yaml.safe_load((WORKFLOWS / workflow).read_text("utf-8")))
        assert "PYTEST_TIMEOUT" not in settings
        assert "PYTEST_ADDOPTS" not in settings


def test_each_hypothesis_unit_test_file_names_the_thread_method():
    # Hypothesis catches what the signal method raises and runs the test again.
    # One line only: a second pytestmark would replace the first.
    marker = ['pytestmark = pytest.mark.timeout(method="thread")']
    found = {
        str(path): re.findall(r"(?m)^pytestmark.*", text)
        for path in (ROOT / "tests" / "unit").rglob("*.py")
        if re.search(
            r"(?m)^ *@(?:hypothesis\.)?given\(", text := path.read_text("utf-8")
        )
    }

    assert found
    assert found == dict.fromkeys(found, marker)


def test_the_performance_job_runs_in_one_process_and_keeps_its_result_files():
    job = _jobs("ci.yml")["performance-analysis"]
    [command] = [text for text in _commands(job) if _pytest_commands(text)]
    [args] = _pytest_commands(command)
    [upload] = [
        step
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/upload-artifact@")
    ]

    assert _workers(args) == "0"
    for option in ("--benchmark-json=", "--junit-xml="):
        [file] = [word.partition("=")[2] for word in args if word.startswith(option)]
        assert file in upload["with"]["path"].split()
    # Without it pytest refuses the --benchmark options, and "|| true" hides that.
    assert "pytest-benchmark" in _installed(job)
    [line] = [
        line
        for line in command.replace("\\\n", " ").splitlines()
        if _pytest_commands(line)
    ]
    assert re.fullmatch(r" *pytest [^;|&#]*\|\| true *(#.*)?", line)
