"""Every command's ``--help`` keeps click's no-rewrap marker out of its output.

Click reads a paragraph that starts with the backspace character as one it
must print as written, and drops the marker. A raw docstring holds the two
characters backslash and ``b`` instead, which click prints literally and then
rewraps the example block below them. These tests walk the whole command tree
and read each command's help. They also check that every example line of a
docstring, a ``panther`` command or the ``#`` comment above one, keeps a line
of its own in the help: click rewraps each paragraph that does not start with
the marker, so an example paragraph without one runs into its neighbours.
Each featured example of the root help is parsed by click itself, as a user
would type it.
"""

import importlib
import inspect
import os
import shlex
import subprocess
import sys
from pathlib import Path

import click
import pytest
from click.core import ParameterSource
from click.testing import CliRunner

import panther
from panther.cli.core.base import FEATURED_EXAMPLE_ATTR
from panther.cli.core.main import cli
from panther.tools.plugins import plugin_creator

# Imported at collection: importing griffe asks logging.getLogger for griffe's
# logger, and PANTHER's logger factory, which patches getLogger, then attaches
# a file handler on its configured output_file. A test body that imports griffe
# late can meet an output_file an earlier test left in a deleted temporary
# directory, and that handler fails to open. Any import failure is kept for the
# griffe tests to report: raising it here would stop this module's collection.
try:
    import griffe
except Exception as error:
    griffe, _GRIFFE_ERROR = None, error
else:
    _GRIFFE_ERROR = None

# Edits waiting on these two docstrings will rewrite them, so their help is
# left out of the walk until those edits land.
_LEFT_OUT = {("config", "validate"), ("plugins",)}

# The ivy group registers only when the panther_ivy submodule is checked out.
_IVY_ROOT = Path(panther.__file__).parent.joinpath(
    "plugins", "services", "testers", "panther_ivy"
)

# Entries a folder can hold though nothing is checked out in it: Finder's
# record, git's own entry and Python's byte-code cache.
_NOT_A_CHECKOUT = (".DS_Store", ".git", "__pycache__")

# The parse_args click.Command defines, taken from the class itself: a parse
# started while another one runs then wraps it, not the other parse's recorder.
_CLICK_PARSE_ARGS = click.Command.__dict__["parse_args"]


def _ivy_checked_out(root):
    """Return whether ``root`` is a folder that holds a checked-out entry."""
    return root.is_dir() and any(
        entry.name not in _NOT_A_CHECKOUT for entry in root.iterdir()
    )


_IVY_ABSENT = not _ivy_checked_out(_IVY_ROOT)


def _require_griffe(error):
    """Skip when griffe is not installed, and fail when importing it failed.

    Only a missing griffe module skips: a missing module griffe itself imports,
    or any other failure, fails with the error importing griffe raised.
    """
    if error is None:
        return
    if isinstance(error, ModuleNotFoundError) and error.name == "griffe":
        pytest.skip("griffe, the docs toolchain's parser, is not installed")
    pytest.fail(f"importing griffe failed: {error!r}")


def _command_paths(command, path=()):
    """Yield the path of ``command`` and of every command below it."""
    yield path
    if isinstance(command, click.Group):
        for name, sub in sorted(command.commands.items()):
            yield from _command_paths(sub, path + (name,))


def _command_at(path):
    """Return the command that ``path`` names, from the root down."""
    command = cli
    for name in path:
        command = command.commands[name]
    return command


def _example_lines(command):
    """Return the docstring lines of ``command`` that are an example or its comment."""
    return [
        line.strip()
        for line in (command.help or "").splitlines()
        if line.strip().startswith(("panther ", "# "))
    ]


def _has_examples_heading(command):
    """Return whether the docstring of ``command`` opens an example block."""
    return any(
        line.strip() in ("Example:", "Examples:")
        for line in (command.help or "").splitlines()
    )


