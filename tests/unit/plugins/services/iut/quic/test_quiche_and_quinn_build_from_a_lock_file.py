"""quiche's and quinn's images are built with the library versions PANTHER ships.

Each program is built at a fixed commit that has no ``Cargo.lock``. Without
one, cargo chooses the libraries' versions on the day of the build, and that
choice no longer builds. crates.io has withdrawn every ``boring`` 2.x, which
quiche's commit names. For quinn, ``rustls`` is held back at 0.23.12, a version
that uses the same ``rustls-webpki`` (0.102) as ``rustls-platform-verifier``
0.3.4: the verifier compiles only when ``rustls`` turns on that library's std
feature. So both Dockerfiles of each program copy a lock file into the checkout
before cargo first runs, and build with ``--locked``: cargo then stops when the
list does not fit the commit.

The Dockerfiles and the lock files are read as text. Nothing is built, and
neither Docker nor the network is used, so these tests do not show that an
image builds.
"""

import posixpath
import re
import shlex
from pathlib import Path
from typing import NamedTuple

import pytest

import panther.plugins.services
from tests._dockerfile_text import dockerfile_instructions

try:  # Python 3.11 and later
    import tomllib
except ModuleNotFoundError:  # Python 3.10, where pytest itself pins tomli
    import tomli as tomllib

QUIC_IUTS = Path(panther.plugins.services.__file__).parent / "iut" / "quic"
DOCKERFILES = ["Dockerfile", "Dockerfile.buildkit"]
CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
#: Every instruction a Dockerfile can hold.
KEYWORDS = frozenset(
    "ADD ARG CMD COPY ENTRYPOINT ENV EXPOSE FROM HEALTHCHECK LABEL MAINTAINER"
    " ONBUILD RUN SHELL STOPSIGNAL USER VOLUME WORKDIR".split()
)
#: A RUN's text up to its first comment. A # starts one only where a word starts.
BEFORE_A_COMMENT = re.compile(
    r"""(?:\\.#*|'[^']*'|"(?:\\.|[^"\\])*"|[^\\'"#]|(?<=[^\s;&|()])#)*""",
    re.DOTALL,
)
#: The packages of each program's own checkout, which a lock file names without
#: a source or a checksum.
OWN_PACKAGES = {
    "quiche": ["octets", "qlog", "quiche", "quiche_apps"],
    "quinn": ["bench", "fuzz", "perf", "quinn", "quinn-proto", "quinn-udp"],
}
PROGRAMS = sorted(OWN_PACKAGES)


class Step(NamedTuple):
    """One COPY, or one command of a RUN, and the folder it works in."""

    folder: str
    words: list[str]


def steps_of(dockerfile):
    """Return a Dockerfile's COPYs and shell commands in order.

    A RUN is split at ``&&``, ``||``, ``;``, ``|``, ``&`` and parentheses. The
    folder is the last WORKDIR's, changed by each ``cd`` before the command in
    the same RUN. What this reading would miss fails it, with the instruction in
    the message: a heredoc, a RUN in exec form, a keyword that is not in capitals
    and a quoted shell command that names cargo.
    """
    steps, workdir = [], "/"
    for instruction in dockerfile_instructions(dockerfile):
        keyword, _, rest = instruction.partition(" ")
        assert keyword in KEYWORDS, f"not an instruction in capitals: {instruction}"
        if keyword == "WORKDIR":
            workdir = posixpath.join(workdir, rest.strip())
        elif keyword == "COPY":
            steps.append(Step(workdir, ["COPY", *shlex.split(rest)]))
        elif keyword == "RUN":
            assert "<<" not in rest, f"a heredoc is not read: {instruction}"
            exec_form = re.match(r"(?:--\S+\s+)*\[", rest.strip())
            assert not exec_form, f"the exec form is not read: {instruction}"
            script = BEFORE_A_COMMENT.match(rest).group()
            if not rest[len(script) :].startswith("#"):
                script = rest  # An open quote, if anything is left: shlex says so.
            folder, words = workdir, []
            lexer = shlex.shlex(script, posix=True, punctuation_chars=";&|()")
            lexer.whitespace_split = True
            lexer.commenters = ""
            for word in [*lexer, ";"]:
                hidden = "cargo" in word and re.search(r"[\s;&|()`]", word)
                assert not hidden, f"a quoted command is not read: {instruction}"
                if set(word) - set(";&|()"):
                    words.append(word)
                    continue
                if words:
                    steps.append(Step(folder, words))
                    if words[0] == "cd":
                        folder = posixpath.join(folder, words[1])
                words = []
    return steps


def target_of(copy):
    """Return the absolute path a COPY of one file writes."""
    return posixpath.normpath(posixpath.join(copy.folder, copy.words[-1]))


def lock_copies(program, dockerfile):
    """Return the place and the step of each COPY of a file named Cargo.lock."""
    return [
        (place, step)
        for place, step in enumerate(steps_of(QUIC_IUTS / program / dockerfile))
        if step.words[0] == "COPY"
        and any(posixpath.basename(word) == "Cargo.lock" for word in step.words)
    ]


