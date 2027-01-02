"""Docs Command.

Provides CLI commands for building, serving, and deploying PANTHER documentation.
Replaces the standalone panther_builder.py docs commands.
"""

import shutil
import site
import subprocess
import sys
import tempfile
from importlib import metadata
from pathlib import Path

import click
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from panther.cli.core.base import (
    PANTHER_PACKAGE,
    error_message,
    featured_example,
    find_panther_checkout,
    find_project_root,
    handle_errors,
    info_message,
    pass_context_and_setup_logging,
    read_panther_project,
    rmtree_onerror,
    run_command,
    success_message,
    warning_message,
)
from panther.tools.build_paths import GENERATED_DOCS_DIR, SITE_DIR

# Why a documentation tool stops the build; any other reason is a warning.
_NOT_INSTALLED = "not installed"

# mkdocs through the running Python, whose packages are the ones checked: the
# script on PATH may be another environment's, or absent when this environment
# is not activated.
_MKDOCS = (sys.executable, "-m", "mkdocs")


def _reset_generated_output(project_root: Path) -> None:
    """Clear the directories a documentation build writes into.

    Both are generated output and neither is a corpus: the generated docs
    directory is rebuilt from scratch on every run, and the rendered site is
    mkdocs' own output. ``docs/`` is deliberately untouched — it holds tracked
    plan and spec files that no build can reproduce.

    The generated docs directory is removed *and recreated*, so that its
    existence is this function's postcondition rather than something each
    writer downstream has to arrange. Every copy step today happens to pass
    ``parents=True`` and would recreate it incidentally; relying on that would
    make the guarantee a property of five call sites instead of one. The
    rendered site is only removed, because mkdocs creates it.

    Args:
        project_root: Directory the generated names are joined onto.
    """
    for dir_name in (GENERATED_DOCS_DIR, SITE_DIR):
        dir_path = project_root / dir_name
        if dir_path.exists():
            shutil.rmtree(dir_path, onerror=rmtree_onerror)
    (project_root / GENERATED_DOCS_DIR).mkdir(parents=True)


def _listed_doc_tools(project_root: Path) -> list[Requirement]:
    """Read the documentation tools PANTHER asks for: its ``doc`` extra.

    The list comes from the checkout's pyproject.toml and not from the
    installed package's metadata, which an editable installation keeps as it
    was on the day it was made. An entry whose marker excludes this
    environment is left out, and so is one that names PANTHER itself, which
    is never installed from here. An extra of PANTHER's in such an entry stands
    for more tools, and they are not looked up.

    Args:
        project_root: The directory that holds pyproject.toml.

    Returns:
        The entries, without their markers.

    Raises:
        ImportError: If this Python has no TOML reader.
        OSError: If pyproject.toml cannot be read.
        ValueError: If it is not valid TOML, is not PANTHER's, has no ``doc``
            extra that is a list of requirements, or points from there to
            another extra of PANTHER's.
    """
    extras = read_panther_project(project_root).get("optional-dependencies", {})
    if not isinstance(extras, dict):
        raise ValueError("its optional-dependencies is not a table")
    entries = extras.get("doc", [])
    if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
        raise ValueError("its doc extra is not a list of strings")
    if not entries:
        raise ValueError("it has no doc extra, or an empty one")
    tools = []
    for tool in map(Requirement, entries):
        if tool.marker is not None and not tool.marker.evaluate():
            continue
        tool.marker = None
        if canonicalize_name(tool.name) != PANTHER_PACKAGE:
            tools.append(tool)
        elif tool.extras:
            raise ValueError(f"its doc extra points to another extra, {tool}")
    return tools


def _has_metadata(found: metadata.Distribution) -> bool:
    """Say whether a package that Python has found holds any metadata.

    Args:
        found: The package.

    Returns:
        False for the folder of a removed package that has lost its METADATA.
    """
    try:
        # The names under which Python itself looks for the metadata; the empty
        # one stands for an .egg-info that is a file and not a folder
        names = ("METADATA", "PKG-INFO", "")
        return any(found.read_text(name) is not None for name in names)
    except ValueError:  # it is there, but is not UTF-8
        return True


