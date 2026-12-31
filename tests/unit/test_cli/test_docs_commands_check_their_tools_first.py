"""``panther docs build``, ``serve`` and ``deploy`` check their tools before they build.

The tools are those of the ``doc`` extra in PANTHER's pyproject.toml. Those
missing or not in a version asked for are named and installed with one pip call,
by name; PANTHER itself is not reinstalled. When pip does not bring it, a missing
tool stops the command before anything is cleared or converted, and one in
another version gives a warning.

No test installs anything: every command goes through ``run_command``, which is
replaced, and the tools are invented packages whose metadata lies in a
temporary folder on ``sys.path``.
"""

import os
import site
import sys
from importlib import metadata
from pathlib import Path

import pytest
from click.testing import CliRunner

from panther.cli.commands import docs
from panther.cli.core.main import cli
from panther.tools import build_paths

_REPO_ROOT = Path(__file__).resolve().parents[3]

_COMMANDS = ["build", "serve", "deploy"]


class Checkout:
    """A small PANTHER checkout, the packages beside it, and what the build did.

    Attributes:
        root: The checkout, which holds a rendered site of an earlier build.
        packages: The folder on ``sys.path`` that holds the invented packages.
        events: The commands run, as argument lists, and the messages shown,
            as ``(style, text)`` pairs, in one list and in order.
        pip_brings: The packages a pip call installs, as ``(name, version)``.
        pip_result: What a pip call returns, or the exception it raises.
    """

    def __init__(self, root: Path, packages: Path):
        """Write the checkout and the empty package folder."""
        self.root = root
        self.packages = packages
        self.events = []
        self.pip_brings = []
        self.pip_result = 0
        packages.mkdir()
        (root / build_paths.SITE_DIR).mkdir(parents=True)
        (root / build_paths.SITE_DIR / "index.html").write_text("earlier render\n")
        (root / "htmlcov").mkdir()
        (root / "htmlcov" / "index.html").write_text("<html>report</html>\n")
        # Marks an editable installation, so the build skips its own pip step
        (root / "panther_net.egg-info").mkdir()

    def lists(self, *tools: str, name: str = "panther-net") -> None:
        """Write a pyproject.toml whose doc extra holds ``tools``."""
        entries = "".join(f"    '{tool}',\n" for tool in tools)
        (self.root / "pyproject.toml").write_text(
            f"[project]\nname = '{name}'\n"
            f"[project.optional-dependencies]\ndoc = [\n{entries}]\n"
        )

    def installs(self, name: str, version: str | None, *requires: str) -> None:
        """Write the metadata of an installed package; None writes no version."""
        folder = self.packages / f"{name.replace('-', '_')}-1.dist-info"
        folder.mkdir(exist_ok=True)
        lines = ["Metadata-Version: 2.1", f"Name: {name}"]
        if version is not None:
            lines.append(f"Version: {version}")
        lines += [f"Requires-Dist: {requirement}" for requirement in requires]
        (folder / "METADATA").write_text("\n".join(lines) + "\n")

    def run_command(self, cmd, cwd=None):
        """Record a command; a pip call installs what the test says it does.

        A command that asks a tool for its version is told that there is none.
        """
        self.events.append(list(cmd))
        if cmd[1:4] != ["-m", "pip", "install"]:
            return int("--version" in cmd)
        if isinstance(self.pip_result, type):
            raise self.pip_result
        # Python reads a package folder again only when the folder's time has
        # changed, and a coarse clock can give both writes the same one
        later = self.packages.stat().st_mtime_ns + 10**9
        for name, version in self.pip_brings:
            self.installs(name, version)
        os.utime(self.packages, ns=(later, later))
        return self.pip_result

    @property
    def commands(self) -> list:
        """The commands run, in order."""
        return [event for event in self.events if isinstance(event, list)]

    def pip_calls(self) -> list:
        """What each pip call was asked to install."""
        return [c[4:] for c in self.commands if c[1:4] == ["-m", "pip", "install"]]

    def shown(self, style: str) -> list:
        """The texts of the messages shown in one style."""
        return [e[1] for e in self.events if isinstance(e, tuple) and e[0] == style]


@pytest.fixture
def checkout(tmp_path, monkeypatch) -> Checkout:
    """A checkout in the working directory, with every command replaced."""
    made = Checkout(tmp_path / "project", tmp_path / "packages")
    monkeypatch.syspath_prepend(made.packages)
    monkeypatch.chdir(made.root)
    monkeypatch.setattr(docs, "run_command", made.run_command)
    for style in ("warning", "error"):
        monkeypatch.setattr(
            docs,
            f"{style}_message",
            lambda text, style=style: made.events.append((style, text)),
        )
    return made


