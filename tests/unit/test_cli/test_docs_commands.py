"""The reset step of the documentation pipeline, and where it writes.

``docs/`` is a tracked corpus of plan and spec files; the pipeline's generated
output belongs somewhere else entirely. The pipeline used to delete ``docs/``
on every build, so the reset step is asserted from both directions: the corpus
survives, and the generated directory comes back removed *and* recreated,
because the copy loops downstream write straight into it.

The tests after those cover a neighbour of the docs command: the mkdocs tools
package imports without running a generator, lists its namespace and its two
tools, and nothing more, before either loads, once one has and once both
have, and each tool runs under ``python -m`` without runpy's warning.

The last tests cover the two tools the docs command runs and the reader its
copies go through: the build converts non-UTF-8 markdown in its generated
copy, never the source, and keeps Windows punctuation in its copies of
``panther/`` markdown; it converts each ``.ivy`` page from a copy outside the
panther_ivy checkout, handing the converter the copy's path as an argument,
and names each page it could not convert; ``read_md_as_utf8`` reads UTF-8 first, then
Windows-1252, whose five undefined bytes it reads as latin-1 does; and
``panther docs fix-links`` repairs broken bare-name links in the markdown that
git tracks under ``panther/``, listing by default and writing on ``--apply``.
It leaves alone link syntax in code and in HTML, a tracked symbolic link, a
file under a symbolically linked folder, and a root whose ``panther/`` is
missing, a symbolic link or holds no tracked file. Those tests import the
tools inside their bodies, so the tests above them do not depend on the tools'
names.
"""

import inspect
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from panther.cli.commands import docs
from panther.cli.commands.web import WEB_RELOAD_CHILD_ENV
from panther.cli.core.main import cli
from panther.tools import build_paths

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _seed_corpus_and_generated_output(root: Path) -> None:
    """Write one tracked-corpus file and one file in each generated directory.

    Args:
        root: Directory to treat as the project root for a reset.
    """
    (root / "docs").mkdir()
    (root / "docs" / "keep.md").write_text("tracked corpus\n")
    (root / build_paths.GENERATED_DOCS_DIR).mkdir()
    (root / build_paths.GENERATED_DOCS_DIR / "old.html").write_text("stale\n")
    (root / build_paths.SITE_DIR).mkdir()
    (root / build_paths.SITE_DIR / "index.html").write_text("stale render\n")


def test_reset_generated_output_preserves_docs(tmp_path):
    """The reset must clear generated output and leave the corpus alone.

    The third assertion is not decoration, and it is not a claim that some
    copy step downstream would crash without it — every one of them passes
    ``parents=True`` and would recreate the directory incidentally. It pins
    the postcondition to the reset itself rather than to five call sites, and
    it makes this test say what the release gate's
    ``find docs_build -type f | wc -l`` check says.
    """
    _seed_corpus_and_generated_output(tmp_path)

    docs._reset_generated_output(tmp_path)

    generated = tmp_path / build_paths.GENERATED_DOCS_DIR
    assert (tmp_path / "docs" / "keep.md").exists()
    assert not (generated / "old.html").exists()
    assert generated.is_dir() and not any(generated.iterdir())


def test_reset_generated_output_clears_the_rendered_site(tmp_path):
    """The rendered site is generated output too, and mkdocs recreates it.

    Its deletion shares a loop with the generated docs directory, so folding
    that loop into one step is exactly where it could be dropped. Asserted
    separately from the docs directory because the two are not symmetric: this
    one is removed and *not* recreated.
    """
    _seed_corpus_and_generated_output(tmp_path)

    docs._reset_generated_output(tmp_path)

    assert not (tmp_path / build_paths.SITE_DIR).exists()


def test_pipeline_reads_the_shared_directory_name():
    """One definition, reached at the point of use rather than re-spelled.

    A source scan and not an identity check: CPython interns
    identifier-shaped string constants, so ``docs.GENERATED_DOCS_DIR is
    build_paths.GENERATED_DOCS_DIR`` holds even for a module that writes the
    literal. Only the source discriminates. Scoped to the two function bodies
    so that prose elsewhere in the file cannot trip either negative needle.

    **What is pinned.** That the generated directory is reached through the
    shared name, that the pipeline does not re-spell that name as a literal,
    and that it does not name the tracked corpus instead. The last of those is
    the load-bearing one and it is not implied by the other two: restoring
    ``docs_dir = project_root / "docs"`` leaves ``GENERATED_DOCS_DIR`` present
    elsewhere in the body and introduces no ``docs_build`` literal, so a test
    carrying only the first two needles stays green while the ``docs_src``
    copy, the ``panther/**/*.md`` hierarchy and the ivy conversion all write
    into the corpus. That is an overwrite rather than a deletion, which is why
    the reset assertions above keep passing through it.

    **What is not pinned.** That the destination is *right* — only that it is
    spelled neither as a bare ``docs_build`` nor as a bare ``"docs"``. A
    corpus path reached through some third name, or assembled a character at a
    time, would pass all three needles.
    """
    bodies = inspect.getsource(docs._build_documentation) + inspect.getsource(
        docs._reset_generated_output
    )

    assert "GENERATED_DOCS_DIR" in bodies
    assert build_paths.GENERATED_DOCS_DIR not in bodies
    assert '"docs"' not in bodies, (
        "the pipeline names the tracked corpus as a directory to write into; "
        "the generated tree is what it may write to, reached through "
        "GENERATED_DOCS_DIR"
    )