def _find_installed(name: str) -> tuple[Version, metadata.Distribution]:
    """Find an installed package: the first of its name with a readable version.

    An interrupted removal can leave a metadata folder without a METADATA file,
    alone or beside a newer installation. Such a folder is no installed package.

    Args:
        name: The package's name, in any spelling.

    Returns:
        The package's version and the package.

    Raises:
        PackageNotFoundError: If no package of this name is installed.
        ValueError: If there is one, but no version can be read.
    """
    unreadable = False
    for found in metadata.distributions(name=name):
        try:
            # Without a version in the metadata this is None, or raises KeyError
            # or OSError, depending on the Python
            return Version(found.version), found
        except (KeyError, OSError, TypeError, ValueError):
            unreadable = unreadable or _has_metadata(found)
    if unreadable:
        raise ValueError(f"no version of {name} can be read")
    raise metadata.PackageNotFoundError(name)


def _leftover_folders(name: str) -> list[str]:
    """List the metadata folders without METADATA that carry a package's name.

    Args:
        name: The package's name, in any spelling.

    Returns:
        The folders, as absolute paths.
    """
    wanted = canonicalize_name(name)
    parents = {str(f.locate_file("")) for f in metadata.distributions(name=name)}
    return [
        str(folder)
        for parent in sorted(parents)
        for folder in sorted(Path(parent).absolute().glob("*.dist-info"))
        if canonicalize_name(folder.stem.partition("-")[0]) == wanted
        and not (folder / "METADATA").exists()
    ]


def _version_problem(requirement: Requirement) -> str | None:
    """Say what is wrong with the installed version of one package.

    Args:
        requirement: The package and the versions asked for.

    Returns:
        ``_NOT_INSTALLED``, another reason when the installed version is not
        one asked for or cannot be read, or None when it is as asked. A version
        that cannot be read counts even when any version would do.
    """
    try:
        version, _ = _find_installed(requirement.name)
    except metadata.PackageNotFoundError:
        return _NOT_INSTALLED
    except ValueError:
        return "its installed version cannot be read"
    if requirement.specifier.contains(version, prereleases=True):
        return None
    return f"{version} is installed"


def _packages_of_extras(tool: Requirement) -> list[Requirement]:
    """List the packages an installed tool needs only for the extras asked for.

    Args:
        tool: An installed tool, such as ``mkdocs-material[imaging]``.

    Returns:
        The requirements in the tool's own metadata that one of its extras
        brings in this environment; none for a tool asked for without extras.
        A line of the metadata that is not a requirement is left out.

    Raises:
        KeyError: If the tool's metadata cannot be read.
        OSError: Likewise; which of the three depends on the Python.
        ValueError: Likewise.
    """
    if not tool.extras:
        return []
    _, installed = _find_installed(tool.name)
    parts = []
    for line in installed.requires or ():
        try:
            part = Requirement(line)
        except InvalidRequirement:
            continue
        if (
            part.marker is not None
            and not part.marker.evaluate({"extra": ""})
            and any(part.marker.evaluate({"extra": e}) for e in tool.extras)
        ):
            parts.append(part)
    return parts


def _doc_tool_problems(tools: list[Requirement]) -> dict[str, str]:
    """Compare the documentation tools with what is installed.

    An entry with extras, such as ``mkdocs-material[imaging]``, also needs the
    packages those extras bring; one that the list names itself is judged by
    its own entry only.

    Args:
        tools: The tools PANTHER asks for.

    Returns:
        Each tool that is not as asked, as pip takes it, with the reason;
        ``_NOT_INSTALLED`` when the tool itself is missing.
    """
    listed = {canonicalize_name(tool.name) for tool in tools}
    problems = {}
    for tool in tools:
        reason = _version_problem(tool)
        if reason is None:
            try:
                parts = _packages_of_extras(tool)
            except (KeyError, OSError, ValueError):
                parts, reason = [], "its installed metadata cannot be read"
            wrong = [
                f"its {part.name}: {problem}"
                for part in parts
                if canonicalize_name(part.name) not in listed
                and (problem := _version_problem(part)) is not None
            ]
            reason = "; ".join(wrong) or reason
        if reason is not None:
            problems[str(tool)] = reason
    return problems