def packages_of(program):
    """Return the packages of the lock file a program's Dockerfile copies."""
    [(_, copy)] = lock_copies(program, "Dockerfile")
    text = (QUIC_IUTS / program / copy.words[1]).read_text(encoding="utf-8")
    return tomllib.loads(text)["package"]


def versions_of(program, name):
    """Return every version a program's lock file names for one library."""
    return [
        package["version"]
        for package in packages_of(program)
        if package["name"] == name
    ]


@pytest.mark.parametrize("dockerfile", DOCKERFILES)
@pytest.mark.parametrize("program", PROGRAMS)
def test_cargo_only_builds_locked_and_tests_beside_the_lock_file(program, dockerfile):
    steps = steps_of(QUIC_IUTS / program / dockerfile)
    [checkout] = [
        place
        for place, step in enumerate(steps)
        if step.words[:2] == ["git", "checkout"]
    ]
    # Any word may be cargo: a RUN's options or a variable can stand before it.
    cargo_steps = [
        (place, step)
        for place, step in enumerate(steps)
        if any(posixpath.basename(word) == "cargo" for word in step.words)
    ]

    copies = lock_copies(program, dockerfile)
    assert len(copies) == 1, "one COPY of a Cargo.lock"
    [(copied, copy)] = copies
    # A second build without --locked would replace the programs of the first.
    assert [step.words[:3] for _, step in cargo_steps] == [
        ["cargo", "build", "--locked"],
        ["cargo", "test"],
    ]
    assert checkout < copied < cargo_steps[0][0]
    assert target_of(copy) == posixpath.join(steps[checkout].folder, "Cargo.lock")
    # cargo reads the list of the folder it runs in.
    assert {step.folder for _, step in cargo_steps} == {steps[checkout].folder}


@pytest.mark.parametrize("program", PROGRAMS)
def test_both_dockerfiles_copy_one_file_of_the_build_context(program):
    # The build context is the program's own folder. A COPY of a file that is
    # not in it fails the image.
    sources = {
        copy.words[1]
        for dockerfile in DOCKERFILES
        for _, copy in lock_copies(program, dockerfile)
    }

    assert len(sources) == 1
    context = (QUIC_IUTS / program).resolve()
    lock_file = (context / sources.pop()).resolve()
    assert lock_file.is_file()
    assert lock_file.is_relative_to(context)


@pytest.mark.parametrize("program", PROGRAMS)
def test_the_lock_file_names_each_library_version_once_with_its_checksum(program):
    packages = packages_of(program)
    named = [(package["name"], package["version"]) for package in packages]
    libraries = [
        package for package in packages if package["name"] not in OWN_PACKAGES[program]
    ]

    assert sorted(set(named)) == sorted(named)
    assert [name for name, _ in named if name in OWN_PACKAGES[program]] == (
        OWN_PACKAGES[program]
    )
    assert libraries
    assert [
        package["name"]
        for package in libraries
        if package.get("source") != CRATES_IO
        or not re.fullmatch(r"[0-9a-f]{64}", package.get("checksum", ""))
    ] == []


@pytest.mark.parametrize("program", PROGRAMS)
def test_the_lock_file_names_every_library_its_packages_depend_on(program):
    # A dependency is written as a name, with a version when the list names
    # several of that name.
    packages = packages_of(program)
    missing_or_unclear = [
        (package["name"], dependency)
        for package in packages
        for dependency in package.get("dependencies", [])
        if sum(
            dependency in (found["name"], f"{found['name']} {found['version']}")
            for found in packages
        )
        != 1
    ]

    assert any("dependencies" in package for package in packages)
    assert missing_or_unclear == []


@pytest.mark.parametrize("name", ["boring", "boring-sys"])
def test_quiches_lock_file_names_the_withdrawn_boring(name):
    # cargo takes a withdrawn version only when the lock file names it already,
    # and every version that quiche's commit accepts is withdrawn.
    assert versions_of("quiche", name) == ["2.1.0"]


def test_quinns_lock_file_names_one_rustls_webpki():
    # rustls-platform-verifier needs rustls-webpki's std feature and does not
    # ask for it. rustls does, but only for the rustls-webpki it uses itself. So
    # both must use the same one, and a second one shows that they do not.
    assert len(versions_of("quinn", "rustls-webpki")) == 1


@pytest.mark.parametrize(
    "instruction",
    [
        pytest.param("RUN <<EOF\ncargo fetch\nEOF", id="heredoc"),
        pytest.param('RUN ["cargo", "fetch"]', id="exec form"),
        pytest.param("run cargo fetch", id="lower case"),
        pytest.param('RUN bash -c "cargo fetch"', id="quoted command"),
    ],
)
def test_an_instruction_that_steps_of_cannot_read_fails_it(tmp_path, instruction):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(f"FROM base\n{instruction}\n", encoding="utf-8")

    with pytest.raises(AssertionError, match=re.escape(instruction.split("\n")[0])):
        steps_of(dockerfile)


def test_a_hash_starts_a_comment_only_at_the_start_of_a_word(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text(
        "RUN curl https://x/y#z && cargo fetch '#a' # cargo update\n",
        encoding="utf-8",
    )

    assert [step.words for step in steps_of(dockerfile)] == [
        ["curl", "https://x/y#z"],
        ["cargo", "fetch", "#a"],
    ]