def _child_python(code: str) -> subprocess.CompletedProcess:
    """Run ``code`` in a fresh interpreter that imports this checkout's panther.

    The child inherits this process's environment, with ``PYTHONPATH`` set to
    this checkout and without the reload marker: a child that imports the CLI
    module with the marker set would run the whole CLI on import.

    Args:
        code: Source passed to ``python -c``.

    Returns:
        The finished process, with text stdout and stderr.
    """
    env = {k: v for k, v in os.environ.items() if k != WEB_RELOAD_CHILD_ENV}
    env["PYTHONPATH"] = str(_REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_mkdocs_tools_package_imports_only_the_two_tools():
    """The package imports and names exactly fix_encoding and fix_markdown_links.

    Run in a fresh interpreter, because a worker's ``sys.modules`` may already
    hold ``mkdocs_gen_files`` from another test. The generator scripts run
    mkdocs-gen-files code when loaded, which outside an mkdocs build aborts
    the import, so neither they nor ``mkdocs_gen_files`` may be loaded. The
    two tools must be reachable as modules on the package itself, which is
    what the docs command imports; naming them in ``__all__`` alone does not
    load them.
    """
    code = (
        "import json, sys, types\n"
        "import panther.tools.docs_gen.mkdocs as m\n"
        "tools = {n: getattr(m, n).__name__ if isinstance(getattr(m, n, None), "
        "types.ModuleType) else None for n in "
        "('fix_encoding', 'fix_markdown_links')}\n"
        "print(json.dumps({'all': m.__all__, 'tools': tools, 'loaded': sorted(n "
        "for n in sys.modules if n == 'mkdocs_gen_files' or "
        "n.startswith('panther.tools.docs_gen.mkdocs.gen_'))}))\n"
    )

    result = _child_python(code)

    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report == {
        "all": ["fix_encoding", "fix_markdown_links"],
        "tools": {
            "fix_encoding": "panther.tools.docs_gen.mkdocs.fix_encoding",
            "fix_markdown_links": "panther.tools.docs_gen.mkdocs.fix_markdown_links",
        },
        "loaded": [],
    }


def test_mkdocs_tools_package_lists_the_two_tools_before_either_loads():
    """``dir()`` names both tools before either loads; a first read gives the module.

    The package loads its tools on first access, so introspection must still
    find them before anything has read them. Run in a fresh interpreter, so
    that no other test has loaded a tool first; ``dir()`` is read before
    either tool loads, again once ``fix_encoding`` has (as ``panther docs
    build``, ``serve`` and ``deploy`` load it; ``panther docs fix-links`` loads
    only ``fix_markdown_links``, a state this test does not read), and again
    after ``inspect.getmembers``, which reads every attribute and so loads
    ``fix_markdown_links``. Before either loads, ``dir()`` lists each name
    once, and exactly the names in the package's namespace (those set when it
    is imported, such as ``__spec__`` and ``__builtins__``, included) and the
    two tools. Once one has loaded, it lists each name once, and exactly the
    namespace, which then holds that tool, and the other tool. Once both have
    loaded, it lists each name once, and exactly the namespace, which then
    holds both tools.
    """
    code = (
        "import inspect, json, sys\n"
        "import panther.tools.docs_gen.mkdocs as m\n"
        "tools = ('fix_encoding', 'fix_markdown_links')\n"
        "before = dir(m)\n"
        "listed = [n for n in tools if n in before]\n"
        "hidden = sorted(set(vars(m)) - set(before))\n"
        "extra = sorted(set(before) - set(vars(m)))\n"
        "repeated = sorted({n for n in before if before.count(n) > 1})\n"
        "loaded = [n for n in tools if f'{m.__name__}.{n}' in sys.modules]\n"
        "first = getattr(m.fix_encoding, '__name__', None)\n"
        "one = dir(m)\n"
        "kept_one = [n for n in tools if n in vars(m)]\n"
        "differ_one = sorted(set(one) ^ (set(vars(m)) | {'fix_markdown_links'}))\n"
        "repeated_one = sorted({n for n in one if one.count(n) > 1})\n"
        "members = [n for n, _ in inspect.getmembers(m, inspect.ismodule)]\n"
        "after = dir(m)\n"
        "kept_after = [n for n in tools if n in vars(m)]\n"
        "differ_after = sorted(set(after) ^ set(vars(m)))\n"
        "repeated_after = sorted({n for n in after if after.count(n) > 1})\n"
        "print(json.dumps({'listed': listed, 'hidden': hidden, 'extra': extra, "
        "'repeated': repeated, 'loaded': loaded, 'first': first, "
        "'kept_one': kept_one, "
        "'differ_one': differ_one, 'repeated_one': repeated_one, "
        "'members': members, 'kept_after': kept_after, "
        "'differ_after': differ_after, 'repeated_after': repeated_after}))\n"
    )

    result = _child_python(code)

    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report == {
        "listed": ["fix_encoding", "fix_markdown_links"],
        "hidden": [],
        "extra": ["fix_encoding", "fix_markdown_links"],
        "repeated": [],
        "loaded": [],
        "first": "panther.tools.docs_gen.mkdocs.fix_encoding",
        "kept_one": ["fix_encoding"],
        "differ_one": [],
        "repeated_one": [],
        "members": ["fix_encoding", "fix_markdown_links"],
        "kept_after": ["fix_encoding", "fix_markdown_links"],
        "differ_after": [],
        "repeated_after": [],
    }


@pytest.mark.parametrize(
    ("tool", "exit_code", "stream", "marker"),
    [
        ("fix_encoding", 0, "stdout", "Encoding Fix Report"),
        ("fix_markdown_links", 2, "stderr", "holds no panther/ directory"),
    ],
    ids=["fix_encoding-0", "fix_markdown_links-2"],
)
def test_python_dash_m_runs_each_mkdocs_tool_without_a_runpy_warning(
    tmp_path, tool, exit_code, stream, marker
):
    """``python -m`` of either tool prints no runpy warning about sys.modules.

    runpy warns when the package it imports on the way has already loaded the
    module it is about to run as ``__main__``. The child drops any inherited
    ``PYTHONWARNINGS`` and shows every RuntimeWarning, so a runner that
    silences warnings cannot hide runpy's. The child runs in an empty folder,
    because fix_encoding converts the markdown under its working directory in
    place; there fix_encoding finds nothing to convert, prints its report and
    exits 0, and fix_markdown_links finds no ``panther/`` folder, says so and
    exits 2. The tool's own output, not its exit code, shows the tool ran: a
    module that imports cleanly but never runs its ``main()`` also exits 0.
    """
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in (WEB_RELOAD_CHILD_ENV, "PYTHONWARNINGS")
    }
    env["PYTHONPATH"] = str(_REPO_ROOT)

    result = subprocess.run(
        [
            sys.executable,
            "-W",
            "always::RuntimeWarning",
            "-m",
            f"panther.tools.docs_gen.mkdocs.{tool}",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert "RuntimeWarning" not in result.stderr, result.stderr
    assert "found in sys.modules" not in result.stderr, result.stderr
    assert marker in getattr(result, stream), result.stdout + result.stderr
    assert result.returncode == exit_code, result.stdout + result.stderr


# French prose in cp1252, which the installed chardet detects as Windows-1252,
# so the converted text matches the original. English samples vary by
# content: most are detected as Windows-1252, but a short one came back as
# MacRoman, which decodes to different text.
_CP1252_TEXT = (
    "Le système télécharge les données régulièrement et vérifie la cohérence "
    "des résultats avant de générer les pages. "
) * 3


def test_fix_tree_encoding_converts_cp1252_and_leaves_utf8_alone(tmp_path):
    """A cp1252 file comes back as the same text in UTF-8; UTF-8 files keep their bytes.

    The converted file is compared by its decoded text, so a wrong guess of the
    source encoding (which would still produce valid UTF-8) fails the test.
    """
    from panther.tools.docs_gen.mkdocs.fix_encoding import fix_tree_encoding

    latin = tmp_path / "latin.md"
    latin.write_bytes(_CP1252_TEXT.encode("cp1252"))
    utf8 = tmp_path / "nested" / "utf8.md"
    utf8.parent.mkdir()
    utf8_bytes = "Déjà UTF-8: ✓ — café\n".encode("utf-8")
    utf8.write_bytes(utf8_bytes)

    checked, fixed, errors = fix_tree_encoding(tmp_path)

    assert latin.read_bytes().decode("utf-8") == _CP1252_TEXT
    assert utf8.read_bytes() == utf8_bytes
    assert sorted(checked) == sorted([latin, utf8])
    assert [path for path, _encoding, _confidence in fixed] == [latin]
    assert errors == []


def test_docs_build_converts_the_generated_copy_and_not_the_source(
    tmp_path, monkeypatch
):
    """``panther docs build`` writes UTF-8 into its generated copy of docs_src/.

    Every external command the build runs goes through ``run_command``, which
    is replaced; an existing coverage report skips the coverage step. The
    source file under docs_src/ must keep its cp1252 bytes.
    """
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'panther-net'\n")
    source = tmp_path / "docs_src" / "x.md"
    source.parent.mkdir()
    source.write_bytes(_CP1252_TEXT.encode("cp1252"))
    (tmp_path / "htmlcov").mkdir()
    (tmp_path / "htmlcov" / "index.html").write_text("<html>report</html>\n")
    commands = []
    monkeypatch.setattr(
        docs, "run_command", lambda cmd, cwd=None: commands.append(cmd) or 0
    )
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["docs", "build"])

    assert result.exit_code == 0, result.output
    assert commands[-1][1:4] == ["-m", "mkdocs", "build"]
    copy = tmp_path / build_paths.GENERATED_DOCS_DIR / "x.md"
    assert copy.read_bytes().decode("utf-8") == _CP1252_TEXT
    assert source.read_bytes() == _CP1252_TEXT.encode("cp1252")


# Windows punctuation sits in cp1252's bytes 0x80-0x9F, which latin-1 reads
# as invisible control characters.
_CP1252_PUNCTUATION_TEXT = "“Bonjour” — c’est l’été…\n"


def test_docs_build_keeps_cp1252_punctuation_in_the_panther_copy(tmp_path, monkeypatch):
    """The build's copy of a cp1252 file under panther/ keeps its punctuation.

    The panther/ copies are decoded as they are written rather than converted
    afterwards, so their curly quotes, dashes and apostrophes must come out as
    the same characters in UTF-8. The source keeps its cp1252 bytes.
    """
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'panther-net'\n")
    source = tmp_path / "panther" / "x.md"
    source.parent.mkdir()
    source.write_bytes(_CP1252_PUNCTUATION_TEXT.encode("cp1252"))
    (tmp_path / "htmlcov").mkdir()
    (tmp_path / "htmlcov" / "index.html").write_text("<html>report</html>\n")
    monkeypatch.setattr(docs, "run_command", lambda cmd, cwd=None: 0)
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["docs", "build"])

    assert result.exit_code == 0, result.output
    copy = tmp_path / build_paths.GENERATED_DOCS_DIR / "panther" / "x.md"
    assert copy.read_bytes().decode("utf-8") == _CP1252_PUNCTUATION_TEXT
    assert source.read_bytes() == _CP1252_PUNCTUATION_TEXT.encode("cp1252")