def _griffe_example_lines(doc):
    """Return the lines griffe's Google parser reads in the Examples sections."""
    return [
        line.strip()
        for section in griffe.Docstring(doc).parse(griffe.Parser.google)
        if section.kind.value == "examples"
        for _, text in section.value
        for line in text.splitlines()
    ]


def _click_path_types(command):
    """Yield the ``click.Path`` type of each parameter of ``command``'s tree."""
    for param in command.params:
        if isinstance(param.type, click.Path):
            yield param.type
    if isinstance(command, click.Group):
        for sub in command.commands.values():
            yield from _click_path_types(sub)


def _command_chain(ctx):
    """Return the command names from the root's context down to ``ctx``.

    Click's ``command_path`` also holds the argument metavars of each parent
    group, so a command below a group that takes an argument would not read
    as the path of names that leads to it.
    """
    names = []
    while ctx is not None:
        names.append(ctx.info_name)
        ctx = ctx.parent
    return " ".join(reversed(names))


def _parse_as_click(root, example):
    """Parse ``example`` as click parses it for ``root``, and run no command.

    No command or group callback runs, and no ``click.Path`` checks that its
    file exists, so an example may name a file the current folder lacks.
    Parameter callbacks still run. A usage error a command body raises is not
    seen, such as create plugin's refusal of a kind and protocol pair. The
    result is click's own and each context click parsed, the root's first.
    """
    words = shlex.split(example)
    assert words[0] == "panther", example
    contexts = []

    def recording_parse_args(self, ctx, args):
        contexts.append(ctx)
        return _CLICK_PARSE_ARGS(self, ctx, args)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(click.Command, "parse_args", recording_parse_args)
        patch.setattr(click.Command, "invoke", lambda self, ctx: None)
        for path_type in _click_path_types(root):
            patch.setattr(path_type, "exists", False)
        result = CliRunner().invoke(root, words[1:], prog_name="panther")
    return result, contexts


def _lands_under(chain, path):
    """Return whether ``chain`` is the command ``path`` names or one below.

    ``chain`` is the string of command names ``_command_chain`` returns, not
    click's ``command_path``.
    """
    attached = " ".join(("panther", *path))
    return chain == attached or chain.startswith(attached + " ")


def _eager_options(contexts):
    """Return every eager option click read from the line in ``contexts``.

    Click handles an eager option before it checks the rest of the line. The
    CLI's eager options, ``--help`` and the root's ``--version``, print and
    exit there, so an example that gives one runs no command. The list holds
    each eager option read from the line, whether or not it exits.

    Each context answers for its own command's options: a command's own
    ``--version`` that takes a value is not eager, in either the
    ``--version x`` or the ``--version=x`` form, and neither is ``--help``
    read as another option's value.
    """
    return [
        "/".join(param.opts)
        for ctx in contexts
        for param in ctx.command.get_params(ctx)
        if param.is_eager
        and ctx.get_parameter_source(param.name) is ParameterSource.COMMANDLINE
    ]


def _create_plugin_refusal(ctx):
    """Return the refusal create plugin's body gives the parameters parsed.

    That body checks the kind, the protocol and the name, against the plugins
    in this checkout, a developer's own included, so the parse alone does not.
    Return None for what it takes, and for a context of any other command. The
    mode is a checkout's, so the folder ``~/.panther/plugins`` is never read.
    """
    if ctx.command is not _command_at(("create", "plugin")):
        return None
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(plugin_creator, "is_development_mode", lambda: True)
        try:
            plugin_creator.get_plugin_destination(
                ctx.params["plugin_type"],
                ctx.params["plugin_name"],
                kind=ctx.params["kind"],
                protocol=ctx.params["protocol"],
                output_dir=ctx.params["output_dir"],
            )
        except ValueError as refusal:
            return str(refusal)
    return None


_ALL_PATHS = list(_command_paths(cli))
_PATHS = [path for path in _ALL_PATHS if path not in _LEFT_OUT]
_IDS = [" ".join(path) or "panther" for path in _PATHS]

