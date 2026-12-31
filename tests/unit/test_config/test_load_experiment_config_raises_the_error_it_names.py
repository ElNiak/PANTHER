"""The experiment loaders raise the error their Raises sections name for a bad file.

A missing experiment file, and a path that is a directory, raise
FileNotFoundError, also when the working folder was removed; an empty file, a
file that holds only comments, and a file whose top level is not a mapping
raise ValueError. Each message names the file. ``load_experiment_config`` and
the validating loader that ``panther config validate`` calls raise the same
errors. A file YAML refuses (invalid syntax, an unknown tag), bytes that are not
UTF-8 and a value whose construction raises a ValueError, such as an impossible
date, raise the ValueError that names the file and carries the error as its
cause. Any other read failure that is neither a missing file nor a lack of
permission stays a RuntimeError. A source that is neither a path nor a mapping
raises TypeError; path text, a ``Path``, a dict, a ``UserDict`` and an object
that only acts as a mapping load alike.
"""

import logging
import os
from collections import UserDict
from pathlib import Path

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.config.core.mixins import config_loading


def load_direct(path):
    """Load ``path`` with ``load_experiment_config``."""
    return ConfigurationManager().load_experiment_config(str(path))


def load_validated(path):
    """Load ``path`` the way ``panther config validate`` does."""
    return ConfigurationManager(
        experiment_file=str(path)
    ).load_and_validate_experiment_config()


LOADERS = (
    ("load_experiment_config", load_direct),
    ("validating_loader", load_validated),
)


def missing_file(tmp_path):
    """Return a path where no file exists."""
    return tmp_path / "absent.yaml"


def directory(tmp_path):
    """Return a path that is a directory."""
    folder = tmp_path / "folder.yaml"
    folder.mkdir()
    return folder


def empty_file(tmp_path):
    """Return a file with no content."""
    path = tmp_path / "empty.yaml"
    path.write_text("")
    return path


def comments_only_file(tmp_path):
    """Return a file that holds only YAML comments."""
    path = tmp_path / "comments.yaml"
    path.write_text("# tests:\n#   - name: nothing\n")
    return path


def file_holding(text):
    """Return a maker of a file that holds ``text``."""

    def make_path(tmp_path):
        path = tmp_path / "top_level.yaml"
        path.write_text(text)
        return path

    return make_path


ROWS = (
    ("missing_file", missing_file, FileNotFoundError, "file not found"),
    ("directory", directory, FileNotFoundError, "not a file"),
    ("empty_file", empty_file, ValueError, "empty or contains only comments"),
    (
        "comments_only",
        comments_only_file,
        ValueError,
        "empty or contains only comments",
    ),
    (
        "list_top_level",
        file_holding("- tests: []\n"),
        ValueError,
        "top level must be a mapping of sections, not list",
    ),
    (
        "string_top_level",
        file_holding("just text\n"),
        ValueError,
        "top level must be a mapping of sections, not str",
    ),
    (
        "false_top_level",
        file_holding("false\n"),
        ValueError,
        "top level must be a mapping of sections, not bool",
    ),
    (
        "zero_top_level",
        file_holding("0\n"),
        ValueError,
        "top level must be a mapping of sections, not int",
    ),
)

#: A file's bytes reported as invalid YAML, and the type of the error it meets.
UNLOADABLE_FILES = (
    pytest.param(b"when: !!python/object:os.x {}\n", yaml.YAMLError, id="unknown_tag"),
    pytest.param(b"\xff", UnicodeDecodeError, id="not_utf8"),
    pytest.param(b"when: 2020-13-45\n", ValueError, id="unbuildable_date"),
)


class PathLikeOnly:
    """A path-like object that is neither text nor a ``pathlib.Path``."""

    def __init__(self, path):
        self.path = path

    def __fspath__(self):
        """Return the path's text."""
        return str(self.path)


class ActsAsMapping:
    """An object with a mapping's methods that is no ``collections.abc.Mapping``."""

    def __init__(self, values):
        self.values = values

    def __getitem__(self, key):
        """Return the value at ``key``."""
        return self.values[key]

    def __setitem__(self, key, value):
        """Set the value at ``key``."""
        self.values[key] = value

    def __contains__(self, key):
        """Return whether ``key`` has a value."""
        return key in self.values

    def keys(self):
        """Return the keys."""
        return self.values.keys()

    def get(self, key, default=None):
        """Return the value at ``key``, or ``default``."""
        return self.values.get(key, default)