_IVY_TREE = Path("panther", "plugins", "services", "testers", "panther_ivy")

# Writes its page beside the file it is given, under the same name with .md,
# as the Ivy converter does.
_CONVERTER_STAND_IN = (
    "import sys\n"
    "\n"
    "\n"
    "def main():\n"
    "    name = sys.argv[1]\n"
    "    with open(name) as source:\n"
    "        text = source.read()\n"
    "    with open(name[:-3] + 'md', 'w') as page:\n"
    "        page.write('converted: ' + text)\n"
)

_IVY_SOURCE_TEXT = "#lang ivy1.7\n# a model\n"
# The page of that source: what the stand-in makes of the prepared copy, kept
# out of the search.
_IVY_PAGE_TEXT = "---\nsearch:\n  exclude: true\n---\n\nconverted: #lang\n# a model\n"


def _ivy_project(root: Path, name: str, beside: str | None = None) -> Path:
    """Write a project whose panther_ivy checkout holds one .ivy source.

    The checkout also holds a stand-in for the converter, and the project an
    existing coverage report, so the build skips its coverage step.

    Args:
        root: The empty project directory.
        name: The source's file name.
        beside: Text of a .md beside the source, as panther_ivy tracks for some
            of its models; None writes none.

    Returns:
        The .ivy source.
    """
    (root / "pyproject.toml").write_text("[project]\nname = 'panther-net'\n")
    ivy_tree = root / _IVY_TREE
    (ivy_tree / "ivy").mkdir(parents=True)
    (ivy_tree / "ivy" / "ivy_to_md.py").write_text(_CONVERTER_STAND_IN)
    source = ivy_tree / "proto" / name
    source.parent.mkdir()
    source.write_text(_IVY_SOURCE_TEXT)
    if beside is not None:
        source.with_suffix(".md").write_text(beside)
    (root / "htmlcov").mkdir()
    (root / "htmlcov" / "index.html").write_text("<html>report</html>\n")
    return source


def _is_conversion(cmd) -> bool:
    """Say whether ``cmd`` is the build's run of the Ivy converter.

    Args:
        cmd: A command the build hands to ``run_command``.

    Returns:
        True for a ``python -c`` command whose code runs the converter.
    """
    return len(cmd) > 2 and cmd[1] == "-c" and "ivy_to_md" in cmd[2]


def _converter_in_a_child(root: Path, calls: list):
    """Return a ``run_command`` that runs each conversion in a real child.

    The child gets no import path to the project's panther_ivy checkout, as in
    an environment where ivy is not installed; every other command is skipped
    as a success.

    Args:
        root: The project directory.
        calls: Receives each conversion command.

    Returns:
        A stand-in for ``run_command``, taking ``(cmd, cwd=None)``.
    """
    env = {k: v for k, v in os.environ.items() if k != WEB_RELOAD_CHILD_ENV}
    env.pop("PYTHONPATH", None)

    def run_command(cmd, cwd=None):
        if not _is_conversion(cmd):
            return 0
        calls.append(list(cmd))
        return subprocess.run(cmd, cwd=cwd, env=env, timeout=120).returncode

    return run_command