# The real CLI's file checks, read at collection before any parse: a check a
# parse left off would otherwise be read back as the value to restore.
_REAL_EXISTS = [path_type.exists for path_type in _click_path_types(cli)]


@pytest.mark.parametrize("path", _PATHS, ids=_IDS)
def test_help_shows_no_backspace_marker(path):
    """The help prints, with neither the two-character marker nor a backspace."""
    result = CliRunner().invoke(cli, [*path, "--help"], obj={})

    assert result.exit_code == 0, result.output
    assert "Usage:" in result.output
    assert "\\b" not in result.output and "\b" not in result.output


@pytest.mark.parametrize("path", _PATHS, ids=_IDS)
def test_help_keeps_each_example_on_its_own_line(path):
    """Each example line of the docstring is a whole line of the help."""
    command = _command_at(path)
    examples = _example_lines(command)
    if _has_examples_heading(command):
        assert examples, f"{path}: an example block holds no line this check reads"

    result = CliRunner().invoke(cli, [*path, "--help"], obj={})

    lines = [line.strip() for line in result.output.splitlines()]
    assert result.exit_code == 0, result.output
    assert [line for line in examples if line not in lines] == [], result.output


def test_the_walk_reads_example_lines():
    """The example check has lines to compare, so it cannot pass on none."""
    assert sum(len(_example_lines(_command_at(path))) for path in _PATHS) > 0


def test_an_example_heading_with_no_readable_line_is_flagged():
    """An ``Example:`` block counts as a heading, and this one has no example line."""
    command = click.Command("x", help="Run.\n\n\b\nExample:\n  x --y")

    assert _has_examples_heading(command)
    assert _example_lines(command) == []


@pytest.mark.parametrize(
    "path", sorted(_LEFT_OUT), ids=[" ".join(path) for path in sorted(_LEFT_OUT)]
)
def test_each_left_out_path_still_names_a_command(path):
    """A path left out of the walk names a command the tree still has."""
    assert path in _ALL_PATHS


def test_the_walk_takes_in_the_ivy_group():
    """The ivy group is walked whenever panther_ivy is checked out."""
    if _IVY_ABSENT:
        pytest.skip(
            "the panther_ivy submodule is not checked out, so the ivy group is not "
            "registered and its help is not walked"
        )
    try:
        importlib.import_module("panther.cli.commands.ivy")
    except ImportError as error:
        pytest.fail(f"panther_ivy is checked out but the ivy command fails: {error!r}")

    assert ("ivy",) in _ALL_PATHS, (
        "panther.cli.commands.ivy imports but register_commands did not add the "
        "ivy group"
    )


@pytest.mark.parametrize(
    "names",
    [(".DS_Store",), (".git",), ("__pycache__",), (".DS_Store", ".git", "__pycache__")],
    ids=[".DS_Store", ".git", "__pycache__", "all three"],
)
def test_a_folder_holding_only_leftovers_is_not_checked_out(tmp_path, names):
    """Finder's record, git's entry and a byte-code cache are no checkout."""
    for name in names:
        (tmp_path / name).mkdir()

    assert not _ivy_checked_out(tmp_path)


def test_a_folder_holding_a_file_beside_a_leftover_is_checked_out(tmp_path):
    """A folder that holds a file of its own counts as checked out."""
    (tmp_path / ".DS_Store").touch()
    (tmp_path / "setup.py").touch()

    assert _ivy_checked_out(tmp_path)


def test_an_empty_or_missing_folder_is_not_checked_out(tmp_path):
    """Neither an empty folder nor a missing one counts as checked out."""
    assert not _ivy_checked_out(tmp_path)
    assert not _ivy_checked_out(tmp_path / "missing")


