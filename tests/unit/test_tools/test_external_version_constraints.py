"""An external tool's version constraint is enforced, and an unparsable one passes."""

import subprocess
from unittest.mock import patch

import pytest

from panther.tools.plugins.external_dependency_resolver import (
    ExternalDependencyResolver,
)

RUN = "panther.tools.plugins.external_dependency_resolver.subprocess.run"


def _answering(answers):
    """Return a ``subprocess.run`` stand-in that answers by argv.

    A command missing from ``answers`` raises FileNotFoundError, as a missing
    binary does.
    """

    def run(cmd, **kwargs):
        key = tuple(cmd)
        if key not in answers:
            raise FileNotFoundError(cmd[0])
        return subprocess.CompletedProcess(cmd, 0, stdout=answers[key], stderr="")

    return run


GIT = {("git", "--version"): "git version 2.39.0\n"}


def test_a_version_below_the_constraint_is_not_satisfied():
    with patch(RUN, side_effect=_answering(GIT)):
        result = ExternalDependencyResolver().check_dependency("git>=99")
    assert result == (False, "Git version 2.39.0 does not satisfy >=99")


def test_a_version_inside_the_constraint_is_satisfied():
    with patch(RUN, side_effect=_answering(GIT)):
        result = ExternalDependencyResolver().check_dependency("git>=2.0")
    assert result == (True, "Git 2.39.0 is available")


@pytest.mark.parametrize(
    ("answers", "spec"),
    [
        ({("gcc", "--version"): "gcc (GCC) 12.x\n"}, "gcc>=99"),
        (GIT, "git>=abc"),
    ],
    ids=["unparsable version", "unparsable specifier"],
)
def test_an_unparsable_constraint_counts_as_satisfied(answers, spec):
    with patch(RUN, side_effect=_answering(answers)):
        satisfied, _ = ExternalDependencyResolver().check_dependency(spec)
    assert satisfied is True