def test_docs_build_hands_the_ivy_converter_a_path_holding_a_quote(
    tmp_path, monkeypatch
):
    """A quote in an .ivy file's name reaches the converter inside one argument.

    The path is not written into the child's code, so the child runs, the
    converter reads the file and its page is published.
    """
    root = tmp_path / "project"
    root.mkdir()
    _ivy_project(root, "o'clock.ivy")
    calls, warnings = [], []
    monkeypatch.setattr(docs, "run_command", _converter_in_a_child(root, calls))
    monkeypatch.setattr(docs, "warning_message", warnings.append)
    monkeypatch.chdir(root)

    result = CliRunner().invoke(cli, ["docs", "build"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1, calls
    assert "o'clock" not in calls[0][2]
    assert Path(calls[0][-1]).name == "o'clock.ivy"
    page = root / build_paths.GENERATED_DOCS_DIR / _IVY_TREE / "proto" / "o'clock.md"
    assert page.read_text() == _IVY_PAGE_TEXT
    assert [w for w in warnings if "o'clock" in w] == []


def test_docs_build_converts_ivy_files_without_installing_panther_ivy(
    tmp_path, monkeypatch
):
    """The converter is run from the checkout, and pip is not asked for panther_ivy.

    Its package compiles a C library while it is installed. Where that fails,
    every page would otherwise stay as it was stored, or be missing.
    """
    root = tmp_path / "project"
    root.mkdir()
    _ivy_project(root, "a.ivy", beside="stored page\n")
    conversions, others, warnings = [], [], []
    convert = _converter_in_a_child(root, conversions)

    def run_command(cmd, cwd=None):
        if not _is_conversion(cmd):
            others.append(" ".join(map(str, cmd)))
        return convert(cmd, cwd=cwd)

    monkeypatch.setattr(docs, "run_command", run_command)
    monkeypatch.setattr(docs, "warning_message", warnings.append)
    monkeypatch.chdir(root)

    result = CliRunner().invoke(cli, ["docs", "build"])

    assert result.exit_code == 0, result.output
    assert len(conversions) == 1, conversions
    assert [c for c in others if "panther_ivy" in c] == []
    page = root / build_paths.GENERATED_DOCS_DIR / _IVY_TREE / "proto" / "a.md"
    assert page.read_text() == _IVY_PAGE_TEXT
    assert [w for w in warnings if "a.ivy" in w] == []


def test_docs_build_converts_a_copy_and_leaves_the_panther_ivy_checkout_as_it_was(
    tmp_path, monkeypatch
):
    """The converter reads a copy outside the checkout, so nothing there changes.

    The .md beside the source, as panther_ivy tracks for some of its models,
    keeps its bytes, no file appears in the checkout, and the published page
    is the fresh conversion of the source's copy.
    """
    root = tmp_path / "project"
    root.mkdir()
    _ivy_project(root, "quic.ivy", beside="tracked page\n")
    ivy_tree = root / _IVY_TREE
    before = {p: p.read_bytes() for p in sorted(ivy_tree.rglob("*")) if p.is_file()}
    calls, warnings = [], []
    monkeypatch.setattr(docs, "run_command", _converter_in_a_child(root, calls))
    monkeypatch.setattr(docs, "warning_message", warnings.append)
    monkeypatch.chdir(root)

    result = CliRunner().invoke(cli, ["docs", "build"])

    after = {p: p.read_bytes() for p in sorted(ivy_tree.rglob("*")) if p.is_file()}
    assert result.exit_code == 0, result.output
    assert len(calls) == 1, calls
    assert after == before
    copy = Path(calls[0][-1]).resolve()
    assert copy.name == "quic.ivy"
    assert not copy.is_relative_to(root.resolve())
    page = root / build_paths.GENERATED_DOCS_DIR / _IVY_TREE / "proto" / "quic.md"
    assert page.read_text() == _IVY_PAGE_TEXT
    assert [w for w in warnings if "quic" in w] == []


# Each failed conversion: the converter's exit code, whether it writes a page,
# the text of the .md beside the source (None for none) and the reason the
# warning gives.
_FAILED_CONVERSIONS = [
    (1, True, "tracked page\n", "the converter exited with code 1"),
    (0, False, "tracked page\n", "the converter wrote no page"),
    (1, False, None, "the converter exited with code 1"),
]


@pytest.mark.parametrize(
    ("exit_code", "writes_page", "beside", "reason"),
    _FAILED_CONVERSIONS,
    ids=["exits-1-with-a-partial-page", "writes-no-page", "exits-1-no-earlier-page"],
)
def test_docs_build_names_the_ivy_page_it_could_not_convert(
    tmp_path, monkeypatch, exit_code, writes_page, beside, reason
):
    """A failed conversion gives one warning naming the .ivy, and the build goes on.

    A page the converter wrote before failing is not published. The warning
    says whether an earlier page, copied from the .md beside the source, is
    still published in its place.
    """
    root = tmp_path / "project"
    root.mkdir()
    _ivy_project(root, "a.ivy", beside=beside)
    calls, warnings = [], []

    def run_command(cmd, cwd=None):
        if not _is_conversion(cmd):
            return 0
        calls.append(list(cmd))
        copy = Path(cmd[-1])
        if writes_page and copy.suffix == ".ivy":
            copy.with_suffix(".md").write_text("converted: " + copy.read_text())
        return exit_code

    monkeypatch.setattr(docs, "run_command", run_command)
    monkeypatch.setattr(docs, "warning_message", warnings.append)
    monkeypatch.chdir(root)

    result = CliRunner().invoke(cli, ["docs", "build"])

    page_rel = Path(build_paths.GENERATED_DOCS_DIR) / _IVY_TREE / "proto" / "a.md"
    if beside is None:
        fate = "it has no page in the documentation"
    else:
        fate = (
            f"the earlier page at {page_rel} is still published and may be out of date"
        )
    assert result.exit_code == 0, result.output
    assert len(calls) == 1, calls
    assert [w for w in warnings if "a.ivy" in w] == [
        f"Could not convert {_IVY_TREE / 'proto' / 'a.ivy'} to markdown "
        f"({reason}); {fate}"
    ]
    page = root / page_rel
    if beside is None:
        assert not page.exists()
    else:
        assert page.read_text() == beside


def test_docs_build_names_an_ivy_path_it_could_not_copy(tmp_path, monkeypatch):
    """A folder named like an .ivy file cannot be copied; the build says so and goes on.

    The converter is not run for it, and the .ivy file beside it is still
    converted.
    """
    root = tmp_path / "project"
    root.mkdir()
    _ivy_project(root, "a.ivy")
    (root / _IVY_TREE / "proto" / "folder.ivy").mkdir()
    calls, warnings = [], []
    monkeypatch.setattr(docs, "run_command", _converter_in_a_child(root, calls))
    monkeypatch.setattr(docs, "warning_message", warnings.append)
    monkeypatch.chdir(root)

    result = CliRunner().invoke(cli, ["docs", "build"])

    assert result.exit_code == 0, result.output
    assert [Path(cmd[-1]).name for cmd in calls] == ["a.ivy"]
    named = [w for w in warnings if "folder.ivy" in w]
    assert len(named) == 1, warnings
    assert named[0].startswith(
        f"Could not convert {_IVY_TREE / 'proto' / 'folder.ivy'} to markdown "
        "(it could not be copied: "
    )
    assert named[0].endswith("; it has no page in the documentation")
    page = root / build_paths.GENERATED_DOCS_DIR / _IVY_TREE / "proto" / "a.md"
    assert page.read_text() == _IVY_PAGE_TEXT


def test_docs_build_publishes_no_page_for_an_ivy_file_without_content(
    tmp_path, monkeypatch
):
    """A source with its first line only has no page, not even one stored beside it."""
    root = tmp_path / "project"
    root.mkdir()
    source = _ivy_project(root, "a.ivy", beside="stored page\n")
    source.write_text("#lang ivy1.7\n")
    calls, warnings = [], []
    monkeypatch.setattr(docs, "run_command", _converter_in_a_child(root, calls))
    monkeypatch.setattr(docs, "warning_message", warnings.append)
    monkeypatch.chdir(root)

    result = CliRunner().invoke(cli, ["docs", "build"])

    page = root / build_paths.GENERATED_DOCS_DIR / _IVY_TREE / "proto" / "a.md"
    assert result.exit_code == 0, result.output
    assert calls == []
    assert not page.exists()
    assert [w for w in warnings if "a.ivy" in w] == []


def test_docs_build_publishes_no_file_for_a_coding_agent(tmp_path, monkeypatch):
    """CLAUDE.md and PROJECT.md of the Ivy tester are no pages; its README is one."""
    root = tmp_path / "project"
    root.mkdir()
    source = _ivy_project(root, "a.ivy")
    for name in ("CLAUDE.md", "PROJECT.md", "README.md"):
        (source.parent / name).write_text("# Text\n")
    monkeypatch.setattr(docs, "run_command", lambda cmd, cwd=None: 0)
    monkeypatch.chdir(root)

    result = CliRunner().invoke(cli, ["docs", "build"])

    pages = root / build_paths.GENERATED_DOCS_DIR / _IVY_TREE / "proto"
    assert result.exit_code == 0, result.output
    assert (pages / "README.md").exists()
    assert not (pages / "CLAUDE.md").exists()
    assert not (pages / "PROJECT.md").exists()


def test_docs_build_leaves_out_the_stored_page_of_a_deleted_ivy_model(
    tmp_path, monkeypatch
):
    """Only a page that opens with code goes, only without a source, and by name."""
    root = tmp_path / "project"
    root.mkdir()
    source = _ivy_project(root, "a.ivy")
    models = root / _IVY_TREE / "protocol-testing" / "quic_tests"
    models.mkdir(parents=True)
    source.rename(models / "a.ivy")
    code = "\n```\ninclude order\n```\n"
    (models / "a.md").write_text(code)
    (models / "gone_test.md").write_text(code)
    (models / "hand_test.md").write_text(f"How to run it:\n{code}")
    (source.parent / "hand.md").write_text(code)
    monkeypatch.setattr(docs, "run_command", lambda cmd, cwd=None: 0)
    monkeypatch.chdir(root)

    result = CliRunner().invoke(cli, ["docs", "build"])

    pages = root / build_paths.GENERATED_DOCS_DIR / _IVY_TREE
    assert result.exit_code == 0, result.output
    assert sorted(p.relative_to(pages).as_posix() for p in pages.rglob("*.md")) == [
        "proto/hand.md",
        "protocol-testing/quic_tests/a.md",
        "protocol-testing/quic_tests/hand_test.md",
    ]
    named = [x for x in result.output.splitlines() if x.startswith("Leaving out ")]
    assert len(named) == 1, named
    assert (
        str(_IVY_TREE / "protocol-testing" / "quic_tests" / "gone_test.md") in named[0]
    )


def test_docs_build_raises_only_the_copy_of_the_installation_guide_in_the_search(
    tmp_path, monkeypatch
):
    """GitHub would show the setting above the guide, so the source has none."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'panther-net'\n")
    (tmp_path / "htmlcov").mkdir()
    (tmp_path / "htmlcov" / "index.html").write_text("<html>report</html>\n")
    for name in ("INSTALL.md", "QUICK_START.md"):
        (tmp_path / name).write_text("# Guide\n")
    monkeypatch.setattr(docs, "run_command", lambda cmd, cwd=None: 0)
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["docs", "build"])

    pages = tmp_path / build_paths.GENERATED_DOCS_DIR
    assert result.exit_code == 0, result.output
    assert (pages / "INSTALL.md").read_text() == (
        "---\nsearch:\n  boost: 2\n---\n\n# Guide\n"
    )
    assert (pages / "QUICK_START.md").read_text() == "# Guide\n"
    assert (tmp_path / "INSTALL.md").read_text() == "# Guide\n"


def test_docs_build_names_only_the_copy_of_the_ivy_manual(tmp_path, monkeypatch):
    """Its source is called "Home", as the first page of the whole site is."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'panther-net'\n")
    (tmp_path / "htmlcov").mkdir()
    (tmp_path / "htmlcov" / "index.html").write_text("<html>report</html>\n")
    text = "---\nlayout: page\ntitle: Home\n---\nText\n\ntitle: Home\n"
    manual, other = (_IVY_TREE / "doc" / name for name in ("index.md", "other.md"))
    (tmp_path / manual).parent.mkdir(parents=True)
    for page in (manual, other):
        (tmp_path / page).write_text(text)
    monkeypatch.setattr(docs, "run_command", lambda cmd, cwd=None: 0)
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["docs", "build"])

    pages = tmp_path / build_paths.GENERATED_DOCS_DIR
    assert result.exit_code == 0, result.output
    assert (pages / manual).read_text() == text.replace("Home", "Ivy Manual", 1)
    assert (pages / other).read_text() == text
    assert (tmp_path / manual).read_text() == text