def _missing_sources(checkout: Checkout) -> int:
    """Count the build's warnings on the pages the small checkout does not hold."""
    return len([w for w in checkout.shown("warning") if w.startswith("Source file")])


def _run(command: str):
    """Run one docs command of the CLI."""
    return CliRunner().invoke(cli, ["docs", command])


@pytest.mark.parametrize("command", _COMMANDS)
def test_missing_and_old_tools_are_named_then_installed_in_one_pip_call(
    checkout, command
):
    """Both tools are named first, one pip call installs them, then the build runs.

    pip gets the list's own entries, with their extras and versions, so it
    raises an old tool to the floor. PANTHER is not among them.
    """
    checkout.lists("probe-kept", "probe-gone[more]>=1", "probe-old>=2.0.3")
    checkout.installs("probe-kept", "1.0")
    checkout.installs("probe-old", "2.0.2")
    checkout.pip_brings = [("probe-gone", "1.4"), ("probe-old", "2.0.3")]

    result = _run(command)

    assert result.exit_code == 0, result.output
    assert checkout.events[0] == (
        "warning",
        "Documentation tools missing or not in the version PANTHER asks for, "
        "installing them with pip: probe-gone[more]>=1 (not installed), "
        "probe-old>=2.0.3 (2.0.2 is installed)",
    )
    assert checkout.events[1] == [
        *[sys.executable, "-m", "pip", "install"],
        *["probe-gone[more]>=1", "probe-old>=2.0.3"],
    ]
    assert len(checkout.pip_calls()) == 1
    assert checkout.shown("error") == []
    assert len(checkout.shown("warning")) == 1 + _missing_sources(checkout)


@pytest.mark.parametrize("command", _COMMANDS)
def test_the_help_says_that_tools_are_installed_first(command):
    """Nobody should learn of the pip call from the pip call."""
    result = CliRunner().invoke(cli, ["docs", command, "--help"])

    assert "Missing or outdated documentation tools are installed with pip" in (
        " ".join(result.output.split())
    )


@pytest.mark.parametrize("command", _COMMANDS)
def test_nothing_is_installed_when_every_tool_is_as_asked(checkout, command):
    """The checks pass without a message, and without any pip call at all.

    A pre-release above the floor is new enough. For ``serve`` this also says
    that no install step comes after the build.
    """
    checkout.lists("probe-kept", "Probe_Kept.Too>=2.0.3")
    checkout.installs("probe-kept", "1.0")
    checkout.installs("probe-kept-too", "2.1.0rc1")

    result = _run(command)

    assert result.exit_code == 0, result.output
    assert checkout.pip_calls() == []
    assert len(checkout.shown("warning")) == _missing_sources(checkout)


@pytest.mark.parametrize(
    ("command", "last"),
    [("build", "build"), ("serve", "serve"), ("deploy", "gh-deploy")],
)
def test_mkdocs_runs_under_the_python_whose_packages_were_checked(
    checkout, command, last
):
    """No command relies on a ``mkdocs`` script on PATH, and none asks its version."""
    checkout.lists("probe-kept")
    checkout.installs("probe-kept", "1.0")

    result = _run(command)

    assert result.exit_code == 0, result.output
    mkdocs = [c for c in checkout.commands if "mkdocs" in c]
    assert [c[:3] for c in mkdocs] == [[sys.executable, "-m", "mkdocs"]] * len(mkdocs)
    assert [c[3] for c in mkdocs] == list(dict.fromkeys(["build", last]))


@pytest.mark.parametrize("command", _COMMANDS)
@pytest.mark.parametrize("pip_result", [1, 0], ids=["pip-fails", "pip-reports-success"])
def test_a_tool_still_missing_after_pip_stops_the_command_at_once(
    checkout, command, pip_result
):
    """Nothing runs after pip, and the site of an earlier build is still there."""
    checkout.lists("probe-gone", "probe-old>=2")
    checkout.installs("probe-old", "1.0")
    checkout.pip_result = pip_result

    result = _run(command)

    assert result.exit_code == 1, result.output
    assert len(checkout.commands) == 1, checkout.commands
    assert checkout.shown("error")[0] == (
        "Cannot build the documentation without probe-gone: still not installed "
        f"(pip exited with code {pip_result})"
    )
    assert (checkout.root / build_paths.SITE_DIR / "index.html").exists()
    assert not (checkout.root / build_paths.GENERATED_DOCS_DIR).exists()