def _add_new_user_site() -> None:
    """Let this Python see the user's own package folder once pip has made it.

    pip installs there when it may not write to the environment's folder.
    Python adds the user's folder to ``sys.path`` only when it starts, and only
    if the folder exists then.
    """
    if site.ENABLE_USER_SITE:
        folder = site.getusersitepackages()
        if folder not in sys.path and Path(folder).is_dir():
            site.addsitedir(folder)


def _ensure_doc_tools(project_root: Path) -> bool:
    """Install the documentation tools that are not as PANTHER asks.

    The tools are named and handed to one pip call, by name: PANTHER itself is
    never reinstalled. PANTHER's list decides: a tool above an upper bound goes
    to pip like one that is missing or below a floor. What counts afterwards is
    what this Python finds installed, not only pip's exit code: pip can be set
    to install elsewhere.

    Args:
        project_root: The directory that holds pyproject.toml.

    Returns:
        False when a tool is still missing, which stops the command; the error
        then names any folder of a removed tool that keeps pip from installing
        it. A tool that is there but still not as asked gives a warning only.
    """
    try:
        tools = _listed_doc_tools(project_root)
    except (ImportError, OSError, ValueError) as exc:
        warning_message(
            "The documentation tools are not checked, because PANTHER's list of "
            f"them cannot be read from {project_root / 'pyproject.toml'}: {exc}"
        )
        return True
    problems = _doc_tool_problems(tools)
    if not problems:
        return True

    warning_message(
        "Documentation tools missing or not in the version PANTHER asks for, "
        f"installing them with pip: {_name_problems(problems)}"
    )
    result = run_command(
        [sys.executable, "-m", "pip", "install", *problems], cwd=project_root
    )
    outcome = f"pip exited with code {result}"
    _add_new_user_site()
    problems = _doc_tool_problems(tools)
    missing = [t for t in tools if problems.get(str(t)) == _NOT_INSTALLED]
    if missing:
        text = (
            f"Cannot build the documentation without {', '.join(map(str, missing))}: "
            f"still not installed ({outcome})"
        )
        leftovers = [folder for t in missing for folder in _leftover_folders(t.name)]
        if leftovers:
            text += (
                ". Remove what an earlier removal left behind first, because pip "
                f"can take it for the tool: {', '.join(leftovers)}"
            )
        error_message(text)
        return False
    if problems:
        warning_message(
            f"Building with documentation tools that are not as PANTHER asks "
            f"({outcome}): {_name_problems(problems)}"
        )
    return True


def _name_problems(problems: dict[str, str]) -> str:
    """Join the tools of ``_doc_tool_problems`` and their reasons for a message.

    Args:
        problems: Each tool with its reason.

    Returns:
        The tools in list order, each with its reason in parentheses.
    """
    return ", ".join(f"{tool} ({why})" for tool, why in problems.items())


def _convert_docs_src_copies(docs_dir: Path) -> None:
    """Convert the raw docs_src/ markdown copies to UTF-8, naming each odd one.

    Every other markdown copy under ``docs_dir`` is written as UTF-8, so only a
    docs_src/ copy can need converting. A page converted from a guessed encoding
    gives one warning with the guess, which may be wrong, and so does a page
    that could not be converted.

    Args:
        docs_dir: The generated docs directory.
    """
    from panther.tools.docs_gen.mkdocs.fix_encoding import fix_tree_encoding

    _, converted, failed = fix_tree_encoding(docs_dir)
    for copy, encoding, confidence in converted:
        warning_message(
            f"{Path('docs_src', copy.relative_to(docs_dir))} is not valid UTF-8 and "
            f"is read as {encoding}, a guess with {confidence:.1%} confidence; check "
            "its page for wrong characters, or save the file as UTF-8"
        )
    for copy, reason in failed:
        warning_message(
            f"Could not convert {Path('docs_src', copy.relative_to(docs_dir))} to "
            f"UTF-8 ({reason}); MkDocs stops at a page that is not UTF-8, so save "
            "the file as UTF-8"
        )