def test_the_ivy_group_keeps_an_examples_section_for_the_api_page():
    """The Google parser mkdocstrings uses reads ivy's commands as its Examples."""
    if ("ivy",) not in _ALL_PATHS:
        pytest.skip("the ivy group is not registered (see the walk's ivy test)")
    _require_griffe(_GRIFFE_ERROR)
    command = _command_at(("ivy",))
    commands = [
        line for line in _example_lines(command) if line.startswith("panther ivy ")
    ]

    found = _griffe_example_lines(inspect.getdoc(command.callback))

    assert commands, "ivy's docstring names no panther ivy command"
    assert [line for line in commands if line not in found] == [], found


def test_commands_indented_under_examples_are_read_as_examples():
    """Commands indented under ``Examples:`` are the lines griffe reads there."""
    _require_griffe(_GRIFFE_ERROR)
    doc = (
        "Run ivy.\n\nExamples:\n"
        "    panther ivy compile x.ivy\n    panther ivy list-tests\n"
    )

    assert _griffe_example_lines(doc) == [
        "panther ivy compile x.ivy",
        "panther ivy list-tests",
    ]


def test_commands_at_the_margin_are_not_read_as_examples():
    """Commands griffe reads as plain text, outside Examples, are not found."""
    _require_griffe(_GRIFFE_ERROR)
    doc = (
        "Run ivy.\n\nExamples:\n\b\n"
        "panther ivy compile x.ivy\npanther ivy list-tests\n"
    )

    assert _griffe_example_lines(doc) == []


@pytest.mark.parametrize(
    "error",
    [
        ModuleNotFoundError("No module named 'colorama'", name="colorama"),
        ImportError("cannot import name 'Docstring' from 'griffe'"),
        RuntimeError("griffe failed while importing"),
    ],
    ids=["a missing dependency", "an import error", "another error"],
)
def test_a_griffe_that_does_not_import_fails_the_griffe_tests(error):
    """Any failure to import griffe, other than its absence, is a failure."""
    with pytest.raises(pytest.fail.Exception, match="importing griffe failed"):
        _require_griffe(error)


def test_only_a_missing_griffe_skips_the_griffe_tests():
    """A missing griffe module skips, and no error lets the tests run."""
    missing = ModuleNotFoundError("No module named 'griffe'", name="griffe")

    with pytest.raises(pytest.skip.Exception, match="not installed"):
        _require_griffe(missing)
    assert _require_griffe(None) is None


# Run in a child process with a griffe that raises while it is imported: it
# imports this module from its file, then prints the error the module kept and
# what the griffe tests report with it.
_IMPORT_UNDER_A_FAILING_GRIFFE = """
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("help_test_copy", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(repr(module._GRIFFE_ERROR))
try:
    module._require_griffe(module._GRIFFE_ERROR)
except BaseException as outcome:
    print(type(outcome).__name__, outcome)
"""


def test_a_griffe_that_raises_on_import_is_kept_for_the_griffe_tests(tmp_path):
    """Importing this module survives a griffe that raises, and keeps its error."""
    shadow = tmp_path / "griffe"
    shadow.mkdir()
    (shadow / "__init__.py").write_text(
        'raise RuntimeError("griffe raised while importing")\n'
    )
    path = [str(tmp_path), *filter(None, [os.environ.get("PYTHONPATH")])]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(path)}

    done = subprocess.run(
        [sys.executable, "-c", _IMPORT_UNDER_A_FAILING_GRIFFE, __file__],
        cwd=Path(panther.__file__).parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-2:] == [
        "RuntimeError('griffe raised while importing')",
        "Failed importing griffe failed: "
        "RuntimeError('griffe raised while importing')",
    ], done.stdout


_FEATURED = [
    (path, getattr(_command_at(path), FEATURED_EXAMPLE_ATTR))
    for path in _ALL_PATHS
    if hasattr(_command_at(path), FEATURED_EXAMPLE_ATTR)
]


def test_the_root_help_has_featured_examples():
    """The featured-example check has examples to read."""
    assert _FEATURED