@pytest.mark.parametrize("command", _COMMANDS)
@pytest.mark.parametrize("pip_result", [1, 0], ids=["pip-fails", "pip-reports-success"])
def test_a_tool_still_too_old_after_pip_gives_a_warning_and_the_build_goes_on(
    checkout, command, pip_result
):
    """The old tool is named again, with its version, before mkdocs runs."""
    checkout.lists("probe-old>=2.0.3")
    checkout.installs("probe-old", "2.0.2")
    checkout.pip_result = pip_result

    result = _run(command)

    assert result.exit_code == 0, result.output
    assert checkout.events[2] == (
        "warning",
        "Building with documentation tools that are not as PANTHER asks "
        f"(pip exited with code {pip_result}): probe-old>=2.0.3 (2.0.2 is installed)",
    )
    assert checkout.shown("error") == []
    assert [c for c in checkout.commands if "mkdocs" in c]


def test_a_tool_above_an_upper_bound_goes_to_pip_like_one_below_a_floor(checkout):
    """The list decides, so pip is asked for an older version."""
    checkout.lists("probe-new<5")
    checkout.installs("probe-new", "9.1")

    _run("build")

    assert checkout.events[0][1].endswith("with pip: probe-new<5 (9.1 is installed)")
    assert checkout.pip_calls() == [["probe-new<5"]]


@pytest.mark.parametrize(
    ("used", "exit_code"), [(True, 0), (False, 1), (None, 1)], ids=str
)
def test_a_user_folder_that_pip_has_just_made_counts_when_python_uses_it(
    checkout, tmp_path, monkeypatch, used, exit_code
):
    """That folder gets the tools when pip may not write to the environment's own.

    Python looks for that folder only when it starts. It does not use it at all
    in a virtual environment (False), or for another user's process (None).
    """
    user_folder = tmp_path / "user" / "site-packages"
    monkeypatch.setattr(site, "ENABLE_USER_SITE", used)
    monkeypatch.setattr(site, "getusersitepackages", lambda: str(user_folder))
    checkout.lists("probe-gone")
    checkout.pip_brings = [("probe-gone", "1.0")]

    def pip_makes_the_folder(cmd, cwd=None):
        user_folder.mkdir(parents=True, exist_ok=True)
        checkout.packages = user_folder
        return checkout.run_command(cmd, cwd)

    monkeypatch.setattr(docs, "run_command", pip_makes_the_folder)

    result = _run("build")

    assert result.exit_code == exit_code, result.output
    assert checkout.pip_calls() == [["probe-gone"]]


def test_a_user_folder_made_by_the_step_that_installs_panther_counts_too(
    checkout, tmp_path, monkeypatch
):
    """The tools that the step put there are not named, and pip runs once only."""
    user_folder = tmp_path / "user" / "site-packages"
    monkeypatch.setattr(site, "ENABLE_USER_SITE", True)
    monkeypatch.setattr(site, "getusersitepackages", lambda: str(user_folder))
    (checkout.root / "panther_net.egg-info").rmdir()
    monkeypatch.setattr(sys, "prefix", str(checkout.root / "no-environment"))
    checkout.lists("probe-gone")
    checkout.pip_brings = [("probe-gone", "1.0")]

    def pip_makes_the_folder(cmd, cwd=None):
        user_folder.mkdir(parents=True, exist_ok=True)
        checkout.packages = user_folder
        return checkout.run_command(cmd, cwd)

    monkeypatch.setattr(docs, "run_command", pip_makes_the_folder)

    result = _run("build")

    assert result.exit_code == 0, result.output
    assert checkout.pip_calls() == [[".[doc,tests,web]"]]
    assert len(checkout.shown("warning")) == _missing_sources(checkout)


@pytest.mark.parametrize("exists", [True, False], ids=["in-use", "absent"])
def test_a_user_folder_in_use_or_absent_is_not_added(
    checkout, tmp_path, monkeypatch, exists
):
    """Adding one in use would run the import lines of its .pth files again."""
    user_folder = tmp_path / "user"
    added = []
    monkeypatch.setattr(site, "ENABLE_USER_SITE", True)
    monkeypatch.setattr(site, "getusersitepackages", lambda: str(user_folder))
    monkeypatch.setattr(site, "addsitedir", added.append)
    if exists:
        user_folder.mkdir()
        monkeypatch.syspath_prepend(user_folder)
    checkout.lists("probe-gone")
    checkout.pip_brings = [("probe-gone", "1.0")]

    _run("build")

    assert checkout.pip_calls() == [["probe-gone"]]
    assert added == []