# The child's code reads both paths, the converter's and the .ivy file's, from
# its own argument list, so no character of a path can change the code. The
# converter is run from its file and not imported from an installed ivy: it
# needs only the standard library, while installing ivy also compiles a C
# library, which fails on some machines.
_IVY_TO_MD_CHILD = (
    "import runpy, sys; main = runpy.run_path(sys.argv[1])['main']; "
    "sys.argv = ['ivy_to_md', sys.argv[2]]; main()"
)


def _publish_ivy_page(
    converter: Path, ivy_file: Path, copy: Path, dest_md: Path, project_root: Path
) -> None:
    """Convert a copy of one .ivy file and publish its page.

    The converter writes its page beside the file it reads, under the same
    name with ``.md``, and has no option to write it elsewhere. It is therefore
    given a copy outside the checkout: the ``.md`` files that panther_ivy
    tracks beside some of its sources stay as they are, and no new file
    appears there. The copy is prepared for the converter, see ``ivy_pages``.

    A source that holds nothing but its ``#lang`` line gets no page. One whose
    page links to the source itself is published beside that page.

    A copy that cannot be made, a non-zero exit, or a missing page is a
    failed conversion. It publishes nothing and gives one warning that names
    the source and says whether an earlier page, copied from a ``.md`` beside
    the source, is still published in its place. A page that is not UTF-8 is
    published as Windows-1252 text, with one warning that names the source.

    Args:
        converter: The checkout's ``ivy_to_md.py``.
        ivy_file: The ``.ivy`` source in the checkout.
        copy: Where to copy the source, outside the checkout; its name keeps
            the ``.ivy`` suffix.
        dest_md: Where the page is published.
        project_root: The directory the converter runs in, and the one the
            warning's paths are relative to.
    """
    from panther.tools.docs_gen.ivy_pages import finish_ivy_page, prepare_ivy_source
    from panther.tools.docs_gen.link_rewriting import (
        copy_md_rewriting_links,
        escape_autorefs,
    )

    try:
        # latin-1 gives each byte back as it was, whatever the source's encoding
        prepared = prepare_ivy_source(ivy_file.read_bytes().decode("latin-1"))
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(prepared.encode("latin-1"))
    except OSError as exc:
        reason = f"it could not be copied: {exc}"
    else:
        if not prepared:
            # A page stored beside the source would be as empty
            dest_md.unlink(missing_ok=True)
            return
        result = run_command(
            [sys.executable, "-c", _IVY_TO_MD_CHILD, str(converter), str(copy)],
            cwd=project_root,
        )
        page = copy.with_suffix(".md")
        if result == 0 and page.is_file():
            copy_md_rewriting_links(
                page,
                dest_md,
                linked_from=ivy_file,
                on_fallback=lambda _: warning_message(
                    f"The page converted from {ivy_file.relative_to(project_root)} is "
                    "not valid UTF-8 and is read as Windows-1252; check it for wrong "
                    "characters"
                ),
            )
            text = escape_autorefs(dest_md.read_text(encoding="utf-8"))
            dest_md.write_text(finish_ivy_page(text), encoding="utf-8")
            if f"]({ivy_file.name})" in text:
                shutil.copy2(ivy_file, dest_md.with_name(ivy_file.name))
            return
        if result != 0:
            reason = f"the converter exited with code {result}"
        else:
            reason = "the converter wrote no page"
    if dest_md.exists():
        fate = (
            f"the earlier page at {dest_md.relative_to(project_root)} is still "
            "published and may be out of date"
        )
    else:
        fate = "it has no page in the documentation"
    warning_message(
        f"Could not convert {ivy_file.relative_to(project_root)} to markdown "
        f"({reason}); {fate}"
    )


def _is_page_of_gone_ivy_source(md_file: Path) -> bool:
    """Say whether a Markdown file is what is left of a deleted Ivy model.

    panther_ivy stores, beside many of its protocol models, the page that its
    converter once made of them. The build makes each of those pages anew, but
    for a model that is gone the stored page would be published as if somebody
    had written it. Such a page opens with a code block, because the model
    opened with code; a page written by hand opens with a heading or a sentence.

    Args:
        md_file: A Markdown file of the checkout.

    Returns:
        True for a file below panther_ivy's ``protocol-testing/`` that opens
        with a code block and has no ``.ivy`` file of its name beside it.
    """
    return (
        {"panther_ivy", "protocol-testing"} <= set(md_file.parts)
        and not md_file.with_suffix(".ivy").exists()
        and md_file.read_bytes().lstrip().startswith(b"```")
    )