def _check_featured_example(root, path, example):
    """Assert that ``example`` runs a command at or below ``path`` of ``root``.

    Click parses it and lands under the command it belongs to. It gives no
    eager option, and a kind and protocol it gives create plugin are a pair
    that command takes.
    """
    result, contexts = _parse_as_click(root, example)
    chain = [_command_chain(ctx) for ctx in contexts]
    eager = _eager_options(contexts)

    assert result.exit_code == 0, f"{result.output}{result.exception!r}"
    assert eager == [], f"asks for help or the version: {eager} in {example}"
    assert _lands_under(chain[-1], path), chain
    refusal = _create_plugin_refusal(contexts[-1])
    assert refusal is None, f"create plugin refuses it: {refusal}"


@pytest.mark.parametrize("path,example", _FEATURED, ids=[e for _, e in _FEATURED])
def test_each_featured_example_names_a_command_and_its_options(path, example):
    """Click parses a featured example and lands under the command it belongs to.

    A featured example runs a command, so it asks for neither help nor the
    version, and a kind and protocol it gives create plugin are a pair that
    command takes.
    """
    _check_featured_example(cli, path, example)


@pytest.mark.parametrize(
    "path,example,reason",
    [
        (
            ("create",),
            "panther create plugin environment my_env --protocol quic",
            "create plugin refuses it",
        ),
        (("tools",), "panther tools --help bogus", "asks for help or the version"),
    ],
    ids=["a pair create plugin refuses", "an eager --help"],
)
def test_a_featured_example_that_runs_no_command_fails_the_check(path, example, reason):
    """A pair create plugin refuses, or an eager ``--help``, fails the check."""
    with pytest.raises(AssertionError, match=reason):
        _check_featured_example(cli, path, example)


def test_a_featured_example_may_give_ivys_own_version_option():
    """Ivy's commands take a ``--version`` value; an eager ``--help`` still fails."""
    if ("ivy",) not in _ALL_PATHS:
        pytest.skip("the ivy group is not registered (see the walk's ivy test)")
    example = "panther ivy list-tests --protocol quic --version rfc9000"

    _check_featured_example(cli, ("ivy",), example)
    _check_featured_example(
        cli, ("ivy",), "panther ivy list-tests --protocol quic --version=rfc9000"
    )
    with pytest.raises(AssertionError, match="asks for help or the version"):
        _check_featured_example(cli, ("ivy",), f"{example} --help")


@pytest.mark.parametrize(
    "example,eager,values",
    [
        ("panther tools --help bogus", ["--help"], {}),
        ("panther --version", ["--version"], {}),
        ("panther tools status", [], {}),
        ("panther run --config --help", [], {"config": "--help"}),
    ],
)
def test_an_example_that_asks_for_help_or_the_version_is_found(example, eager, values):
    """``--help`` and ``--version`` are found, and ``--help`` as a value is not.

    Each line must parse, since a line click refuses gives no eager option
    either. ``values`` are the options the last command received.
    """
    result, contexts = _parse_as_click(cli, example)

    assert result.exit_code == 0, f"{result.output}{result.exception!r}"
    assert _eager_options(contexts) == eager
    assert {name: contexts[-1].params.get(name) for name in values} == values


# A small tree with the real CLI's shape: the root's eager --version, and a
# command's own --version that takes a value.
_SHOW = click.Command("show", params=[click.Option(["--version"])])
_VERSIONED_ROOT = click.version_option("1.0")(
    click.Group("panther", commands=[click.Group("tool", commands=[_SHOW])])
)


@pytest.mark.parametrize(
    "example,eager",
    [
        ("panther tool show --version rfc9000", []),
        ("panther tool show --version=rfc9000", []),
        ("panther tool show --version rfc9000 --help", ["--help"]),
        ("panther --version", ["--version"]),
    ],
)
def test_a_commands_own_version_option_is_not_eager(example, eager):
    """Only the root's ``--version`` is eager; the command's takes a value."""
    result, contexts = _parse_as_click(_VERSIONED_ROOT, example)

    assert result.exit_code == 0, f"{result.output}{result.exception!r}"
    assert _eager_options(contexts) == eager


