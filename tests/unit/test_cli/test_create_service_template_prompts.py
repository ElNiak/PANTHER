"""`panther create template service --interactive` prompts for the template's values."""

import json

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.core.main import cli


@pytest.fixture
def runner():
    return CliRunner()


def _template(runner, tmp_path, *options, answers=None):
    out = tmp_path / "service.out"
    result = runner.invoke(
        cli,
        ["create", "template", "service", "--output", str(out), *options],
        input=answers,
    )
    assert result.exit_code == 0, result.output
    return out.read_text(), result


def test_the_answers_fill_the_template(runner, tmp_path):
    text, result = _template(
        runner,
        tmp_path,
        "--interactive",
        answers="quic_probe\ntester\nA probe: v2, café 🔧\n",
    )

    assert "Service name" in result.output
    assert "Service type" in result.output
    loaded = yaml.safe_load(text)
    assert loaded["name"] == "quic_probe"
    assert loaded["type"] == "tester"
    assert loaded["description"] == "A probe: v2, café 🔧"


def test_empty_answers_keep_the_defaults(runner, tmp_path):
    prompted, _ = _template(runner, tmp_path, "--interactive", answers="\n\n\n")
    plain, _ = _template(runner, tmp_path)

    assert prompted == plain


def test_the_type_is_iut_or_tester(runner, tmp_path):
    text, result = _template(
        runner, tmp_path, "--interactive", answers="svc\nclient\niut\n\n"
    )

    assert "is not one of" in result.output
    assert yaml.safe_load(text)["type"] == "iut"


def test_the_minimal_template_asks_no_description(runner, tmp_path):
    text, result = _template(
        runner, tmp_path, "--interactive", "--minimal", answers="svc\ntester\n"
    )

    assert "Description" not in result.output
    assert yaml.safe_load(text) == {"name": "svc", "type": "tester"}


def test_the_answers_reach_the_json_template(runner, tmp_path):
    text, _ = _template(
        runner,
        tmp_path,
        "--interactive",
        "--format",
        "json",
        answers='svc\ntester\nSays "hi"\n',
    )

    loaded = json.loads(text)
    assert loaded["name"] == "svc"
    assert loaded["type"] == "tester"
    assert loaded["description"] == 'Says "hi"'


def test_without_interactive_nothing_is_asked(runner, tmp_path):
    text, result = _template(runner, tmp_path)

    assert "Service name" not in result.output
    assert yaml.safe_load(text)["name"] == "my_service"