def _copy_pictures(source: Path, text: str, page: Path) -> None:
    """Copy the pictures a page shows to the same place beside the page.

    Args:
        source: The Markdown file the page is made from.
        text: The page's Markdown.
        page: Where the page is published.
    """
    from panther.tools.docs_gen.link_rewriting import picture_targets

    for target in picture_targets(text):
        picture = source.parent / target
        if picture.is_file():
            copy = page.parent / target
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(picture, copy)


def _build_documentation(project_root: Path) -> int:
    """Build full documentation pipeline.

    The documentation tools are checked first: when one is missing and pip
    cannot install it, nothing is cleared, copied or converted.

    Args:
        project_root: The checkout to build from.

    Returns:
        The exit code of mkdocs, or 1 when a documentation tool is missing.
    """
    from panther.tools.docs_gen.link_rewriting import (
        copy_md_rewriting_links,
        escape_autorefs,
    )
    from panther.tools.docs_gen.page_sources import TOP_PAGES

    # Root-level markdown, and the inventory, with their generated-docs locations
    build_dict = {
        source: f"{GENERATED_DOCS_DIR}/{page}" for source, page in TOP_PAGES.items()
    }

    info_message("Building documentation...")

    # Install dependencies if not editable install
    _is_editable = (project_root / "panther_net.egg-info").exists() or any(
        Path(sys.prefix, "lib").rglob("__editable__.panther?net*")
    )
    if _is_editable:
        info_message("Editable install detected, skipping pip install .[doc,tests,web]")
    else:
        info_message("Installing documentation dependencies...")
        result = run_command(
            [sys.executable, "-m", "pip", "install", ".[doc,tests,web]"],
            cwd=project_root,
        )
        if result != 0:
            warning_message("Could not install documentation dependencies")
        _add_new_user_site()

    # After the install above, so that only what it did not bring is named
    if not _ensure_doc_tools(project_root):
        return 1

    # Clean generated artifacts
    _reset_generated_output(project_root)
    docs_dir = project_root / GENERATED_DOCS_DIR

    info_message("Generating plugin inventory...")
    inventory_script = (
        project_root / "panther" / "tools" / "docs_gen" / "generate_plugin_inventory.py"
    )
    if inventory_script.exists():
        result = run_command(
            [
                sys.executable,
                str(inventory_script),
                "--format",
                "markdown",
                "--output",
                "panther/plugins/plugins_inventory.md",
            ],
            cwd=project_root,
        )
        if result != 0:
            warning_message("Plugin inventory generation failed")

    # Copy flat docs with link rewriting
    info_message("Copying documentation files...")

    def warn_of_fallback(source: Path) -> None:
        """Name a file that was not read as UTF-8."""
        warning_message(
            f"{source.relative_to(project_root)} is not valid UTF-8 and is read "
            "as Windows-1252; check its page for wrong characters, or save the "
            "file as UTF-8"
        )

    for source, destination in build_dict.items():
        source_path = project_root / source
        dest_path = project_root / destination
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if source_path.exists():
            click.echo(f"Copying {source} -> {destination}")
            copy_md_rewriting_links(
                source_path,
                dest_path,
                source_rel=source,
                build_dict=build_dict,
                project_root=project_root,
                on_fallback=warn_of_fallback,
            )
            if source == "INSTALL.md":
                # Else a search for "install" shows the page on installing Ivy
                # first. Set in the copy: GitHub would show it above the text.
                page = dest_path.read_text(encoding="utf-8")
                dest_path.write_text(
                    f"---\nsearch:\n  boost: 2\n---\n\n{page}", encoding="utf-8"
                )
        else:
            warning_message(f"Source file {source} not found")

    # Copy docs_src/ into the generated docs directory
    docs_src_dir = project_root / "docs_src"
    if docs_src_dir.exists():
        info_message(f"Copying docs_src/ to {GENERATED_DOCS_DIR}/...")
        for src_file in docs_src_dir.rglob("*"):
            if src_file.is_file():
                rel = src_file.relative_to(docs_src_dir)
                dest = docs_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dest)

    # Convert the raw docs_src/ markdown copies to UTF-8; other files there,
    # such as the stylesheet, are copied as they are. Every other markdown copy
    # is decoded to UTF-8 as it is written. The copies are converted, never the
    # tracked sources they came from.
    _convert_docs_src_copies(docs_dir)

    # Copy panther/ markdown hierarchy
    panther_docs_dir = docs_dir / "panther"
    panther_src_dir = project_root / "panther"
    panther_docs_dir.mkdir(parents=True, exist_ok=True)
    _skip_dirs = {"submodules", "template"}
    for md_file in panther_src_dir.rglob("*.md"):
        if md_file.is_file():
            if any(part in _skip_dirs for part in md_file.parts):
                continue
            if md_file.relative_to(project_root).as_posix() in TOP_PAGES:
                continue  # Its page is at the top of the site
            if md_file.name in ("CLAUDE.md", "PROJECT.md"):
                continue  # For a coding agent and its tools, not for a reader
            if md_file.name == "README.md" and (md_file.parent / "index.md").exists():
                continue
            if _is_page_of_gone_ivy_source(md_file):
                click.echo(
                    f"Leaving out {md_file.relative_to(project_root)}: it opens with "
                    "code and has no .ivy file beside it, so it is taken for the old "
                    "page of a deleted model"
                )
                continue
            relative_path = md_file.relative_to(panther_src_dir)
            dest_path = panther_docs_dir / relative_path
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            copy_md_rewriting_links(md_file, dest_path, on_fallback=warn_of_fallback)
            if "panther_ivy" in md_file.parts:
                text = dest_path.read_text(encoding="utf-8")
                page = escape_autorefs(text)
                if relative_path.parts[-3:] == ("panther_ivy", "doc", "index.md"):
                    # Else the browser tab and the search call it "Home", like
                    # the site's own first page
                    page = page.replace("\ntitle: Home\n", "\ntitle: Ivy Manual\n", 1)
                dest_path.write_text(page, encoding="utf-8")
                _copy_pictures(md_file, text, dest_path)

    # Convert .ivy files to .md
    ivy_setup = (
        project_root / "panther" / "plugins" / "services" / "testers" / "panther_ivy"
    )
    if ivy_setup.exists():
        ivy_to_md_script = ivy_setup / "ivy" / "ivy_to_md.py"
        panther_ivy_docs = (
            panther_docs_dir / "plugins" / "services" / "testers" / "panther_ivy"
        )
        if ivy_to_md_script.exists():
            info_message("Converting .ivy files to .md...")
            with tempfile.TemporaryDirectory(prefix="panther-ivy-md-") as work_dir:
                for ivy_file in ivy_setup.rglob("*.ivy"):
                    if "submodules" in ivy_file.parts:
                        continue
                    rel = ivy_file.relative_to(ivy_setup)
                    dest_md = panther_ivy_docs / rel.with_suffix(".md")
                    dest_md.parent.mkdir(parents=True, exist_ok=True)
                    _publish_ivy_page(
                        ivy_to_md_script,
                        ivy_file,
                        Path(work_dir) / rel,
                        dest_md,
                        project_root,
                    )

    # Generate coverage report
    htmlcov_dir = project_root / "htmlcov"
    placeholder = htmlcov_dir / "index.html"
    has_real_coverage = htmlcov_dir.exists() and not (
        placeholder.exists()
        and "Coverage report not available" in placeholder.read_text()
    )
    if not has_real_coverage:
        result = subprocess.run(
            [sys.executable, "-c", "import pytest; import pytest_cov"],
            capture_output=True,
        )
        if result.returncode == 0:
            info_message("Generating coverage report...")
            run_command(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "tests/",
                    "-m",
                    "unit",
                    "--cov=panther",
                    "--cov-report=html",
                    "-q",
                    "--no-header",
                ],
                cwd=project_root,
            )
        else:
            warning_message("Skipping coverage: pytest/pytest-cov not installed")
            htmlcov_dir.mkdir(exist_ok=True)
            if not placeholder.exists():
                placeholder.write_text(
                    "<html><body><p>Coverage report not available.</p></body></html>"
                )

    info_message("Building documentation with MkDocs...")
    return run_command(
        [*_MKDOCS, "build", "--verbose", "--config-file", "mkdocs.yml"],
        cwd=project_root,
    )