def test_docs_build_keeps_the_links_and_pictures_of_the_ivy_manual(
    tmp_path, monkeypatch
):
    """Pictures are copied, and links lead to the pages the site really has.

    The manual is written for a website where each page is .html. A page that
    offers its own .ivy source gets that file, not a link to itself.
    """
    root = tmp_path / "project"
    root.mkdir()
    source = _ivy_project(root, "a.ivy")
    source.write_text("#lang ivy1.7\n# The source is [here](a.ivy), see [b](b.html)\n")
    (source.parent / "pics").mkdir()
    for name in ("one.png", "two.png", "unused.png"):
        (source.parent / "pics" / name).write_bytes(b"\x89PNG")
    (source.parent / "b.md").write_text(
        "![one](pics/one.png) ![gone](pics/gone.png)\n\n"
        '<p><img src="pics/two.png" alt="two" /></p>\n\n'
        "[a](a.html#top) [a](a.ivy) [lost](lost.html) [web](https://x.org/y.html)\n"
    )
    monkeypatch.setattr(docs, "run_command", _converter_in_a_child(root, []))
    monkeypatch.chdir(root)

    result = CliRunner().invoke(cli, ["docs", "build"])

    published = root / build_paths.GENERATED_DOCS_DIR / _IVY_TREE / "proto"
    assert result.exit_code == 0, result.output
    assert sorted(p.name for p in (published / "pics").iterdir()) == [
        "one.png",
        "two.png",
    ]
    assert (published / "b.md").read_text().splitlines() == [
        "![one](pics/one.png) gone",
        "",
        '<p><img src="pics/two.png" alt="two" /></p>',
        "",
        "[a](a.md#top) [a](a.md) lost [web](https://x.org/y.html)",
    ]
    assert "[here](a.ivy), see [b](b.md)" in (published / "a.md").read_text()
    assert (published / "a.ivy").read_bytes() == source.read_bytes()


def test_read_md_as_utf8_reads_utf8_before_cp1252(tmp_path):
    """UTF-8 text whose bytes Windows-1252 also defines comes back unchanged.

    Every byte of this sample's UTF-8 encoding is defined in Windows-1252, so
    a reader that tried Windows-1252 first would return mojibake for it.
    """
    from panther.tools.docs_gen.link_rewriting import read_md_as_utf8

    text = "café — ’x’"
    page = tmp_path / "x.md"
    page.write_bytes(text.encode("utf-8"))

    assert read_md_as_utf8(page) == text


def test_read_md_as_utf8_keeps_cp1252_punctuation(tmp_path):
    """A Windows-1252 file comes back as its original curly quotes and dash."""
    from panther.tools.docs_gen.link_rewriting import read_md_as_utf8

    text = "“a” — b’s"
    page = tmp_path / "x.md"
    page.write_bytes(text.encode("cp1252"))

    assert read_md_as_utf8(page) == text


@pytest.mark.parametrize("byte", [0x81, 0x8D, 0x8F, 0x90, 0x9D])
def test_read_md_as_utf8_reads_an_undefined_cp1252_byte_as_latin1(tmp_path, byte):
    """One byte Windows-1252 leaves undefined costs the file no punctuation.

    That byte alone is read as latin-1 reads it; the curly quotes around it
    stay curly quotes, and the read does not raise.
    """
    from panther.tools.docs_gen.link_rewriting import read_md_as_utf8

    page = tmp_path / "x.md"
    page.write_bytes("“a”".encode("cp1252") + bytes([byte]))

    assert read_md_as_utf8(page) == "“a”" + chr(byte)


@pytest.fixture
def plain_git(tmp_path, monkeypatch):
    """Keep git to the test's own tree.

    Variables such as GIT_DIR, set when the suite runs from a git hook, would
    point git at another repository; the ceiling stops git from finding a
    repository above the temporary directory.
    """
    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))


def _git(root: Path, *args: str) -> None:
    """Run one git command in ``root`` and fail the test if git fails.

    Args:
        root: The repository directory.
        *args: The git arguments.
    """
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


_LINKS = "[t](target.md) [s](sibling.md) [d](deep/target.md) [u](./target.md)\n"


def _link_tree(root: Path) -> None:
    """Write a project whose git tracks some of the markdown under panther/.

    ``panther/a.md`` holds a broken bare-name link (``target.md``, tracked one
    folder down), a link that resolves (``sibling.md``) and two broken links
    with a path separator. ``panther/vendored`` is a gitlink, as a submodule
    is, and ``panther/untracked.md`` is never added; both hold the same broken
    bare-name link, so reading either would show in the listing.

    Args:
        root: The empty project directory.
    """
    (root / "pyproject.toml").write_text("[project]\nname = 'probe'\n")
    panther_dir = root / "panther"
    (panther_dir / "sub").mkdir(parents=True)
    (panther_dir / "sub" / "target.md").write_text("# target\n")
    (panther_dir / "sibling.md").write_text("# sibling\n")
    (panther_dir / "a.md").write_text(_LINKS)
    (panther_dir / "untracked.md").write_text("[t](target.md)\n")
    (panther_dir / "vendored").mkdir()
    (panther_dir / "vendored" / "inner.md").write_text("[t](target.md)\n")
    _git(root, "init", "-q")
    _git(
        root,
        "add",
        "pyproject.toml",
        "panther/a.md",
        "panther/sibling.md",
        "panther/sub/target.md",
    )
    _git(
        root,
        "update-index",
        "--add",
        "--cacheinfo",
        "160000," + "1" * 40 + ",panther/vendored",
    )


