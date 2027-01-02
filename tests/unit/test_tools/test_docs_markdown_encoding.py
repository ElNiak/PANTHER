"""The docs build names each markdown file that is not UTF-8, and drops a BOM.

A file of ``panther/`` that is not UTF-8 is read as Windows-1252, a copy of a
``docs_src/`` page is converted from the encoding chardet guesses, and both can
put wrong characters on the page. The guess depends on chardet's version, so a
test that needs one guess replaces ``chardet.detect``.

``gen_ref_pages.py`` runs inside mkdocs; here it runs with a stand-in for each
module it imports that only the doc extra installs.
"""

import logging
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from panther.cli.commands import docs
from panther.cli.core.main import cli
from panther.tools.build_paths import GENERATED_DOCS_DIR
from panther.tools.docs_gen.link_rewriting import (
    copy_md_rewriting_links,
    read_md_as_utf8,
)
from panther.tools.docs_gen.mkdocs import fix_encoding

_GEN_REF_PAGES = Path(fix_encoding.__file__).with_name("gen_ref_pages.py")
_BOM = b"\xef\xbb\xbf"
_DAMAGED_UTF8 = "déjà vu ".encode("utf-8") + b"\xe9\n"


def _write(root: Path, name: str, content: bytes) -> Path:
    """Write one file below ``root``, with the folders it needs."""
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


@pytest.fixture
def build(tmp_path, monkeypatch):
    """Return a function that runs ``panther docs build`` and gives its warnings.

    Every external command is skipped as a success, and an existing coverage
    report skips the coverage step.
    """
    _write(tmp_path, "pyproject.toml", b"[project]\nname = 'panther-net'\n")
    _write(tmp_path, "htmlcov/index.html", b"<html>report</html>\n")
    warnings = []
    monkeypatch.setattr(docs, "run_command", lambda cmd, cwd=None: 0)
    monkeypatch.setattr(docs, "warning_message", warnings.append)
    monkeypatch.chdir(tmp_path)

    def run() -> list[str]:
        result = CliRunner().invoke(cli, ["docs", "build"])
        assert result.exit_code == 0, result.output
        return [w for w in warnings if "UTF-8" in w]

    return run


@pytest.fixture
def guess(monkeypatch):
    """Return a function that sets what chardet guesses."""

    def set_guess(encoding: str | None, confidence: float) -> None:
        monkeypatch.setattr(
            fix_encoding.chardet,
            "detect",
            lambda raw: {"encoding": encoding, "confidence": confidence},
        )

    return set_guess


@pytest.fixture
def mkdocs_log():
    """The messages ``gen_ref_pages.py`` gives mkdocs' log, whatever propagates."""
    messages = []
    handler = logging.Handler(logging.WARNING)
    handler.emit = lambda record: messages.append(record.getMessage())
    logger = logging.getLogger("mkdocs.plugins.gen_ref_pages")
    logger.addHandler(handler)
    yield messages
    logger.removeHandler(handler)


def _generate(root: Path, monkeypatch) -> dict[str, str]:
    """Run ``gen_ref_pages.py`` in ``root`` as a plain ``mkdocs build`` does.

    Args:
        root: The project directory, with no page in its docs directory.
        monkeypatch: The test's own.

    Returns:
        Each generated page's path below the docs directory, with its text.
    """
    out = root / "generated"

    def open_page(name, mode):
        page = out / name
        page.parent.mkdir(parents=True, exist_ok=True)
        return open(page, mode, encoding="utf-8")

    class Nav(dict):
        def build_literate_nav(self):
            return []

    files = SimpleNamespace(get_file_from_path=lambda page: SimpleNamespace())
    stand_in = SimpleNamespace(
        FilesEditor=SimpleNamespace(current=lambda: SimpleNamespace(files=files)),
        Nav=Nav,
        config=SimpleNamespace(docs_dir=str(root / GENERATED_DOCS_DIR)),
        open=open_page,
        set_edit_path=lambda page, path: None,
    )
    monkeypatch.setitem(sys.modules, "mkdocs_gen_files", stand_in)
    monkeypatch.setitem(
        sys.modules,
        "mkdocs.structure.files",
        SimpleNamespace(InclusionLevel=SimpleNamespace(EXCLUDED="excluded")),
    )
    monkeypatch.chdir(root)
    runpy.run_path(str(_GEN_REF_PAGES))
    return {
        page.relative_to(out).as_posix(): page.read_text(encoding="utf-8")
        for page in out.rglob("*.md")
    }


