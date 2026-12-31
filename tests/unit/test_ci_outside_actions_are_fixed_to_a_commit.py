"""Two outside actions of the CI workflows are named by a commit, not by a name.

A tag or a branch can be moved to other code by whoever controls the action's
repository, and that code then runs in the next check. Version tags of both actions
were once moved to harmful code. A commit's number always names the same code.

GitHub is not asked: whether the number is a commit of the action, and of the release
its comment names, has to be checked when it is changed.

Only .github/workflows is read: an action of this repository's own, a "docker://" image
and a command are not. With neither action in use the test passes. The other actions of
the workflows still go by a tag or a branch.
"""

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

#: The actions that have to be named by a commit. GitHub ignores their case.
FIXED_ACTIONS = ("aquasecurity/trivy-action", "tj-actions/changed-files")

COMMIT = re.compile(r"[0-9a-f]{40}")


def _used(node):
    """Return the value of every "uses" key of a workflow, at any depth."""
    if isinstance(node, list):
        return [name for item in node for name in _used(item)]
    if not isinstance(node, dict):
        return []
    here = [node["uses"]] if isinstance(node.get("uses"), str) else []
    return here + [name for value in node.values() for name in _used(value)]


def _movable(text):
    """Return each use of these actions in a workflow's text that names no commit."""
    found = []
    for name in _used(yaml.safe_load(text)):
        action, _, version = name.partition("@")
        # An action in a folder of its repository has that folder after the name.
        repository = "/".join(action.lower().split("/")[:2])
        if repository in FIXED_ACTIONS and not COMMIT.fullmatch(version):
            found.append(name)
    return found


def test_each_workflow_names_these_actions_by_a_commit():
    workflows = [p for p in WORKFLOWS.iterdir() if p.suffix in (".yml", ".yaml")]
    movable = {p.name: _movable(p.read_text(encoding="utf-8")) for p in workflows}

    assert workflows
    assert {name: found for name, found in movable.items() if found} == {}


@pytest.mark.parametrize(
    "name",
    [
        "aquasecurity/trivy-action@master",
        "tj-actions/changed-files@v44",
        "tj-actions/changed-files@v47.0.6",
        "tj-actions/changed-files@9426d40",
        "tj-actions/changed-files",
        "'aquasecurity/trivy-action@master'",
        '"tj-actions/changed-files@v44"',
        "AquaSecurity/Trivy-Action@master",
        "aquasecurity/trivy-action/folder@master",
        f"aquasecurity/trivy-action@{'a' * 41}",
        "aquasecurity/trivy-action@master  # " + "a" * 40,
    ],
)
def test_a_name_that_can_be_moved_is_found(name):
    assert len(_movable(f"jobs:\n  a:\n    steps:\n    - uses: {name}\n")) == 1


@pytest.mark.parametrize(
    "name",
    [
        f"aquasecurity/trivy-action@{'a' * 40}  # v0.36.0",
        f"'tj-actions/changed-files@{'0a' * 20}'",
        "actions/checkout@v4",
        "other/changed-files@v44",
    ],
)
def test_a_commit_or_another_action_is_not_found(name):
    assert _movable(f"jobs:\n  a:\n    steps:\n    - uses: {name}\n") == []