def test_fix_links_lists_a_broken_bare_link_and_writes_nothing(
    tmp_path, monkeypatch, plain_git
):
    """The dry run lists the one rewrite, exits 1 and leaves every file as it was."""
    _link_tree(tmp_path)
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["docs", "fix-links"])

    assert result.exit_code == 1, result.output
    assert "panther/a.md" in result.output
    assert "target.md -> sub/target.md" in result.output
    assert "untracked" not in result.output
    assert "vendored" not in result.output
    assert (tmp_path / "panther" / "a.md").read_text() == _LINKS


def test_fix_links_apply_rewrites_relative_to_the_linking_file(
    tmp_path, monkeypatch, plain_git
):
    """``--apply`` rewrites only the broken bare-name link, to a path from its file.

    The resolving link and the links with a separator stay as written, and
    neither the untracked file nor the gitlinked folder's file is touched. A
    second dry run then finds nothing and exits 0.
    """
    _link_tree(tmp_path)
    monkeypatch.chdir(tmp_path)

    applied = CliRunner().invoke(cli, ["docs", "fix-links", "--apply"])
    again = CliRunner().invoke(cli, ["docs", "fix-links"])

    assert applied.exit_code == 0, applied.output
    assert (tmp_path / "panther" / "a.md").read_text() == (
        "[t](sub/target.md) [s](sibling.md) [d](deep/target.md) [u](./target.md)\n"
    )
    assert (tmp_path / "panther" / "untracked.md").read_text() == "[t](target.md)\n"
    assert (
        tmp_path / "panther" / "vendored" / "inner.md"
    ).read_text() == "[t](target.md)\n"
    assert again.exit_code == 0, again.output


def test_fix_links_outside_a_repository_exits_2(tmp_path, monkeypatch, plain_git):
    """Without a repository to list the tracked files, the command refuses.

    It names the cause and does not fall back to walking the tree: the file's
    broken bare-name link would otherwise be rewritten.
    """
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'probe'\n")
    (tmp_path / "panther" / "sub").mkdir(parents=True)
    (tmp_path / "panther" / "sub" / "target.md").write_text("# target\n")
    (tmp_path / "panther" / "a.md").write_text("[t](target.md)\n")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["docs", "fix-links", "--apply"])

    assert result.exit_code == 2, result.output
    assert "git cannot list the tracked files" in result.output
    assert "not a git repository" in result.output
    assert (tmp_path / "panther" / "a.md").read_text() == "[t](target.md)\n"


def test_fix_links_without_git_exits_2(tmp_path, monkeypatch, plain_git):
    """With no git binary on PATH, the command says so and exits 2."""
    _link_tree(tmp_path)
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["docs", "fix-links"])

    assert result.exit_code == 2, result.output
    assert "git is not installed" in result.output


def test_the_script_main_runs_the_same_repair(tmp_path, monkeypatch, plain_git):
    """The tool's own ``main()`` takes its root from the working directory.

    It lists by default (status 1) and writes only with ``--apply``, as the
    CLI command does.
    """
    from panther.tools.docs_gen.mkdocs import fix_markdown_links

    _link_tree(tmp_path)
    monkeypatch.chdir(tmp_path)

    assert fix_markdown_links.main([]) == 1
    assert (tmp_path / "panther" / "a.md").read_text() == _LINKS
    assert fix_markdown_links.main(["--apply"]) == 0
    assert "[t](sub/target.md)" in (tmp_path / "panther" / "a.md").read_text()


_NOT_LINKS = {
    "backtick-fence": "```markdown\n[x](target.md)\n```\n",
    "tilde-fence": "~~~~\n[x](target.md)\n~~~~\n",
    "list-item-fence": "1. Step\n\n    ~~~\n    [x](target.md)\n\n    ~~~\n",
    "inline-code": "Write `[x](target.md)` for a link.\n",
    "html-comment": "<!-- [x](target.md) -->\n",
}


@pytest.mark.parametrize("construct", sorted(_NOT_LINKS))
def test_fix_links_leaves_link_syntax_in_code_and_comments(
    tmp_path, monkeypatch, plain_git, construct
):
    """An example in code or a comment is not a link; the real one beside it is.

    The dry run counts one rewrite, the real link's, and ``--apply`` changes
    nothing in the example.
    """
    _link_tree(tmp_path)
    example = _NOT_LINKS[construct]
    (tmp_path / "panther" / "a.md").write_text(f"{example}\n[t](target.md)\n")
    monkeypatch.chdir(tmp_path)

    dry = CliRunner().invoke(cli, ["docs", "fix-links"])
    applied = CliRunner().invoke(cli, ["docs", "fix-links", "--apply"])

    assert dry.exit_code == 1, dry.output
    assert "1 link(s) to rewrite in 1 file(s)" in dry.output
    assert applied.exit_code == 0, applied.output
    assert (tmp_path / "panther" / "a.md").read_text() == (
        f"{example}\n[t](sub/target.md)\n"
    )


def test_fix_links_rewrites_a_link_whose_text_is_code(tmp_path, monkeypatch, plain_git):
    """Code in a link's text does not hide the link."""
    _link_tree(tmp_path)
    (tmp_path / "panther" / "a.md").write_text("[`t`](target.md)\n")
    monkeypatch.chdir(tmp_path)

    applied = CliRunner().invoke(cli, ["docs", "fix-links", "--apply"])

    assert applied.exit_code == 0, applied.output
    assert (tmp_path / "panther" / "a.md").read_text() == "[`t`](sub/target.md)\n"


# Each text holds link syntax that CommonMark does not read as a link, beside
# one real link (the last ``target.md`` but where said otherwise), and is
# written as bytes, so a CRLF text keeps its line breaks.
_ONE_REAL_LINK = {
    "backtick-before-fence": (
        "Press the ` key:\n```markdown\nUse `foo` and [x](target.md)\n```\n\n"
        "[t](target.md)\n"
    ),
    "tilde-fence-in-blockquote": "> ~~~\n> [x](target.md)\n> ~~~\n\n[t](target.md)\n",
    "crlf-lone-backtick": (
        "It costs 5` dollars\r\n\r\nUse `[x](target.md)` here\r\n\r\n"
        "[t](target.md)\r\n"
    ),
    # The real link is the first one; the second backtick opens no code span.
    "crlf-lone-backtick-before-link": "a `b\r\n\r\n[t](target.md) `c`\r\n",
    "escaped-backtick-before-code": "\\``[x](target.md)`\n\n[t](target.md)\n",
    "heading-lone-backtick": "# Title `x\n[t](target.md) `y`\n",
    "list-item-lone-backtick": "- a `x\n- [t](target.md) `y`\n",
    "pre-html-block": "<pre>\n[x](target.md)\n</pre>\n\n[t](target.md)\n",
    # The comment's line is one HTML block, the link after the comment too.
    "comment-then-link-on-its-line": (
        "<!-- `x` [x](target.md) --> [t](target.md)\n\n[r](target.md)\n"
    ),
}


def _with_real_link_fixed(text: str) -> str:
    """Return ``text`` with only its real link's target rewritten.

    Args:
        text: One of the ``_ONE_REAL_LINK`` texts.

    Returns:
        The text that ``--apply`` must leave.
    """
    if text.startswith("a `b"):
        return text.replace("[t](target.md)", "[t](sub/target.md)")
    head, _, tail = text.rpartition("(target.md)")
    return f"{head}(sub/target.md){tail}"


