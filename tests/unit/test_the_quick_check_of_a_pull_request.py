"""The quick check of a pull request gives all changed files to one call of each tool.

A call for each file took so long for a large pull request that the job ran into its
time limit. The steps run here as GitHub runs them, with stand-ins for the tools. Not
tried here is the action that writes the list; its settings are read. The comment on a
check that passed says which tests ran elsewhere, and no more.
"""

import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "pr-validation.yml"
STEPS = {
    step["name"]: step
    for step in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"][
        "pr-quick-validation"
    ]["steps"]
    if "name" in step
}
LINT = "Quick lint check on changed files"
RELATED = "Run related unit tests for changed source files"

#: The words of each tool's call that stand before the files.
TOOLS = {
    "black": ["--check"],
    "isort": ["--check-only"],
    "flake8": ["--max-line-length=88"],
}


@pytest.fixture
def run_step(tmp_path):
    """Return a function that runs a step and returns its output and its calls."""
    calls, bin_dir = tmp_path / "calls", tmp_path / "bin"
    bin_dir.mkdir()
    calls.mkdir()

    def run(step, files, status=0):
        for name in (*TOOLS, "pytest"):
            # Each call adds a line for each of its words to a file of its own
            (bin_dir / name).write_text(
                f"#!/bin/bash\n"
                f"printf '%s\\n' \"$@\" > '{calls}/{name}.'$$\n"
                f"exit {status}\n"
            )
            (bin_dir / name).chmod(0o755)
        listed = tmp_path / ".github" / "outputs" / "all_changed_files.txt"
        listed.parent.mkdir(parents=True, exist_ok=True)
        # The action writes no line break after the last name
        listed.write_text("\n".join(files), encoding="utf-8")
        script = tmp_path / "step.sh"
        script.write_text(STEPS[step]["run"], encoding="utf-8")
        done = subprocess.run(
            ["/bin/bash", "-e", str(script)],
            cwd=tmp_path,
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "RUNNER_TEMP": str(tmp_path)},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert done.returncode == 0, done.stderr
        made = sorted(calls.iterdir())
        return done.stdout, [
            (path.name.partition(".")[0], path.read_text().splitlines())
            for path in made
        ]

    return run


@pytest.mark.parametrize(
    "files",
    [
        ["tests/unit/test_a.py"],
        ["panther/a b.py", "tests/it's $HOME.py", "tests/unit/test_a.py"],
        [
            f"tests/unit/test_core/test_a_file_with_a_long_name_{n}.py"
            for n in range(999)
        ],
    ],
    ids=["one", "odd-names", "many"],
)
def test_each_tool_gets_all_changed_files_in_one_call(run_step, files):
    shown, calls = run_step(LINT, files)

    assert dict(calls) == {name: words + files for name, words in TOOLS.items()}
    assert len(calls) == len(TOOLS)
    assert "::warning::" not in shown


def test_each_tool_that_finds_something_gives_a_warning_and_the_next_one_runs(run_step):
    shown, calls = run_step(LINT, ["tests/a.py"], status=1)

    assert len(calls) == len(TOOLS)
    assert [line for line in shown.splitlines() if line.startswith("::")] == [
        "::warning::Formatting issues found",
        "::warning::Import sorting issues found",
        "::warning::Linting issues found",
    ]


def test_the_test_named_after_a_source_file_runs_and_a_changed_test_does_not(
    run_step, tmp_path
):
    for name in ("test_core/a b_test.py", "test_other.py"):
        file = tmp_path / "tests" / "unit" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("")

    _, calls = run_step(
        RELATED,
        ["panther/none.py", "tests/unit/test_other.py", "panther/core/a b.py"],
        status=1,
    )

    [(name, words)] = calls
    assert name == "pytest"
    assert [word for word in words if word.endswith(".py")] == [
        "tests/unit/test_core/a b_test.py"
    ]


def test_no_test_runs_when_no_source_file_has_one_of_its_name(run_step):
    assert run_step(RELATED, ["panther/none.py"]) == ("", [])


def test_the_comment_names_the_one_check_that_runs_the_unit_tests():
    comment = STEPS["Comment on PR with success status"]["with"]["script"]
    workflow = yaml.safe_load(
        (WORKFLOW.parent / "unittests_codecov.yml").read_text(encoding="utf-8")
    )
    [command] = [
        words
        for step in workflow["jobs"]["run"]["steps"]
        for line in step.get("run", "").replace("\\\n", " ").splitlines()
        if (words := line.split())[:1] == ["pytest"]
    ]

    assert (
        "The unit tests run in the check named pytest, for pull requests into "
        "production."
    ) in comment
    assert "whole suite" not in comment
    # What the comment says is so. YAML reads the key "on" as true.
    assert workflow["name"] == "pytest"
    assert workflow[True]["pull_request"]["branches"] == ["production"]
    assert [word for word in command if word.startswith("tests")] == ["tests/unit"]


@pytest.mark.parametrize(
    ("status", "condition"), [("validation", "failure()"), ("success", "success()")]
)
def test_a_comment_that_is_refused_does_not_fail_the_check(status, condition):
    """The token of a fork's or of Dependabot's pull request cannot write one."""
    step = STEPS[f"Comment on PR with {status} status"]

    assert step["if"] == condition
    assert step["continue-on-error"] is True


def test_the_list_holds_one_plain_name_on_each_line_and_an_empty_one_is_not_read():
    settings = STEPS["Get changed files"]["with"]

    assert settings["separator"] == "\n"
    assert settings["write_output_files"] is True
    assert settings["safe_output"] is False
    assert settings["quotepath"] is False
    for step in (LINT, RELATED):
        assert STEPS[step]["if"] == (
            "steps.changed-files.outputs.any_changed == 'true'"
        )