def test_a_byte_order_mark_is_not_part_of_the_text(tmp_path):
    """The text starts at the page's first character, and no fallback is named."""
    page = _write(tmp_path, "x.md", _BOM + "é\n".encode("utf-8"))
    fallbacks = []

    assert read_md_as_utf8(page) == "é\n"
    read_md_as_utf8(page, fallbacks.append)
    assert fallbacks == []


@pytest.mark.parametrize(
    ("first_lines", "expected"),
    [
        ("[x]: target.py\ntext\n", "\ntext\n"),
        ("> [!NOTE]\n> body\n", "!!! note\n    body\n"),
    ],
    ids=["link-definition", "callout"],
)
def test_the_first_line_after_a_byte_order_mark_is_rewritten(
    tmp_path, first_lines, expected
):
    """The first line's link definition or callout is rewritten like a later one."""
    page = _write(tmp_path, "x.md", _BOM + first_lines.encode("utf-8"))
    copy = tmp_path / "copy.md"

    copy_md_rewriting_links(page, copy)

    assert copy.read_text(encoding="utf-8") == expected


def test_gen_ref_pages_reads_a_windows_1252_file_and_names_it(
    tmp_path, monkeypatch, mkdocs_log
):
    """The page has the file's text; mkdocs' log names that file and no other."""
    _write(tmp_path, "panther/a/README.md", "“l’été”\n".encode("cp1252"))
    _write(tmp_path, "panther/b.md", "“l’été”\n".encode("utf-8"))

    pages = _generate(tmp_path, monkeypatch)

    assert pages["panther/a/README.md"] == "“l’été”\n"
    assert pages["panther/b.md"] == "“l’été”\n"
    assert len(mkdocs_log) == 1, mkdocs_log
    assert mkdocs_log[0].startswith("panther/a/README.md is not valid UTF-8")


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("panther/a/x.md", _DAMAGED_UTF8),
        ("panther/a/x.md", "déjà vu\n".encode("utf-16")),
        ("CHANGELOG.md", _DAMAGED_UTF8),
    ],
    ids=["one-bad-byte", "utf-16", "at-the-root"],
)
def test_the_build_names_a_file_read_through_the_fallback(
    tmp_path, build, name, content
):
    """One warning names the file by its path in the checkout; UTF-8 files get none."""
    _write(tmp_path, name, content)
    _write(tmp_path, "panther/a/good.md", "déjà vu\n".encode("utf-8"))
    _write(tmp_path, "docs_src/good.md", "déjà vu\n".encode("utf-8"))

    warnings = build()

    assert len(warnings) == 1, warnings
    assert warnings[0].startswith(
        f"{Path(name)} is not valid UTF-8 and is read as Windows-1252"
    )


def test_the_plugin_inventory_has_one_page_and_one_warning(
    tmp_path, build, monkeypatch
):
    """It lies below panther/, but its page is the one at the top of the site."""
    _write(tmp_path, "panther/plugins/plugins_inventory.md", _DAMAGED_UTF8)

    warnings = build()
    pages = _generate(tmp_path, monkeypatch)

    docs_dir = tmp_path / GENERATED_DOCS_DIR
    assert [p.relative_to(docs_dir).as_posix() for p in docs_dir.rglob("*.md")] == [
        "plugins_inventory.md"
    ]
    assert "panther/plugins/plugins_inventory.md" not in pages
    assert len(warnings) == 1, warnings
    assert str(Path("panther/plugins/plugins_inventory.md")) in warnings[0]


def test_the_build_names_the_ivy_source_of_a_page_that_is_not_utf8(
    tmp_path, build, monkeypatch
):
    """The warning names the .ivy file, not the converter's temporary page."""
    ivy_tree = "panther/plugins/services/testers/panther_ivy"
    _write(tmp_path, f"{ivy_tree}/ivy/ivy_to_md.py", b"")
    _write(tmp_path, f"{ivy_tree}/a.ivy", b"#lang ivy1.7\ntype t\n")

    def convert(cmd, cwd=None):
        if cmd[-1].endswith(".ivy"):
            Path(cmd[-1]).with_suffix(".md").write_bytes(_DAMAGED_UTF8)
        return 0

    monkeypatch.setattr(docs, "run_command", convert)

    warnings = build()

    assert len(warnings) == 1, warnings
    assert warnings[0].startswith(
        f"The page converted from {Path(ivy_tree, 'a.ivy')} is not valid UTF-8"
    )