@pytest.mark.parametrize("construct", sorted(_ONE_REAL_LINK))
def test_fix_links_rewrites_only_what_commonmark_reads_as_a_link(
    tmp_path, monkeypatch, plain_git, construct
):
    """A lone or escaped backtick, a quoted fence or raw HTML hides no link.

    Nor does it make an example a link: the dry run counts the one real link,
    and ``--apply`` changes that target and no other byte.
    """
    _link_tree(tmp_path)
    text = _ONE_REAL_LINK[construct]
    (tmp_path / "panther" / "a.md").write_bytes(text.encode("utf-8"))
    monkeypatch.chdir(tmp_path)

    dry = CliRunner().invoke(cli, ["docs", "fix-links"])
    applied = CliRunner().invoke(cli, ["docs", "fix-links", "--apply"])

    assert dry.exit_code == 1, dry.output
    assert "1 link(s) to rewrite in 1 file(s)" in dry.output
    assert applied.exit_code == 0, applied.output
    assert (tmp_path / "panther" / "a.md").read_bytes() == _with_real_link_fixed(
        text
    ).encode("utf-8")


def test_fix_links_rewrites_links_wherever_they_sit(tmp_path, monkeypatch, plain_git):
    """Links in a quote, a list item, a heading and across lines are found.

    The file has CRLF line breaks, an ATX heading with a closing run and a
    link whose text spans two lines; only the four targets change.
    """
    _link_tree(tmp_path)
    text = (
        "> quoted [a](target.md)\r\n> more\r\n\r\n"
        "- item\r\n  [b](target.md) text\r\n\r\n"
        "## Head [c](target.md) ##\r\n\r\n"
        "[two\r\nlines](target.md)\r\n"
    )
    (tmp_path / "panther" / "a.md").write_bytes(text.encode("utf-8"))
    monkeypatch.chdir(tmp_path)

    applied = CliRunner().invoke(cli, ["docs", "fix-links", "--apply"])

    assert applied.exit_code == 0, applied.output
    assert "Rewrote 4 link(s) in 1 file(s)." in applied.output
    assert (tmp_path / "panther" / "a.md").read_bytes() == text.replace(
        "(target.md)", "(sub/target.md)"
    ).encode("utf-8")


def test_rewrite_links_is_linear_in_one_paragraph(tmp_path):
    """Code spans in one long paragraph cost time in proportion to their number.

    Four times the spans may take a little over four times as long, or up to
    a second in all; a scan that is quadratic takes about sixteen times as
    long. Each size keeps its fastest of three runs, so a busy machine does
    not decide the result.
    """
    from panther.tools.docs_gen.mkdocs.fix_markdown_links import rewrite_links

    target = tmp_path / "sub" / "target.md"
    target.parent.mkdir()
    target.write_text("# target\n")
    seconds = []
    for spans in (16000, 64000):
        md_file = tmp_path / f"spans{spans}.md"
        md_file.write_text("x `a` y " * spans + "[t](target.md)\n")
        runs = []
        for _ in range(3):
            started = time.perf_counter()
            _, changes, _ = rewrite_links(md_file, {"target.md": [target]})
            runs.append(time.perf_counter() - started)
            assert changes == [("target.md", "sub/target.md")]
        seconds.append(min(runs))

    assert seconds[1] < max(1.0, 8 * seconds[0]), seconds


def test_fix_links_never_writes_through_a_tracked_symlink(
    tmp_path, monkeypatch, plain_git
):
    """A tracked symbolic link is not read, so its target outside is never written."""
    root = tmp_path / "repo"
    root.mkdir()
    _link_tree(root)
    outside = tmp_path / "outside.md"
    outside.write_text("[x](target.md)\n")
    (root / "panther" / "link.md").symlink_to(outside)
    _git(root, "add", "panther/link.md")
    monkeypatch.chdir(root)

    dry = CliRunner().invoke(cli, ["docs", "fix-links"])
    applied = CliRunner().invoke(cli, ["docs", "fix-links", "--apply"])

    assert dry.exit_code == 1, dry.output
    assert "link.md" not in dry.output
    assert applied.exit_code == 0, applied.output
    assert outside.read_text() == "[x](target.md)\n"


def test_fix_links_without_a_panther_folder_exits_2(tmp_path, monkeypatch, plain_git):
    """A root with no panther/ is not PANTHER's, so the command refuses it."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'probe'\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "pyproject.toml")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["docs", "fix-links"])

    assert result.exit_code == 2, result.output
    assert f"Error: {tmp_path} holds no panther/ directory" in result.output


def test_fix_links_never_writes_through_a_symlinked_folder(
    tmp_path, monkeypatch, plain_git
):
    """A tracked file whose folder is now a symbolic link is not read.

    git refuses to add a path beyond a symbolic link, so the folder is made a
    link after its file is tracked; git still lists the file from its index.
    The command says it skipped the file, and lists no rewrite for it.
    """
    root = tmp_path / "repo"
    root.mkdir()
    _link_tree(root)
    (root / "panther" / "docs").mkdir()
    (root / "panther" / "docs" / "x.md").write_text("[x](target.md)\n")
    _git(root, "add", "panther/docs/x.md")
    shutil.rmtree(root / "panther" / "docs")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.md").write_text("[x](target.md)\n")
    (root / "panther" / "docs").symlink_to(outside, target_is_directory=True)
    monkeypatch.chdir(root)

    dry = CliRunner().invoke(cli, ["docs", "fix-links"])
    applied = CliRunner().invoke(cli, ["docs", "fix-links", "--apply"])

    assert dry.exit_code == 1, dry.output
    assert (
        "Warning: panther/docs/x.md lies under a symbolically linked folder, skipping"
        in dry.output
    )
    assert "panther/docs/x.md\n" not in dry.output
    assert "1 link(s) to rewrite in 1 file(s)" in dry.output
    assert applied.exit_code == 0, applied.output
    assert (outside / "x.md").read_text() == "[x](target.md)\n"


def _panther_symlink(root: Path) -> None:
    """Track ``panther`` as a symbolic link to a folder of markdown."""
    (root / "real" / "sub").mkdir(parents=True)
    (root / "real" / "sub" / "target.md").write_text("# target\n")
    (root / "real" / "a.md").write_text("[t](target.md)\n")
    (root / "panther").symlink_to("real", target_is_directory=True)
    _git(root, "add", "panther")


def _panther_gitlink(root: Path) -> None:
    """Track ``panther`` as a gitlink, as a submodule is, over a folder of markdown."""
    (root / "panther" / "sub").mkdir(parents=True)
    (root / "panther" / "sub" / "target.md").write_text("# target\n")
    (root / "panther" / "a.md").write_text("[t](target.md)\n")
    _git(
        root, "update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",panther"
    )


def _panther_empty(root: Path) -> None:
    """Leave ``panther/`` an empty folder."""
    (root / "panther").mkdir()


@pytest.mark.parametrize(
    "make_panther, message",
    [
        (_panther_symlink, "panther is a symbolic link"),
        (_panther_gitlink, "git tracks no file under"),
        (_panther_empty, "git tracks no file under"),
    ],
    ids=["symlink", "gitlink", "empty"],
)
def test_fix_links_refuses_a_panther_that_is_not_a_tracked_folder(
    tmp_path, monkeypatch, plain_git, make_panther, message
):
    """A ``panther`` that is a link, a submodule or empty is not PANTHER's source.

    The command says why and exits 2, rather than reporting a clean pass over
    no file.
    """
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'probe'\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "pyproject.toml")
    make_panther(tmp_path)
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["docs", "fix-links", "--apply"])

    assert result.exit_code == 2, result.output
    assert "Error: " in result.output
    assert message in result.output
    assert "No link to rewrite" not in result.output


def test_fix_links_help_keeps_each_example_on_its_own_line():
    """The examples sit one blank line below their heading, unwrapped and unmarked."""
    result = CliRunner().invoke(cli, ["docs", "fix-links", "--help"])

    lines = [line.strip() for line in result.output.splitlines()]
    assert result.exit_code == 0, result.output
    assert "\\b" not in result.output
    assert "Examples:" in lines, result.output
    assert lines[lines.index("Examples:") + 1 :][:3] == [
        "",
        "panther docs fix-links",
        "panther docs fix-links --apply",
    ]


def test_list_tracked_markdown_lists_a_conflicted_path_once(tmp_path, plain_git):
    """A path with three unmerged index stages is one tracked file."""
    from panther.tools.docs_gen.mkdocs.fix_markdown_links import list_tracked_markdown

    _link_tree(tmp_path)
    blob = subprocess.run(
        ["git", "rev-parse", ":panther/sub/target.md"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    stages = "".join(
        f"100644 {blob} {stage}\tpanther/sub/target.md\n" for stage in (1, 2, 3)
    )
    subprocess.run(
        ["git", "update-index", "--index-info"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        input=f"0 {'0' * 40}\tpanther/sub/target.md\n{stages}",
    )

    listed = list_tracked_markdown(tmp_path)

    assert listed == [
        tmp_path / "panther" / "a.md",
        tmp_path / "panther" / "sibling.md",
        tmp_path / "panther" / "sub" / "target.md",
    ]


def test_fix_links_sets_up_logging_like_the_other_docs_commands(
    tmp_path, monkeypatch, plain_git
):
    """The command sets up logging from the root group's flags, once."""
    from panther.cli.core import base

    calls = []
    monkeypatch.setattr(base, "setup_logging", lambda *args: calls.append(args))
    _link_tree(tmp_path)
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["--verbose", "docs", "fix-links"])

    assert result.exit_code == 1, result.output
    assert calls == [(False, True)]