class IterableActsAsMapping(ActsAsMapping):
    """An object that acts as a mapping and gives its keys when iterated."""

    def __iter__(self):
        """Iterate over the keys."""
        return iter(self.values)


class KeysOnly:
    """An object with ``keys`` but no item access."""

    def keys(self):
        """Return no key."""
        return []


#: A configuration that loads with validation on and off.
GOOD_CONFIG = """\
tests:
  - name: pair
    network_environment: {type: docker_compose}
    services:
      server:
        implementation: {name: picoquic, type: iut}
        protocol: {name: quic, version: rfc9000, role: server}
      client:
        implementation: {name: picoquic, type: iut}
        protocol: {name: quic, version: rfc9000, role: client, target: server}
"""


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
@pytest.mark.parametrize(
    ("label", "make_path", "error", "fragment"), ROWS, ids=[row[0] for row in ROWS]
)
def test_a_bad_file_raises_the_named_error(
    tmp_path, loader_name, loader, label, make_path, error, fragment
):
    path = make_path(tmp_path)
    with pytest.raises(error) as raised:
        loader(path)
    assert type(raised.value) is error
    assert fragment in str(raised.value)
    assert str(path) in str(raised.value)


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
def test_invalid_yaml_syntax_still_raises_the_value_error_naming_the_file(
    tmp_path, loader_name, loader
):
    path = tmp_path / "broken.yaml"
    path.write_text("tests: [unclosed\n")
    with pytest.raises(ValueError) as raised:
        loader(path)
    assert "Invalid YAML syntax in configuration file" in str(raised.value)
    assert str(path) in str(raised.value)
    assert isinstance(raised.value.__cause__, yaml.YAMLError)


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
@pytest.mark.parametrize(("content", "cause"), UNLOADABLE_FILES)
def test_a_file_yaml_cannot_load_is_reported_as_a_syntax_error_is(
    tmp_path, loader_name, loader, content, cause
):
    path = tmp_path / "unloadable.yaml"
    path.write_bytes(content)
    with pytest.raises(ValueError) as raised:
        loader(path)
    assert type(raised.value) is ValueError
    assert "Invalid YAML syntax in configuration file" in str(raised.value)
    assert str(path) in str(raised.value)
    assert isinstance(raised.value.__cause__, cause)
    assert str(raised.value.__cause__) in str(raised.value)


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
def test_any_other_read_failure_raises_a_runtime_error_naming_the_file(
    tmp_path, monkeypatch, loader_name, loader
):
    path = tmp_path / "unreadable.yaml"
    path.write_text("tests: []\n")

    def fail(*args, **kwargs):
        raise OSError(5, "Input/output error")

    # The loader's module reads the file with the open it finds there
    monkeypatch.setattr(config_loading, "open", fail, raising=False)
    with pytest.raises(RuntimeError) as raised:
        loader(path)
    assert "Unexpected error reading configuration file" in str(raised.value)
    assert str(path) in str(raised.value)
    assert isinstance(raised.value.__cause__, OSError)


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
def test_a_parse_that_fails_in_another_way_raises_a_runtime_error(
    tmp_path, loader_name, loader
):
    # YAML looks this text up in its table of booleans, a KeyError
    path = file_holding("when: !!bool maybe\n")(tmp_path)
    with pytest.raises(RuntimeError) as raised:
        loader(path)
    assert "Unexpected error reading configuration file" in str(raised.value)
    assert str(path) in str(raised.value)
    assert isinstance(raised.value.__cause__, KeyError)


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
def test_a_path_the_system_refuses_is_not_reported_as_invalid_yaml(
    tmp_path, loader_name, loader
):
    # Resolving this path raises a ValueError before any file is read
    path = tmp_path / "null\0byte.yaml"
    with pytest.raises((FileNotFoundError, RuntimeError)) as raised:
        loader(path)
    assert "Invalid YAML syntax" not in str(raised.value)
    assert str(path) in str(raised.value)


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
def test_a_file_removed_before_it_is_opened_raises_file_not_found(
    tmp_path, monkeypatch, loader_name, loader
):
    path = tmp_path / "removed.yaml"
    path.write_text("tests: []\n")

    def find_nothing(file, *args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", str(file))

    monkeypatch.setattr(config_loading, "open", find_nothing, raising=False)
    with pytest.raises(FileNotFoundError) as raised:
        loader(path)
    assert str(path) in str(raised.value)


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_a_missing_file_is_named_when_the_working_folder_was_removed(
    tmp_path, loader_name, loader, relative
):
    path = "absent.yaml" if relative else str(tmp_path / "absent.yaml")
    removed = tmp_path / "removed"
    removed.mkdir()
    started_in = os.getcwd()
    os.chdir(removed)
    try:
        removed.rmdir()
        with pytest.raises(FileNotFoundError) as raised:
            loader(path)
    finally:
        os.chdir(started_in)
    resolved = "<unavailable>" if relative else Path(path).resolve()
    assert str(raised.value) == (
        f"Experiment configuration file not found: {path}\n"
        "Current working directory: <unavailable>\n"
        f"Resolved path: {resolved}"
    )


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
def test_a_missing_files_message_gives_the_working_folder_and_the_links_target(
    tmp_path, monkeypatch, loader_name, loader
):
    monkeypatch.chdir(tmp_path)
    Path("link.yaml").symlink_to("target.yaml")
    with pytest.raises(FileNotFoundError) as raised:
        loader("link.yaml")
    assert str(raised.value) == (
        "Experiment configuration file not found: link.yaml\n"
        f"Current working directory: {Path.cwd()}\n"
        f"Resolved path: {tmp_path.resolve() / 'target.yaml'}"
    )


@pytest.mark.parametrize(
    ("loader_name", "loader"), LOADERS, ids=[name for name, _ in LOADERS]
)
def test_a_missing_file_is_named_when_the_working_folder_cannot_be_read(
    tmp_path, monkeypatch, loader_name, loader
):
    path = tmp_path / "absent.yaml"

    def refuse():
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as patched:
        patched.setattr(config_loading.Path, "cwd", refuse)
        with pytest.raises(FileNotFoundError) as raised:
            loader(path)
    assert str(raised.value) == (
        f"Experiment configuration file not found: {path}\n"
        "Current working directory: <unavailable>\n"
        f"Resolved path: {path.resolve()}"
    )


@pytest.mark.parametrize("validate", [True, False], ids=["validated", "unvalidated"])
@pytest.mark.parametrize(
    "make_source",
    [
        pytest.param(Path, id="path"),
        pytest.param(lambda path: yaml.safe_load(GOOD_CONFIG), id="dict"),
        pytest.param(lambda path: UserDict(yaml.safe_load(GOOD_CONFIG)), id="userdict"),
        pytest.param(
            lambda path: ActsAsMapping(yaml.safe_load(GOOD_CONFIG)),
            id="acts_as_mapping",
        ),
    ],
)
def test_each_kind_of_source_loads_what_the_paths_text_loads(
    tmp_path, make_source, validate
):
    path = tmp_path / "experiment.yaml"
    path.write_text(GOOD_CONFIG)
    from_text = ConfigurationManager().load_experiment_config(
        str(path), validate=validate
    )

    loaded = ConfigurationManager().load_experiment_config(
        make_source(path), validate=validate
    )

    assert [test.name for test in loaded.tests] == ["pair"]
    assert loaded == from_text


def test_a_source_that_only_acts_as_a_mapping_gets_no_unknown_section_warning(
    monkeypatch,
):
    warnings = []
    monkeypatch.setattr(
        logging.getLogger("panther.config"),
        "warning",
        lambda text, *values: warnings.append(text % values),
    )

    def unknown_section_warnings(make_source):
        warnings.clear()
        config = {**yaml.safe_load(GOOD_CONFIG), "observerz": {}}
        ConfigurationManager().load_experiment_config(make_source(config))
        start = "Unknown field(s) in experiment config: ['observerz']"
        return [line for line in warnings if line.startswith(start)]

    # The dict shows that the warning is seen here when it is logged
    assert len(unknown_section_warnings(dict)) == 1
    assert unknown_section_warnings(IterableActsAsMapping) == []


@pytest.mark.parametrize(
    ("make_source", "type_name"),
    [
        pytest.param(PathLikeOnly, "PathLikeOnly", id="path_like"),
        pytest.param(lambda path: [str(path)], "list", id="list"),
        pytest.param(lambda path: None, "NoneType", id="none"),
        pytest.param(lambda path: KeysOnly(), "KeysOnly", id="keys_only"),
    ],
)
def test_a_source_that_is_no_path_and_no_mapping_is_refused_by_type(
    tmp_path, make_source, type_name
):
    path = tmp_path / "experiment.yaml"
    path.write_text("tests: []\n")
    with pytest.raises(TypeError, match=f"not {type_name}$"):
        ConfigurationManager().load_experiment_config(make_source(path))