def test_ctrl_c_during_pip_cancels_the_build_before_anything_is_cleared(checkout):
    """The command ends with code 130, and the earlier site is still there."""
    checkout.lists("probe-gone")
    checkout.pip_result = KeyboardInterrupt

    result = _run("build")

    assert result.exit_code == 130, result.output
    assert len(checkout.commands) == 1, checkout.commands
    assert (checkout.root / build_paths.SITE_DIR / "index.html").exists()


def test_an_installation_that_is_not_editable_is_checked_after_its_own_pip_step(
    checkout, monkeypatch
):
    """The step installs PANTHER with its extras; only what it left out is named."""
    (checkout.root / "panther_net.egg-info").rmdir()
    monkeypatch.setattr(sys, "prefix", str(checkout.root / "no-environment"))
    checkout.lists("probe-gone", "probe-other")
    checkout.pip_brings = [("probe-other", "1.0")]

    result = _run("build")

    assert result.exit_code == 1, result.output
    assert checkout.pip_calls() == [[".[doc,tests,web]"], ["probe-gone"]]
    assert checkout.shown("warning") == [
        "Documentation tools missing or not in the version PANTHER asks for, "
        "installing them with pip: probe-gone (not installed)"
    ]


def test_an_entry_with_extras_also_needs_the_packages_they_bring(checkout):
    """A package of the asked extra that is missing or too old is named.

    A package of another extra, one for another system, those the tool needs
    without any extra and a line that is no requirement are not looked at.
    The tool itself is there, so when pip fails the build goes on with a
    warning.
    """
    checkout.lists("probe-tool[imaging]")
    checkout.installs(
        "probe-tool",
        "1.0",
        "not a requirement ><",
        "probe-plain",
        "probe-always; python_version >= '3'",
        "probe-unasked; extra == 'other'",
        "probe-elsewhere; extra == 'imaging' and sys_platform == 'nowhere'",
        "probe-pictures>=10; extra == 'imaging'",
        "probe-frames>=2; extra == 'imaging'",
    )
    checkout.installs("probe-frames", "1.0")
    checkout.pip_result = 1

    result = _run("build")

    assert result.exit_code == 0, result.output
    assert checkout.pip_calls() == [["probe-tool[imaging]"]]
    assert checkout.events[0][1].endswith(
        "probe-tool[imaging] (its probe-pictures: not installed; "
        "its probe-frames: 1.0 is installed)"
    )
    assert checkout.events[2][0] == "warning"


def test_a_tool_the_list_names_twice_over_is_judged_by_its_own_entry(checkout):
    """A package that an extra brings and the list also names is named once."""
    checkout.lists("probe-tool[python]", "probe-handler>=2.0.3")
    checkout.installs("probe-tool", "1.0", "probe-handler>=1.16; extra == 'python'")

    _run("build")

    assert checkout.pip_calls() == [["probe-handler>=2.0.3"]]


def test_a_listed_tool_is_known_by_any_spelling_of_its_name(checkout):
    """The list's floor holds for it, and not the one an extra's package asks for."""
    checkout.lists("probe-tool[python]", "Probe.Handler>=2.0.3", "probe-gone")
    checkout.installs("probe-tool", "1.0", "Probe_Handler>=3; extra == 'python'")
    checkout.installs("probe-handler", "2.0.3")

    _run("build")

    assert checkout.pip_calls() == [["probe-gone"]]


def test_markers_and_links_in_the_list(checkout):
    """An entry for another environment is skipped, and a marker never reaches pip.

    pip would ignore an entry whose marker it reads as not for it. A tool
    given by a link has no version to compare: being installed is enough.
    """
    checkout.lists(
        'probe-elsewhere; sys_platform == "nowhere"',
        'probe-here; python_version >= "3"',
        "probe-linked @ git+https://example.invalid/linked.git",
        "probe-link-gone @ https://example.invalid/gone.zip",
    )
    checkout.installs("probe-linked", "0.1.dev1+gabc")

    _run("build")

    # packaging's releases differ in the space they print before the @
    (asked,) = checkout.pip_calls()
    assert [entry.replace(" @ ", "@ ") for entry in asked] == [
        "probe-here",
        "probe-link-gone@ https://example.invalid/gone.zip",
    ]


