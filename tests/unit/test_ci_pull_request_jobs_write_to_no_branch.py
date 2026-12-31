"""A pull request's CI jobs write to no branch; a push deploys the documentation.

A check that commits to the branch it checks changes what the reviewers read. The
documentation workflow used to do that: it now builds and checks the documentation of
a pull request with a token that only reads, and its deployment, which pushes the site
to the gh-pages branch, is a job of its own that only a push starts.

GitHub is not asked: these tests read the workflow files. A workflow that names no
permissions gets the repository's default ones, which no file here shows. An action or
a command that writes to a branch is known by its name, so a new one is not seen. Only
workflows on pull_request and pull_request_target are read, and none that they call.
"""

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

DOCS_WORKFLOW = "pr-generate-docs.yaml"

#: The condition that keeps a job from starting on a pull request.
ONLY_ON_PUSH = "github.event_name == 'push'"

#: Words of the actions and commands that write to a branch.
WRITES_TO_A_BRANCH = (
    "actions-gh-pages",
    "add-and-commit",
    "auto-commit",
    "autofix-ci/action",
    "create-pull-request",
    "gh-deploy",
    "github-pages-deploy-action",
    "github-push-action",
    "pre-commit-ci/lite-action",
)

#: The value of an option of git: words, texts in quotes and ${{ }} without a blank
#: between them.
VALUE = r"""(?:"[^"\n]*"|'[^'\n]*'|\$\{\{[^}\n]*\}\}|\$(?!\{\{)|[^\s"'$])+"""

#: The options of git that take the next word as their value.
WITH_VALUE = r"(?:-[Cc]|--git-dir|--work-tree)[ \t]+"

#: git push, with any options of git before the word push.
GIT_PUSH = re.compile(
    rf"\bgit(?:[ \t]+(?:{WITH_VALUE}{VALUE}|(?!{WITH_VALUE})-{VALUE}))*"
    r"[ \t]+push(?![\w.-])"
)


def _load(workflow):
    return yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))


def _events(workflow):
    """Return the names of the events that start a workflow."""
    # YAML 1.1 reads the bare key "on" as true.
    events = _load(workflow)[True]
    return {events} if isinstance(events, str) else set(events)


def _pull_request_jobs():
    """Return (workflow file, job name) of every job a pull request can start."""
    return [
        (path.name, name)
        for path in sorted(WORKFLOWS.iterdir())
        if path.suffix in (".yml", ".yaml")
        and _events(path.name) & {"pull_request", "pull_request_target"}
        for name, job in _load(path.name)["jobs"].items()
        if job.get("if") != ONLY_ON_PUSH
    ]


def _permissions(workflow, job):
    """Return the permissions a job names, or else its workflow; None for neither."""
    config = _load(workflow)
    return config["jobs"][job].get("permissions", config.get("permissions"))


def _writes_to_a_branch(step):
    """Say whether a step uses an action or runs a command that writes to a branch."""
    text = f"{step.get('uses', '')}\n{step.get('run', '')}".replace("\\\n", " ")
    named = any(words in text.lower() for words in WRITES_TO_A_BRANCH)
    return named or GIT_PUSH.search(text) is not None


@pytest.mark.parametrize(
    "step",
    [
        {"run": "git push"},
        {"run": "git add -A && git -C . push origin HEAD"},
        {"run": "git -c user.name=ci --no-pager push"},
        {"run": "git \\\n  push --force"},
        {"run": 'git -c user.name="CI Bot" push'},
        {"run": 'git -C "${{ github.workspace }}" push'},
        {"run": "git -C ${{ github.workspace }} push"},
        {"run": "git --git-dir .git --work-tree=. push"},
        {"uses": "ad-m/github-push-action@v0.8.0"},
        {"run": "mkdocs gh-deploy --force"},
        {"uses": "stefanzweifel/git-auto-commit-action@v4"},
        {"uses": "peaceiris/actions-gh-pages@v4"},
        {"uses": "JamesIves/github-pages-deploy-action@v4"},
        {"uses": "autofix-ci/action@v1"},
        {"uses": "EndBug/add-and-commit@v9"},
        {"uses": "pre-commit-ci/lite-action@v1"},
    ],
)
def test_a_step_that_writes_to_a_branch_is_found(step):
    assert _writes_to_a_branch(step)


@pytest.mark.parametrize(
    "step",
    [
        {"run": "git stash push"},
        {"run": "git --no-pager stash push"},
        {"run": "git -C . log --grep push"},
        {"run": "git -C push status"},
        {"run": "git -c push.default=simple fetch"},
        {"run": "git --version\npush=1"},
        {"run": "git push-notes"},
        {"run": "mkdocs build --strict"},
        {"uses": "actions/checkout@v4"},
        {"uses": "pre-commit/action@v3.0.1"},
        {"uses": "docker/build-push-action@v5"},
    ],
)
def test_a_step_that_writes_to_no_branch_is_not_found(step):
    assert not _writes_to_a_branch(step)


@pytest.mark.parametrize("workflow, job", _pull_request_jobs())
def test_a_pull_requests_job_writes_to_no_branch(workflow, job):
    permissions = _permissions(workflow, job)

    if "pull_request_target" in _events(workflow):
        # Its token may write even for a pull request from a fork.
        assert permissions is not None
    assert permissions != "write-all"
    if isinstance(permissions, dict):
        assert permissions.get("contents") != "write"
    steps = _load(workflow)["jobs"][job].get("steps", [])
    assert [step for step in steps if _writes_to_a_branch(step)] == []


def test_a_pull_request_builds_the_documentation_with_a_token_that_only_reads():
    jobs = [job for workflow, job in _pull_request_jobs() if workflow == DOCS_WORKFLOW]

    assert jobs == ["doc-generation"]
    assert _permissions(DOCS_WORKFLOW, "doc-generation") == {"contents": "read"}


def test_a_push_to_production_builds_checks_and_deploys_the_documentation():
    jobs = _load(DOCS_WORKFLOW)["jobs"]
    [name] = [name for name, job in jobs.items() if job.get("if") == ONLY_ON_PUSH]
    *build, deploy = jobs[name]["steps"]

    assert _load(DOCS_WORKFLOW)[True]["push"] == {"branches": ["production"]}
    # The same build and the same strict check as on a pull request, then the site.
    assert build == jobs["doc-generation"]["steps"]
    assert any("mkdocs build --strict" in step.get("run", "") for step in build)
    assert deploy["run"] == "mkdocs gh-deploy --force --config-file mkdocs.yml"
    assert _permissions(DOCS_WORKFLOW, name) == {"contents": "write"}