def test_the_script_help_runs_with_docstrings_stripped():
    """``python -OO`` strips docstrings; the script's ``--help`` still works."""
    script = _REPO_ROOT / "panther" / "tools" / "docs_gen" / "mkdocs"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_REPO_ROOT)

    result = subprocess.run(
        [sys.executable, "-OO", str(script / "fix_markdown_links.py"), "--help"],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "--apply" in result.stdout


# Each text opens a paragraph with a line that holds only Unicode whitespace.
# Some markdown-it releases strip it from the paragraph's text while the line
# map still counts the line, others keep it, and 4.3 strips only the first of
# the two such lines in "two-lines". The real link is the last
# ``(target.md)``; the one above it sits in code or after an escape and must
# stay as written.
_SHIFTED_FIRST_LINE = {
    "no-break-space": "Intro.\n\n \na `[x](target.md)\n`[x](target.md)\n",
    "line-separator": "Intro.\n\n \na `[x](target.md)\n`[x](target.md)\n",
    "escaped-bracket": "Intro.\n\n \n\\[x](target.md)\n[x](target.md)\n",
    "setext-heading": " \nTitle `[x](target.md)\n`[x](target.md)\n=====\n",
    "two-lines": "Intro.\n\n\u00a0\n\u0085\na `[x](target.md)\n`[x](target.md)\n",
}


@pytest.mark.parametrize("construct", sorted(_SHIFTED_FIRST_LINE))
def test_fix_links_maps_a_paragraph_whose_first_line_markdown_it_strips(
    tmp_path, monkeypatch, plain_git, construct
):
    """A leading line markdown-it may strip does not shift the other lines.

    Only the real link's target changes: the code or the escaped text on the
    line above it, which holds the same characters, stays as written.
    """
    _link_tree(tmp_path)
    text = _SHIFTED_FIRST_LINE[construct]
    (tmp_path / "panther" / "a.md").write_bytes(text.encode("utf-8"))
    monkeypatch.chdir(tmp_path)

    applied = CliRunner().invoke(cli, ["docs", "fix-links", "--apply"])

    head, _, tail = text.rpartition("(target.md)")
    assert applied.exit_code == 0, applied.output
    assert "Rewrote 1 link(s) in 1 file(s)." in applied.output
    assert (tmp_path / "panther" / "a.md").read_bytes() == (
        f"{head}(sub/target.md){tail}".encode("utf-8")
    )


# Links CommonMark reads whose text holds brackets or an image, or whose
# target is in angle brackets, and how ``--apply`` leaves each.
_ODD_LINKS = {
    "linked-image": (
        "[![build](badge.svg)](target.md)\n",
        "[![build](badge.svg)](sub/target.md)\n",
    ),
    "brackets-in-text": ("[n [m] o](target.md)\n", "[n [m] o](sub/target.md)\n"),
    "angle-brackets": ("[a](<target.md>)\n", "[a](<sub/target.md>)\n"),
    "title-stays": ('[t](target.md "Title")\n', '[t](target.md "Title")\n'),
}


@pytest.mark.parametrize("construct", sorted(_ODD_LINKS))
def test_fix_links_rewrites_links_with_bracketed_text_or_targets(
    tmp_path, monkeypatch, plain_git, construct
):
    """The target is read where markdown-it reads it, not by a pattern.

    A linked image, a label holding brackets and a target in angle brackets
    are repaired; a link with a title is still left as written.
    """
    _link_tree(tmp_path)
    before, after = _ODD_LINKS[construct]
    (tmp_path / "panther" / "a.md").write_text(before)
    monkeypatch.chdir(tmp_path)

    applied = CliRunner().invoke(cli, ["docs", "fix-links", "--apply"])

    assert applied.exit_code == 0, applied.output
    assert (tmp_path / "panther" / "a.md").read_text() == after


@pytest.mark.parametrize("command", ["build", "serve", "deploy"])
def test_the_other_docs_commands_keep_their_example_on_its_own_line(command):
    """Each docs command's example sits one blank line below its heading, unmarked."""
    result = CliRunner().invoke(cli, ["docs", command, "--help"])

    lines = [line.strip() for line in result.output.splitlines()]
    assert result.exit_code == 0, result.output
    assert "\\b" not in result.output and "\b" not in result.output
    assert "Example:" in lines, result.output
    assert lines[lines.index("Example:") + 1 :][:2] == ["", f"panther docs {command}"]


_IMPORT_THE_DOCS_COMMANDS_WITHOUT_MARKDOWN_IT = (
    "import sys\n"
    "sys.modules['markdown_it'] = None\n"
    "import panther.tools.docs_gen.mkdocs.fix_encoding\n"
    "import panther.cli.commands.docs\n"
    "print('imported')\n"
)


def test_the_docs_commands_import_without_the_markdown_parser():
    """Only fix-links needs markdown-it; the docs build's imports do not."""
    result = _child_python(_IMPORT_THE_DOCS_COMMANDS_WITHOUT_MARKDOWN_IT)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "imported" in result.stdout
    assert "Usage:" not in result.stderr


def test_child_python_drops_a_leaked_reload_marker(monkeypatch):
    """A reload marker set in this process never reaches the child.

    Importing ``panther.cli.commands.docs`` loads the CLI module, which runs
    the whole CLI on import when the marker is set: with no command given, the
    CLI prints its usage to stderr, while stdout still ends with ``imported``.
    """
    monkeypatch.setenv(WEB_RELOAD_CHILD_ENV, "1")

    result = _child_python(_IMPORT_THE_DOCS_COMMANDS_WITHOUT_MARKDOWN_IT)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "imported"
    assert "Usage:" not in result.stderr


def test_list_tracked_markdown_refuses_a_symlinked_panther(tmp_path, plain_git):
    """Called on its own, the lister refuses a ``panther`` that is a link too."""
    from panther.tools.docs_gen.mkdocs.fix_markdown_links import (
        TrackedFilesUnavailable,
        list_tracked_markdown,
    )

    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'probe'\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "pyproject.toml")
    _panther_symlink(tmp_path)

    with pytest.raises(TrackedFilesUnavailable, match="is a symbolic link"):
        list_tracked_markdown(tmp_path)