@pytest.mark.parametrize("version", [None, "not-a-version"])
def test_a_tool_whose_version_cannot_be_read_is_named_with_or_without_a_floor(
    checkout, version
):
    """Its metadata is there, so it never stops the build."""
    checkout.lists("probe-odd>=2", "probe-odd-too")
    checkout.installs("probe-odd", version)
    checkout.installs("probe-odd-too", version)
    checkout.pip_result = 1

    result = _run("build")

    assert result.exit_code == 0, result.output
    assert checkout.pip_calls() == [["probe-odd>=2", "probe-odd-too"]]
    assert checkout.events[0][1].count("its installed version cannot be read") == 2


def test_the_empty_metadata_folder_of_a_removed_tool_does_not_pass_for_the_tool(
    checkout,
):
    """An interrupted removal can leave one behind, and pip may take it for the tool.

    pip then answers 0 and installs nothing. The command stops at once, and the
    error names the folder that has to go.
    """
    checkout.lists("probe-gone", "probe-other")
    leftover = checkout.packages / "probe_gone-1.dist-info"
    leftover.mkdir()
    (checkout.packages / "probe_unlisted-1.dist-info").mkdir()

    result = _run("build")

    assert result.exit_code == 1, result.output
    assert checkout.pip_calls() == [["probe-gone", "probe-other"]]
    assert checkout.events[0][1].endswith(
        "probe-gone (not installed), probe-other (not installed)"
    )
    assert checkout.shown("error")[0] == (
        "Cannot build the documentation without probe-gone, probe-other: still not "
        "installed (pip exited with code 0). Remove what an earlier removal left "
        f"behind first, because pip can take it for the tool: {leftover}"
    )
    assert (checkout.root / build_paths.SITE_DIR / "index.html").exists()


@pytest.mark.parametrize("damaged_first", [True, False])
@pytest.mark.parametrize(
    "content",
    [None, b"Name: probe-tool\nVersion: 9\nAuthor: Ren\xe9\n"],
    ids=["empty", "not-utf-8"],
)
def test_a_damaged_metadata_folder_beside_the_installed_tool_is_passed_over(
    checkout, tmp_path, monkeypatch, content, damaged_first
):
    """The tool is judged by the metadata that can be read, in either order.

    Two folders on ``sys.path`` fix the order in which Python finds the two.
    """
    other = tmp_path / "other-packages"
    other.mkdir()
    checkout.lists("probe-tool[more]>=2", "probe-gone")
    checkout.installs("probe-tool", "2.0", "probe-part; extra == 'more'")
    monkeypatch.syspath_prepend(other)
    if not damaged_first:
        monkeypatch.syspath_prepend(checkout.packages)
    damaged = other / "probe_tool-1.dist-info"
    damaged.mkdir()
    if content is not None:
        (damaged / "METADATA").write_bytes(content)

    _run("build")

    assert checkout.pip_calls() == [["probe-tool[more]>=2", "probe-gone"]]
    assert "probe-tool[more]>=2 (its probe-part: not installed)" in (
        checkout.events[0][1]
    )


def test_of_two_installed_versions_the_one_python_finds_first_counts(
    checkout, tmp_path, monkeypatch
):
    """It is also the one that Python imports."""
    first = tmp_path / "first-packages"
    checkout.lists("probe-old>=2")
    checkout.installs("probe-old", "2.0")
    monkeypatch.syspath_prepend(first)
    first.mkdir()
    checkout.packages = first
    checkout.installs("probe-old", "1.0")

    _run("build")

    assert checkout.events[0][1].endswith("probe-old>=2 (1.0 is installed)")


def test_metadata_that_is_not_utf_8_gives_a_warning_and_no_error(checkout):
    """An old wheel tool can have written an author's name in latin-1."""
    checkout.lists("probe-old-wheel")
    checkout.installs("probe-old-wheel", "1.0")
    (path,) = checkout.packages.glob("*/METADATA")
    path.write_bytes(path.read_bytes() + "Author: Ren\u00e9\n".encode("latin-1"))

    result = _run("build")

    assert result.exit_code == 0, result.output
    assert checkout.pip_calls() == [["probe-old-wheel"]]
    assert checkout.events[0][1].endswith(
        "probe-old-wheel (its installed version cannot be read)"
    )