@pytest.mark.parametrize(
    "example",
    ["panther tool show --version rfc9000", "panther tool show --version=rfc9000"],
)
def test_a_featured_example_may_give_a_commands_own_version_option(example):
    """The featured check takes a command's own ``--version`` value, in either form."""
    _check_featured_example(_VERSIONED_ROOT, ("tool",), example)


@pytest.mark.parametrize(
    "example,refusal",
    [
        (
            "panther create plugin environment my_env --protocol quic",
            "A network_environment plugin takes no protocol; only an iut does",
        ),
        (
            "panther create plugin service my_tester --kind tester --protocol quic",
            "A tester plugin takes no protocol; only an iut does",
        ),
        (
            "panther create plugin service my_service --protocol tests",
            "Invalid protocol name: " + plugin_creator.skipped_folder_message("tests"),
        ),
        (
            "panther create plugin service my_service --protocol tests --output-dir x",
            None,
        ),
        ("panther create plugin service my_service --protocol quic", None),
        ("panther web --port 8080", None),
    ],
)
def test_create_plugin_refuses_a_kind_and_protocol_pair_click_parses(example, refusal):
    """Click parses each example; create plugin's own check refuses the bad pairs."""
    result, contexts = _parse_as_click(cli, example)

    assert result.exit_code == 0, f"{result.output}{result.exception!r}"
    assert _create_plugin_refusal(contexts[-1]) == refusal


@pytest.mark.parametrize(
    "example",
    [
        "panther create plugin service picoquic --protocol minip",
        "panther create plugin service picoquic --kind tester",
        "panther create plugin environment picoquic",
    ],
)
def test_an_example_that_takes_a_shipped_iuts_name_is_refused(example):
    """The name is looked up among the plugins this checkout ships, of any kind."""
    result, contexts = _parse_as_click(cli, example)

    assert result.exit_code == 0, f"{result.output}{result.exception!r}"
    assert "'picoquic' is taken by the iut plugin at " in (
        _create_plugin_refusal(contexts[-1]) or ""
    )


@pytest.mark.parametrize("name", ["bgp", "minip", "quic"])
def test_an_example_may_take_a_shipped_protocols_name(name):
    """The protocols this checkout ships leave their names free."""
    shipped = plugin_creator.CHECKOUT_PLUGIN_ROOT / "protocols" / "client_server"
    result, contexts = _parse_as_click(
        cli, f"panther create plugin service {name} --kind tester"
    )

    assert (shipped / name / f"{name}.py").is_file()
    assert result.exit_code == 0, f"{result.output}{result.exception!r}"
    assert _create_plugin_refusal(contexts[-1]) is None


# A small tree for the per-case tests: a root option, a group option and a
# command with an option and an argument that names a file which must exist.
_LEAF = click.Command(
    "leaf",
    params=[
        click.Option(["--protocol", "-p"]),
        click.Argument(["file"], type=click.Path(exists=True)),
    ],
)
_GROUP = click.Group(
    "grp",
    commands=[_LEAF],
    params=[click.Option(["--verbose", "-v"], is_flag=True)],
)
_ROOT = click.Group(
    "panther", commands=[_GROUP], params=[click.Option(["--debug/--no-debug"])]
)

# A file name no test creates, in a folder no test creates.
_MISSING_FILE = "no-such-folder/no-such-file.yaml"


@pytest.mark.parametrize(
    "example",
    [
        "panther --debug grp leaf one",
        "panther --no-debug grp leaf one",
        "panther grp leaf -pquic one",
        "panther grp leaf --help",
        "panther grp -v leaf one",
        f"panther grp leaf {_MISSING_FILE}",
    ],
)
def test_an_example_click_accepts_parses(example):
    """A root option, a ``--no-`` flag, a glued option, ``--help``, a group option.

    The last case names a file that does not exist.
    """
    result, contexts = _parse_as_click(_ROOT, example)
    chain = [_command_chain(ctx) for ctx in contexts]

    assert result.exit_code == 0, f"{result.output}{result.exception!r}"
    assert chain[-1] == "panther grp leaf", chain


