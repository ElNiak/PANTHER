"""`panther-plugin-tool check-deps` checks a manifest's external tools."""

import subprocess
import sys
from unittest.mock import patch

import pytest

from panther.tools.plugins.external_dependency_resolver import (
    ExternalDependencyResolver,
)
from panther.tools.plugins.plugin_migration_tool import create_cli

RUN = "panther.tools.plugins.external_dependency_resolver.subprocess.run"


class _Answering:
    """A ``subprocess.run`` stand-in that answers by argv and records each call.

    A command missing from ``answers`` raises FileNotFoundError, as a missing
    binary does.
    """

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        key = tuple(cmd)
        if key not in self.answers:
            raise FileNotFoundError(cmd[0])
        return subprocess.CompletedProcess(cmd, 0, stdout=self.answers[key], stderr="")


GIT = {("git", "--version"): "git version 2.39.0\n"}
COMPOSE = {("docker", "compose", "version"): "Docker Compose version v2.24.1\n"}


def _plugin(root, external_dependencies):
    plugin = root / "services" / "iut" / "p"
    plugin.mkdir(parents=True)
    lines = ["name: p", "version: 1.0.0", "type: iut", "external_dependencies:"]
    lines += [f"  - '{dep}'" for dep in external_dependencies]
    (plugin / "plugin.yaml").write_text("\n".join(lines) + "\n")
    return "services/iut/p"


def _check_deps(monkeypatch, root, plugin):
    argv = ["panther-plugin-tool", "check-deps", "--path", str(root), "--plugin"]
    monkeypatch.setattr(sys, "argv", argv + [plugin])
    create_cli()


def test_check_deps_lists_each_tool_and_exits_1_when_one_is_missing(
    tmp_path, monkeypatch, capsys
):
    plugin = _plugin(tmp_path, ["git>=2.0", "nosuchtool"])
    with patch(RUN, side_effect=_Answering(GIT)):
        with pytest.raises(SystemExit) as exit_info:
            _check_deps(monkeypatch, tmp_path, plugin)
    assert exit_info.value.code == 1
    out = capsys.readouterr().out
    assert "✓ git>=2.0: Git 2.39.0 is available" in out
    assert "✗ nosuchtool: nosuchtool is not installed or not in PATH" in out
    assert "Error checking dependencies" not in out


def test_check_deps_returns_when_every_tool_is_satisfied(tmp_path, monkeypatch, capsys):
    plugin = _plugin(tmp_path, ["git>=2.0"])
    with patch(RUN, side_effect=_Answering(GIT)):
        _check_deps(monkeypatch, tmp_path, plugin)
    out = capsys.readouterr().out
    assert "✓ git>=2.0: Git 2.39.0 is available" in out
    assert "Missing dependencies" not in out


def test_check_all_dependencies_splits_satisfied_from_missing():
    with patch(RUN, side_effect=_Answering(GIT)):
        results = ExternalDependencyResolver().check_all_dependencies(
            ["git>=2.0", "git>=99"]
        )
    assert results == {
        "satisfied": [{"dependency": "git>=2.0", "message": "Git 2.39.0 is available"}],
        "missing": [
            {
                "dependency": "git>=99",
                "message": "Git version 2.39.0 does not satisfy >=99",
            }
        ],
    }


@pytest.mark.parametrize(
    ("spec", "satisfied"), [("docker-compose>=2.0", True), ("docker-compose>=3", False)]
)
def test_docker_compose_is_probed_only_as_the_compose_plugin(spec, satisfied):
    run = _Answering(COMPOSE)
    with patch(RUN, side_effect=run):
        result, _ = ExternalDependencyResolver().check_dependency(spec)
    assert result is satisfied
    assert run.calls == [["docker", "compose", "version"]]


def test_gperf_is_checked_by_presence_whatever_the_constraint():
    with patch(RUN, side_effect=_Answering({("pprof", "--help"): "usage\n"})):
        result = ExternalDependencyResolver().check_dependency("gperf>=99")
    assert result == (True, "Google Performance Tools is available")
