"""``panther config design`` refuses a file it cannot write before any question.

So does ``panther tutorial run configuration``, which asks the same questions.
The refusal is one line that names the path and the reason. A place that can be
written to is taken as before.
"""

import os

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.core.main import cli

FILE_NAME = "my-experiment.yaml"
WAYS = {
    "designer": ("config", "design", "-o", FILE_NAME),
    "quick": ("config", "design", "-o", FILE_NAME, "--quick"),
    "non-interactive": ("config", "design", "-o", FILE_NAME, "--non-interactive"),
    "from-file": ("config", "design", "-o", FILE_NAME, "--from-file", "base.yaml"),
    "overwrite": ("config", "design", "-o", FILE_NAME, "--overwrite"),
    "tutorial": ("tutorial", "run", "configuration"),
}
QUESTIONS = ("Overwrite?", "Test name")


@pytest.fixture
def place(tmp_path, monkeypatch):
    """Make the test's own folder the current one, with a base file in it."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "base.yaml").write_text("tests:\n  - name: FromBase\n")
    yield tmp_path
    tmp_path.chmod(0o700)


def _read_only_folder(folder):
    folder.chmod(0o500)
    if os.access(folder, os.W_OK):
        pytest.skip("this user writes into a read-only folder")


def _folder_of_that_name(folder):
    (folder / FILE_NAME).mkdir()


def _read_only_file(folder):
    file = folder / FILE_NAME
    file.write_text("mine\n")
    file.chmod(0o400)
    if os.access(file, os.W_OK):
        pytest.skip("this user writes to a read-only file")


def _link_to_itself(folder):
    (folder / FILE_NAME).symlink_to(FILE_NAME)


def _files(folder):
    return {path.name for path in folder.iterdir()}


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize(
    ("prepare", "reason"),
    [
        (_read_only_folder, "you may not write to the folder"),
        (_folder_of_that_name, "it is a folder"),
        (_read_only_file, "you may not write to this file"),
        (_link_to_itself, "symbolic links"),
    ],
    ids=["read-only-folder", "folder", "read-only-file", "link-to-itself"],
)
def test_the_refusal_comes_before_any_question(place, way, prepare, reason):
    """Every way the command writes says it at once, and writes nothing."""
    prepare(place)
    before = _files(place)

    result = CliRunner().invoke(cli, WAYS[way], input="y\n" * 20)

    assert result.exit_code == 1
    for question in QUESTIONS:
        assert question not in result.output
    (told,) = (line for line in result.output.splitlines() if "Cannot write" in line)
    assert FILE_NAME in told
    assert reason in told
    assert result.output.count("❌") == 1
    assert _files(place) == before


@pytest.mark.parametrize(
    ("output", "named"),
    [
        ("base.yaml/out.yaml", "base.yaml"),
        ("closed/new/out.yaml", "closed"),
        ("lost/out.yaml", "lost is not a folder"),
    ],
    ids=["below-a-file", "below-a-read-only-folder", "below-a-link-to-nothing"],
)
def test_the_closest_folder_that_exists_is_the_one_checked(place, output, named):
    """A missing folder is made later, so the refusal names the one above it."""
    closed = place / "closed"
    closed.mkdir()
    _read_only_folder(closed)
    (place / "lost").symlink_to("nowhere")

    result = CliRunner().invoke(cli, ["config", "design", "-o", output], input="T\n")

    assert result.exit_code == 1
    assert "Test name" not in result.output
    assert f"Cannot write {output}: " in result.output
    assert named in result.output.split(f"Cannot write {output}: ")[1]


@pytest.mark.parametrize(
    ("output", "reason"),
    [
        ("a\nb", "it is a folder"),
        ("a\nb/out.yaml", "is not a folder"),
        ("a\nb/out.yaml", "you may not write to the folder 'a\\nb'"),
    ],
    ids=["the-file", "its-folder", "its-read-only-folder"],
)
def test_the_refusal_of_a_name_with_a_line_break_is_one_line(place, output, reason):
    """Names are shown so that no control character reaches the terminal."""
    named = place / "a\nb"
    if reason == "is not a folder":
        named.write_text("mine\n")
    else:
        named.mkdir()
    if reason.startswith("you may not"):
        _read_only_folder(named)

    result = CliRunner().invoke(cli, ["config", "design", "-o", output], input="T\n")

    assert result.exit_code == 1
    assert "Test name" not in result.output
    (told,) = (line for line in result.output.splitlines() if "Cannot write" in line)
    assert told.endswith(reason)
    assert "\\n" in told


@pytest.mark.parametrize(
    "target", ["missing/out.yaml", "closed/out.yaml"], ids=["missing", "read-only"]
)
def test_a_link_to_a_new_file_needs_a_folder_that_takes_it(place, target):
    """The folder of the file the link names counts, and is not made."""
    closed = place / "closed"
    closed.mkdir()
    _read_only_folder(closed)
    (place / FILE_NAME).symlink_to(target)

    result = CliRunner().invoke(cli, WAYS["designer"], input="T\n")

    assert result.exit_code == 1
    assert "Test name" not in result.output
    assert f"Cannot write {FILE_NAME}: " in result.output


def _new_file(folder):
    return "out.yaml"


def _file_in_new_folders(folder):
    return "a/b/out.yaml"


def _link_to_a_new_file(folder):
    (folder / "link.yaml").symlink_to("out.yaml")
    return "link.yaml"


@pytest.mark.parametrize(
    "prepare", [_new_file, _file_in_new_folders, _link_to_a_new_file]
)
def test_a_new_file_is_written_where_the_folder_takes_it(place, prepare):
    """Missing folders are made, and no question on overwriting is asked."""
    output = prepare(place)

    result = CliRunner().invoke(
        cli, ["config", "design", "-o", output, "--quick"], input="T\nD\n\n"
    )

    assert result.exit_code == 0, result.output
    assert "Overwrite?" not in result.output
    (test,) = yaml.safe_load((place / output).read_text())["tests"]
    assert test["name"] == "T"


def test_a_writable_file_in_a_read_only_folder_is_replaced(place):
    """The file is written over in place, so its folder need not be writable."""
    (place / FILE_NAME).write_text("mine\n")
    _read_only_folder(place)

    result = CliRunner().invoke(cli, WAYS["quick"], input="y\nT\nD\n\n")

    assert result.exit_code == 0, result.output
    (test,) = yaml.safe_load((place / FILE_NAME).read_text())["tests"]
    assert test["name"] == "T"