@pytest.mark.parametrize(
    "example,reason",
    [
        ("panther grp -v bogus", "No such command 'bogus'"),
        ("panther grp leaf", "Missing argument 'FILE'"),
        ("panther grp leaf one two", "Got unexpected extra argument (two)"),
        # Click words it in its own way in each release
        (
            "panther grp leaf --bogus one",
            click.NoSuchOption("--bogus").format_message(),
        ),
        ("panther grp -v", "Missing command"),
    ],
)
def test_an_example_click_refuses_fails_to_parse(example, reason):
    """An unknown command or option, a missing or extra argument, no subcommand.

    Each is refused for its own reason, not for a file the argument names.
    """
    result, _ = _parse_as_click(_ROOT, example)

    assert result.exit_code == 2, f"{result.output}{result.exception!r}"
    assert reason in result.output, result.output


def test_each_path_checks_that_its_file_exists_again_after_a_parse():
    """The parse turns the file check off for itself only, and leaves it on."""
    result, _ = _parse_as_click(_ROOT, f"panther grp leaf {_MISSING_FILE}")
    _parse_as_click(cli, "panther web --port 8080")

    assert result.exit_code == 0, f"{result.output}{result.exception!r}"
    assert [path_type.exists for path_type in _click_path_types(_ROOT)] == [True]
    assert [path_type.exists for path_type in _click_path_types(cli)] == _REAL_EXISTS
    refused = CliRunner().invoke(_ROOT, ["grp", "leaf", _MISSING_FILE])
    assert refused.exit_code == 2, refused.output


def test_an_example_attached_to_another_command_does_not_land_under_it():
    """An example that runs one command does not land under another one."""
    result, contexts = _parse_as_click(cli, "panther web --port 8080")

    assert result.exit_code == 0, f"{result.output}{result.exception!r}"
    assert _lands_under(_command_chain(contexts[-1]), ("web",))
    assert not _lands_under(_command_chain(contexts[-1]), ("tools",))


def test_a_command_below_a_group_that_takes_an_argument_lands_under_it():
    """The recorded path holds command names, not a parent's argument metavar."""
    leaf = click.Command("leaf", params=[click.Argument(["name"])])
    group = click.Group("grp", commands=[leaf], params=[click.Argument(["target"])])
    root = click.Group("panther", commands=[group])

    result, contexts = _parse_as_click(root, "panther grp here leaf one")
    chain = [_command_chain(ctx) for ctx in contexts]

    assert result.exit_code == 0, f"{result.output}{result.exception!r}"
    assert chain == ["panther", "panther grp", "panther grp leaf"]
    assert _lands_under(chain[-1], ("grp", "leaf"))


def test_a_parse_started_inside_another_keeps_its_contexts_apart():
    """A parse a callback starts records only its own contexts, not the outer's."""
    inner = []

    def parse_another(ctx, param, value):
        if value is not None:
            inner.append(_parse_as_click(_ROOT, "panther grp leaf one"))
        return value

    leaf = click.Command("leaf", params=[click.Option(["--z"], callback=parse_another)])
    root = click.Group("panther", commands=[leaf])

    result, contexts = _parse_as_click(root, "panther leaf --z 1")
    [(inner_result, inner_contexts)] = inner

    assert result.exit_code == 0, f"{result.output}{result.exception!r}"
    assert inner_result.exit_code == 0, inner_result.output
    assert [_command_chain(ctx) for ctx in contexts] == ["panther", "panther leaf"]
    assert [_command_chain(ctx) for ctx in inner_contexts] == [
        "panther",
        "panther grp",
        "panther grp leaf",
    ]