@featured_example("panther docs build")
@click.group()
def docs():
    """Build, serve, and deploy PANTHER documentation.

    Provides commands for building documentation with MkDocs, serving
    locally for preview, and deploying to GitHub Pages. These three work only
    in PANTHER's own source folder or below it, and stop anywhere else.
    """
    pass


@docs.command("build")
@handle_errors
@pass_context_and_setup_logging
def docs_build(ctx):
    """Build full documentation.

    Generates plugin inventory, copies markdown files with link rewriting,
    converts .ivy files, generates coverage report, and builds with MkDocs.
    Missing or outdated documentation tools are installed with pip first.

    \b
    Example:

    \b
        panther docs build
    """  # noqa: D301
    root = find_panther_checkout()
    result = _build_documentation(root)
    if result == 0:
        success_message("Documentation built successfully.")
    sys.exit(result)


@docs.command()
@handle_errors
@pass_context_and_setup_logging
def serve(ctx):
    """Build and serve documentation locally.

    Builds documentation first, then starts a local MkDocs development
    server for previewing. Missing or outdated documentation tools are
    installed with pip before the build.

    \b
    Example:

    \b
        panther docs serve
    """  # noqa: D301
    root = find_panther_checkout()
    result = _build_documentation(root)
    if result != 0:
        error_message("Documentation build failed.")
        sys.exit(result)

    info_message("Serving documentation locally...")
    sys.exit(
        run_command(
            [*_MKDOCS, "serve", "--verbose", "--config-file", "mkdocs.yml"], cwd=root
        )
    )