def test_the_build_names_a_converted_docs_src_copy_with_the_guess(
    tmp_path, build, guess
):
    """A guess can be wrong, so the warning says which one it was and how sure."""
    source = _write(tmp_path, "docs_src/how-to/x.md", _DAMAGED_UTF8)
    guess("MacRoman", 0.315)

    warnings = build()

    assert len(warnings) == 1, warnings
    assert warnings[0].startswith(
        f"{Path('docs_src/how-to/x.md')} is not valid UTF-8 and is read as MacRoman, "
        "a guess with 31.5% confidence"
    )
    copy = tmp_path / GENERATED_DOCS_DIR / "how-to" / "x.md"
    assert copy.read_text(encoding="utf-8") == _DAMAGED_UTF8.decode("mac-roman")
    assert source.read_bytes() == _DAMAGED_UTF8


# What chardet names, and the start of the reason in the warning.
_FAILED_GUESSES = [
    (None, "its encoding could not be guessed"),
    ("utf-8", "'utf-8' codec can't decode byte 0xe9"),
    ("ascii", "'ascii' codec can't decode byte 0xc3"),
    ("no-such-encoding", "unknown encoding: no-such-encoding"),
]


@pytest.mark.parametrize(
    ("encoding", "reason"), _FAILED_GUESSES, ids=["none", "utf-8", "ascii", "unknown"]
)
def test_the_build_names_a_docs_src_copy_it_could_not_convert(
    tmp_path, build, guess, encoding, reason
):
    """The copy keeps its bytes, and one warning names the source and the reason."""
    _write(tmp_path, "docs_src/x.md", _DAMAGED_UTF8)
    guess(encoding, 0.0)

    warnings = build()

    assert len(warnings) == 1, warnings
    assert warnings[0].startswith(
        f"Could not convert {Path('docs_src/x.md')} to UTF-8 ({reason}"
    )
    copy = tmp_path / GENERATED_DOCS_DIR / "x.md"
    assert copy.read_bytes() == _DAMAGED_UTF8


def test_a_folder_named_like_a_markdown_file_gives_no_warning(tmp_path, build):
    """Only files are converted; the page inside such a folder is still copied."""
    _write(tmp_path, "docs_src/folder.md/x.md", b"text\n")

    assert build() == []
    copy = tmp_path / GENERATED_DOCS_DIR / "folder.md" / "x.md"
    assert copy.read_bytes() == b"text\n"


def test_text_that_utf8_cannot_hold_leaves_the_file_as_it_was(tmp_path, guess):
    """Such text fails when it is encoded, and the file is not emptied first."""
    content = b"\\ud800 \xe9"
    page = _write(tmp_path, "x.md", content)
    guess("unicode_escape", 0.5)

    _, converted, failed = fix_encoding.fix_tree_encoding(tmp_path)

    assert page.read_bytes() == content
    assert converted == []
    assert [path for path, _reason in failed] == [page]
    assert "surrogates not allowed" in failed[0][1]


@pytest.fixture
def good_and_bad(tmp_path, monkeypatch):
    """Two files that are not UTF-8: one chardet names, and one it does not."""
    good = _write(tmp_path, "good.md", _DAMAGED_UTF8)
    bad = _write(tmp_path, "bad.md", b"\xff")
    guesses = {
        _DAMAGED_UTF8: {"encoding": "cp1252", "confidence": 0.5},
        b"\xff": {"encoding": None, "confidence": 0.0},
    }
    monkeypatch.setattr(fix_encoding.chardet, "detect", guesses.__getitem__)
    return good, bad


def test_fix_tree_encoding_reports_the_guess_and_the_failure(tmp_path, good_and_bad):
    """A converted file comes with its guess, a file that was not with its reason."""
    good, bad = good_and_bad

    checked, converted, failed = fix_encoding.fix_tree_encoding(tmp_path)

    assert sorted(checked) == [bad, good]
    assert converted == [(good, "cp1252", 0.5)]
    assert failed == [(bad, "its encoding could not be guessed")]


def test_the_script_reports_the_converted_and_the_failed_file(
    tmp_path, monkeypatch, capsys, good_and_bad
):
    """The report counts and lists both kinds, a failed file with its reason."""
    good, bad = good_and_bad
    monkeypatch.chdir(tmp_path)

    fix_encoding.main()

    report = capsys.readouterr().out.partition("Encoding Fix Report:\n")[2]
    assert report == (
        "Total files checked: 2\n"
        "Files fixed: 1\n"
        "Files with errors: 1\n"
        f"\nFixed files:\n  {good}\n"
        f"\nFiles with errors:\n  {bad}: its encoding could not be guessed\n"
    )