@pytest.mark.parametrize(
    "error",
    [
        KeyError("Version"),
        FileNotFoundError("METADATA"),
        UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "invalid continuation byte"),
    ],
    ids=lambda error: type(error).__name__,
)
@pytest.mark.parametrize(
    ("read", "reason"),
    [
        ("version", "its installed version cannot be read"),
        ("requires", "its installed metadata cannot be read"),
    ],
)
def test_metadata_that_python_refuses_to_read_gives_a_warning_and_no_error(
    checkout, monkeypatch, read, reason, error
):
    """Newer Pythons raise where older ones return None."""

    def refuse(package):
        raise error

    monkeypatch.setattr(metadata.Distribution, read, property(refuse))
    checkout.lists("probe-tool[imaging]")
    checkout.installs("probe-tool", "1.0")
    checkout.pip_result = 1

    result = _run("build")

    assert result.exit_code == 0, result.output
    assert checkout.pip_calls() == [["probe-tool[imaging]"]]
    assert checkout.events[0][1].endswith(f"probe-tool[imaging] ({reason})")


def test_the_projects_name_is_known_by_any_spelling(checkout):
    """Python treats Panther_Net and panther-net as one package."""
    checkout.lists("probe-gone", name="Panther_Net")

    _run("build")

    assert checkout.pip_calls() == [["probe-gone"]]


def test_panther_itself_is_never_handed_to_pip(checkout):
    """An entry that names PANTHER is left out, whatever version it asks for."""
    checkout.lists("Panther_Net>=999", "probe-gone")

    _run("build")

    assert checkout.pip_calls() == [["probe-gone"]]


def _no_doc_extra(checkout: Checkout) -> None:
    """Write PANTHER's name and no list."""
    (checkout.root / "pyproject.toml").write_text("[project]\nname = 'panther-net'\n")


def _a_path(checkout: Checkout) -> None:
    """Write a list that holds a folder, which is not a requirement."""
    checkout.lists("probe-gone", "./plugins/probe")


def _another_extra(checkout: Checkout) -> None:
    """Write a list that points to more tools in another extra of PANTHER's."""
    checkout.lists("probe-gone", "Panther_Net[web]")


def _as_written(text: str):
    """Give a function that writes ``text`` below PANTHER's name."""

    def arrange(checkout: Checkout) -> None:
        (checkout.root / "pyproject.toml").write_text(
            f"[project]\nname = 'panther-net'\n{text}\n"
        )

    return arrange


@pytest.mark.parametrize(
    ("arrange", "reason"),
    [
        (_no_doc_extra, "it has no doc extra"),
        (_a_path, ""),
        (_another_extra, "its doc extra points to another extra, Panther_Net[web]"),
        (_as_written("optional-dependencies.doc = 'mkdocs'"), "not a list of strings"),
        (_as_written("optional-dependencies.doc = [1]"), "not a list of strings"),
        (_as_written("optional-dependencies = []"), "optional-dependencies is not a"),
    ],
)
def test_without_a_readable_list_nothing_is_installed_and_a_warning_says_so(
    checkout, arrange, reason
):
    """The build then goes on as it is, and never installs a part of the list."""
    arrange(checkout)

    result = _run("build")

    assert result.exit_code == 0, result.output
    assert checkout.pip_calls() == []
    assert checkout.events[0][1].startswith(
        "The documentation tools are not checked, because PANTHER's list of them "
        f"cannot be read from {checkout.root / 'pyproject.toml'}: "
    )
    assert reason in checkout.events[0][1]


def test_python_3_10_without_tomli_reads_the_list_with_pips_own_copy(
    checkout, monkeypatch
):
    """Only pytest and the like bring tomli there, and an installation may lack both."""
    pytest.importorskip("pip._vendor.tomli")
    monkeypatch.setitem(sys.modules, "tomllib", None)
    monkeypatch.setitem(sys.modules, "tomli", None)
    checkout.lists("probe-gone")

    _run("build")

    assert checkout.pip_calls() == [["probe-gone"]]


def test_the_list_is_the_doc_extra_of_panthers_own_pyproject(checkout):
    """With none of the invented packages asked for, the real list is what counts.

    The checkout gets PANTHER's own pyproject.toml, and an old
    mkdocstrings-python comes first on ``sys.path``: it is named with the
    version that keeps the Ivy tester's code out of the code reference.
    """
    (checkout.root / "pyproject.toml").write_bytes(
        (_REPO_ROOT / "pyproject.toml").read_bytes()
    )
    checkout.installs("mkdocstrings-python", "2.0.2")

    _run("build")

    assert len(checkout.pip_calls()) == 1
    assert "mkdocstrings-python>=2.0.3" in checkout.pip_calls()[0]
    assert "mkdocstrings-python>=2.0.3 (2.0.2 is installed)" in checkout.events[0][1]