@docs.command()
@handle_errors
@pass_context_and_setup_logging
def deploy(ctx):
    """Build and deploy documentation to GitHub Pages.

    Builds documentation first, then deploys to GitHub Pages using
    mkdocs gh-deploy. Missing or outdated documentation tools are installed
    with pip before the build.

    \b
    Example:

    \b
        panther docs deploy
    """  # noqa: D301
    root = find_panther_checkout()
    result = _build_documentation(root)
    if result != 0:
        error_message("Documentation build failed.")
        sys.exit(result)

    info_message("Deploying documentation to GitHub Pages...")
    sys.exit(
        run_command(
            [
                *_MKDOCS,
                "gh-deploy",
                "--force",
                "--clean",
                "--config-file",
                "mkdocs.yml",
            ],
            cwd=root,
        )
    )


@docs.command("fix-links")
@click.option(
    "--apply",
    "apply_changes",
    is_flag=True,
    help="Write the rewritten links; without it, only list them.",
)
@handle_errors
@pass_context_and_setup_logging
def fix_links(ctx, apply_changes):
    """Repair broken bare-name links in the tracked markdown under panther/.

    Reads only the markdown files under panther/ that the project's git
    repository tracks, and none reached through a symbolic link. A link that
    resolves from its own file is never rewritten. A broken link that is a
    bare file name naming exactly one tracked file is rewritten to that file's
    path relative to the linking file. Link syntax in code or in HTML,
    comments included, is left alone.

    Lists the changes and exits 1 when there are any, 0 when there are none;
    --apply writes them. Exits 2 when the project root's panther/ is missing
    or a symbolic link, when git tracks no file under it, or when git cannot
    list the tracked files. Any other error exits 1, as for every panther
    command; --apply keeps the files it wrote before the error.

    \b
    Examples:

    \b
        panther docs fix-links
        panther docs fix-links --apply
    """  # noqa: D301
    from panther.tools.docs_gen.mkdocs.fix_markdown_links import fix_tracked_links

    sys.exit(fix_tracked_links(find_project_root(), apply=apply_changes))
