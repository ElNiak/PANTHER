"""`config design` says what it does and refuses a --from-file it cannot extend.

The help names no validation step, since the command writes its file without
validating it. A --from-file that is not a mapping whose tests section, if any,
is a list is refused before any prompt is asked, since the designed test is
added to that list. The file written loads with every answer as it was typed,
and the preview before the save shows the designed test, not --from-file's own.
"""

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.core.main import cli

#: Longer as YAML than the 400 characters a preview of a whole file shows.
LONG_BASE = "tests:\n  - name: FromBase\n    description: {}\n".format("long " * 100)


@pytest.fixture
def runner():
    return CliRunner()


def _design(
    runner,
    out,
    name,
    description,
    server="picoquic",
    client="aioquic",
    from_file=None,
):
    """Answer every prompt of the interactive designer and save the file."""
    answers = [name, description, "docker_compose", "2", "61"]
    answers += ["quic", "rfc9000", server, client, "y"]
    base = ["--from-file", str(from_file)] if from_file else []
    result = runner.invoke(
        cli,
        ["config", "design", "--output", str(out), *base],
        input="\n".join(answers) + "\n",
    )
    assert result.exit_code == 0, result.output
    return result


def _preview(result):
    """Return what the designer printed between its preview title and the save."""
    title = "Preview of generated configuration:"
    return result.output.split(title, 1)[1].split("Save this configuration?", 1)[0]


def test_design_help_promises_no_validation_and_points_to_validate(runner):
    result = runner.invoke(cli, ["config", "design", "--help"])

    assert result.exit_code == 0, result.output
    # Click rewraps the paragraph, so compare with the line breaks undone
    text = " ".join(result.output.split())
    assert "does not validate what it writes" in text
    assert "'panther config validate'" in text
    for promise in ["Real-time validation", "Built-in validation", "template"]:
        assert promise not in text


@pytest.mark.parametrize(
    "text", ["tests:\n  a: 1\n", "tests:\n", "- a\n- b\n", "just a string\n"]
)
def test_design_refuses_a_from_file_it_cannot_add_a_test_to(runner, tmp_path, text):
    base = tmp_path / "base.yaml"
    base.write_text(text)
    out = tmp_path / "out.yaml"

    result = runner.invoke(
        cli,
        ["config", "design", "--output", str(out), "--from-file", str(base)],
        input="T\nD\n",
    )

    assert result.exit_code == 1
    # Reported once, on one line with the reason
    assert result.output.count("Error loading base configuration") == 1
    failed = [line for line in result.output.splitlines() if "failed" in line]
    assert len(failed) == 1
    assert "whose tests section, if present, is a list" in failed[0]
    assert "Test name" not in result.output
    assert not out.exists()


def test_design_adds_its_test_after_the_from_file_tests(runner, tmp_path):
    base = tmp_path / "base.yaml"
    base.write_text("tests:\n  - name: FromBase\n")
    out = tmp_path / "out.yaml"

    result = runner.invoke(
        cli,
        ["config", "design", "--output", str(out), "--from-file", str(base), "--quick"],
        input="T\nD\ndocker_compose\n",
    )

    assert result.exit_code == 0, result.output
    assert out.read_text().index("FromBase") < out.read_text().index("name: T")


@pytest.mark.parametrize("with_base", [False, True], ids=["fresh", "from-file"])
@pytest.mark.parametrize(
    ("name", "description", "server", "client"),
    [
        ('a"b', "x\\y", "picoquic", "aioquic"),
        ("a\\tb", "a: b # c", "picoquic", "aioquic"),
        ("a\x1b[Db", "word " * 60 + "end", "picoquic", "aioquic"),
        ("T", "D", "a: b", "c: d"),
        ("yes", "null", "123", "true"),
        ("a\x85b", "c", "picoquic", "aioquic"),
        ("T", "c\x85d", "picoquic", "aioquic"),
        ("T", "D", "e\x85f", "aioquic"),
        ("T", "D", "picoquic", "e\x85f"),
    ],
    ids=[
        "quote",
        "escape",
        "control",
        "colon",
        "number",
        "next-line-in-name",
        "next-line-in-description",
        "next-line-in-server",
        "next-line-in-client",
    ],
)
def test_the_designed_test_loads_with_the_answers_as_typed(
    runner, tmp_path, name, description, server, client, with_base
):
    base = tmp_path / "base.yaml"
    base.write_text("tests:\n  - name: FromBase\n")
    out = tmp_path / "out.yaml"

    from_file = base if with_base else None
    _design(runner, out, name, description, server, client, from_file)

    test = yaml.safe_load(out.read_text())["tests"][-1]
    assert (test["name"], test["description"]) == (name, description)
    services = test["services"]
    assert services["server"]["implementation"]["name"] == server
    assert services["client"]["implementation"]["name"] == client


def test_a_fresh_design_is_written_in_prompt_order_with_letters_and_long_lines_kept(
    runner, tmp_path
):
    out = tmp_path / "out.yaml"
    name, description = "\u00e9t\u00e9", "word " * 60 + "end"

    _design(runner, out, name, description)

    lines = out.read_text().splitlines()
    entry = lines[lines.index("tests:") + 1 :]
    assert entry[:2] == [f"  - name: {name}", f"    description: {description}"]
    # The keys of the test itself, four columns in
    keys = [line.split(":")[0].strip() for line in entry if line[4:5].strip()]
    assert keys == [
        "- name",
        "description",
        "network_environment",
        "iterations",
        "services",
        "steps",
    ]


def test_the_preview_shows_the_designed_test_whole_not_the_from_file_tests(
    runner, tmp_path
):
    base = tmp_path / "base.yaml"
    base.write_text(LONG_BASE)
    out = tmp_path / "out.yaml"

    preview = _preview(_design(runner, out, "NEWTEST", "D", from_file=base))

    shown, note = preview.strip("\n").rsplit("\n", 1)
    written = yaml.safe_load(out.read_text())["tests"]
    assert [test["name"] for test in written] == ["FromBase", "NEWTEST"]
    assert yaml.safe_load(shown) == written[1:]
    assert note == f"This test is added after any tests in {base}"


def test_the_preview_of_a_design_from_an_empty_file_is_of_the_file_written(
    runner, tmp_path
):
    base = tmp_path / "base.yaml"
    base.write_text("")
    out = tmp_path / "out.yaml"

    preview = _preview(_design(runner, out, "NEWTEST", "D", from_file=base))

    # Nothing is merged, so the file's own sections are new too
    assert preview.strip("\n") == out.read_text()[:400] + "..."
