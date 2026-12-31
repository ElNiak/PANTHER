"""`panther create template environment --interactive` prompts for its values."""

import json

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.core.main import cli


@pytest.fixture
def runner():
    return CliRunner()


def _template(runner, tmp_path, *options, answers=None):
    out = tmp_path / "environment.out"
    result = runner.invoke(
        cli,
        ["create", "template", "environment", "--output", str(out), *options],
        input=answers,
    )
    assert result.exit_code == 0, result.output
    return out.read_text(), result


def test_the_answers_fill_the_template(runner, tmp_path):
    text, result = _template(
        runner,
        tmp_path,
        "--interactive",
        answers="lab_env\nexecution_environment\nRuns under: strace, café 🔧\n",
    )

    assert "Environment name" in result.output
    assert "Environment type" in result.output
    loaded = yaml.safe_load(text)
    assert loaded["name"] == "lab_env"
    assert loaded["type"] == "execution_environment"
    assert loaded["description"] == "Runs under: strace, café 🔧"
    assert loaded["resources"] == {"cpu": "1", "memory": "512Mi"}


def test_empty_answers_keep_the_defaults(runner, tmp_path):
    prompted, _ = _template(runner, tmp_path, "--interactive", answers="\n\n\n")
    plain, _ = _template(runner, tmp_path)

    assert prompted == plain


def test_the_type_is_an_environment_subtype(runner, tmp_path):
    text, result = _template(
        runner,
        tmp_path,
        "--interactive",
        answers="env\ndocker_compose\nnetwork_environment\n\n",
    )

    assert "is not one of" in result.output
    assert yaml.safe_load(text)["type"] == "network_environment"


def test_the_minimal_template_asks_no_description(runner, tmp_path):
    text, result = _template(
        runner,
        tmp_path,
        "--interactive",
        "--minimal",
        answers="env\nexecution_environment\n",
    )

    assert "Description" not in result.output
    assert yaml.safe_load(text) == {"name": "env", "type": "execution_environment"}


def test_the_answers_reach_the_json_template(runner, tmp_path):
    text, _ = _template(
        runner,
        tmp_path,
        "--interactive",
        "--format",
        "json",
        answers='env\nnetwork_environment\nSays "hi"\n',
    )

    loaded = json.loads(text)
    assert loaded["name"] == "env"
    assert loaded["type"] == "network_environment"
    assert loaded["description"] == 'Says "hi"'


def test_without_interactive_nothing_is_asked(runner, tmp_path):
    text, result = _template(runner, tmp_path)

    assert "Environment name" not in result.output
    assert yaml.safe_load(text)["name"] == "my_environment"
