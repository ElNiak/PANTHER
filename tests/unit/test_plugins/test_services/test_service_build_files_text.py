"""What the text of the services' Dockerfiles must and must not hold.

A Dockerfile has comments only on lines of their own, so no ARG line of a base
image's or an IUT's Dockerfile carries one behind its value. No FROM line asks
for ``--platform=$TARGETPLATFORM``, which BuildKit calls redundant and warns
of.

Every plain Dockerfile that installs with apt, and lsquic's Buildx file, fetch
apt's package lists before each install, in the same RUN. Only the order is
read here, and an ``echo`` that names apt and one of its commands counts as
that command; an update whose failure is masked is
``test_a_failed_build_step_fails_the_image``'s matter. All of these files but
quic_go's also empty the lists after the install. The other Buildx files are
read for neither. Two files could not pass the second check: quic_go's plain
file leaves the lists in its image, and the first RUN of the builder and of the
minimal stage in the base image's ``Dockerfile.buildkit`` keeps them in a cache
mount, outside the image.

The last stage of both lsquic files makes lsquic's default document root, with
a page in it. ``sh`` runs the step that makes it in a temporary folder, with
every word quoted and every absolute path made relative, so the step writes
nowhere else. The step runs as root (or ``USER_N``), also when its stage takes
the user from an earlier one, and no later COPY, ADD, VOLUME or RUN names the
folder or one above it. A later step that reaches it in another way is not
seen: through a variable or a WORKDIR, by a relative name of a folder above it
or by a pattern that matches it.

No RUN step starts a program its image was built for, also not to check it with
``--help`` or ``--version``: a program that takes the option for something else
starts its server, and the build never ends. A step may check that the file is
there, as the step that compiles picoquic does. This is a control of the usual
form, a command that starts with the program's path or name. One that starts
with a path is refused unless ``PATH_COMMANDS`` names it: the scripts that
prepare a source tree, a toolchain and a test suite, which end by themselves. A
bare name is a tool (``cmake --version``, ``cargo test``, ``make check``) unless
a version config names it as a service's program. Not seen are a program behind
a variable without a slash, behind a starter such as ``timeout`` or ``python3``,
behind a redirection or ``eval``, in a here-document, a make target or a script
(also that of ``sh -c``), as a bare name in the exec form, and ``cargo run``.

The Ivy tester's Dockerfiles belong to its own repository. Only the control of
the programs reads them, and it is skipped for them where the submodule is not
checked out. Nothing here calls Docker.
"""

import os
import re
import shlex
import subprocess
from pathlib import Path, PurePosixPath

import pytest
import yaml

import panther.plugins.services
from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig
from tests._dockerfile_text import dockerfile_instructions

SERVICES = Path(panther.plugins.services.__file__).parent
#: The folder of the Ivy tester, a repository of its own.
IVY_TESTER = "panther_ivy"
LSQUIC_FILES = ["iut/quic/lsquic/Dockerfile", "iut/quic/lsquic/Dockerfile.buildkit"]
#: The files that must leave none of apt's package lists in their image.
APT_FILES = [
    "Dockerfile",
    "iut/bgp/frr_bgp/Dockerfile",
    *LSQUIC_FILES,
    "iut/quic/mvfst/Dockerfile",
    "iut/quic/picoquic/Dockerfile",
    "iut/quic/picoquic_shadow/Dockerfile",
    "iut/quic/quiche/Dockerfile",
    "iut/quic/quinn/Dockerfile",
]
#: The apt commands that decide whether an install finds its package lists.
APT_STEP = re.compile(
    r"\bapt(?:-get)?\b[^&|;]*?(?<=[\s\"'])(update|install)(?=[\s\"'&|;)]|$)"
    r"|rm -rf (/var/lib/apt/lists)/\*"
)
#: What the step that makes the document root may run and be joined with: none
#: of it removes a file, and none starts a program of its own.
STEP_COMMANDS = {"mkdir", "echo", "printf", "chmod"}
STEP_OPERATORS = {"&&", ";", ">", ">>"}
#: The commands a RUN may start by a path. All of them end by themselves.
PATH_COMMANDS = {
    "./autogen.sh",  # these two prepare gperftools' source tree
    "./configure",
    "./picoquic_ct",  # picoquic's test suite
    "/usr/local/go/bin/go",  # the Go toolchain
}
#: The shell's own words that may stand in front of a command.
SHELL_WORDS = {"!", "{", "do", "elif", "else", "if", "then", "until", "while"}
#: The users that may write below the root folder.
ROOT_USERS = {"root", "0", "$USER_N", "${USER_N}"}


def service_build_files():
    """Return the services' Dockerfiles, as sorted paths under ``SERVICES``."""
    found = []
    for folder, folders, names in os.walk(SERVICES):
        folders[:] = [name for name in folders if name != IVY_TESTER]
        found += [
            Path(folder, name).relative_to(SERVICES).as_posix()
            for name in names
            if name.startswith("Dockerfile")
        ]
    return sorted(found)


BUILD_FILES = service_build_files()


def instructions(relative_path):
    """Return a file's instructions as (keyword, rest) pairs."""
    found = []
    for text in dockerfile_instructions(SERVICES / relative_path):
        keyword, *rest = text.split(None, 1)
        found.append((keyword.upper(), "".join(rest)))
    return found


def arguments_of(relative_path, wanted):
    """Return the text behind the keyword of each ``wanted`` instruction."""
    return [rest for keyword, rest in instructions(relative_path) if keyword == wanted]


def apt_steps(text):
    """Return a RUN's apt steps in order: ``update``, ``install`` or ``empty``."""
    return [step.group(1) or "empty" for step in APT_STEP.finditer(text)]


def lists_are_there_after(steps):
    """Return whether apt's package lists are there after a RUN's ``steps``.

    A RUN starts without them: the base image holds none.
    """
    return [step for step in steps if step != "install"][-1:] == ["update"]


#: The files whose installs are read: each plain one that installs with apt, and
#: lsquic's.
INSTALL_FILES = [
    path
    for path in BUILD_FILES
    if path in LSQUIC_FILES
    or (
        not path.endswith(".buildkit")
        and any("install" in apt_steps(text) for text in arguments_of(path, "RUN"))
    )
]


def words_of(text, operators=False):
    """Give a text's words one by one as ``sh`` does, quotes read and dropped.

    A ``#`` is a character like any other. With ``operators``, a run of the
    characters ``();<>|&`` outside quotes is a word of its own.
    """
    words = shlex.shlex(text, posix=True, punctuation_chars=operators)
    words.whitespace_split = True
    words.commenters = ""
    yield from words


def holds_a_comment(text):
    """Return whether a word outside quotes starts with ``#``.

    Reading stops at that word: a comment's own quotes need no partner.
    """
    return any(word.startswith("#") for word in words_of(text))


def is_operator(word):
    return not word.strip("();<>|&") and word != ""


def hides_an_operator(text):
    r"""Return whether a text quotes a word made of operator characters alone.

    ``sh`` takes ``">"`` and ``\>`` for text; ``words_of`` gives both as ``>``.
    """
    kept = shlex.shlex(text, punctuation_chars=True)
    kept.whitespace_split = True
    kept.commenters = ""
    return re.search(r"\\[();<>|&]", text) is not None or any(
        is_operator(word.strip("\"'")) and not is_operator(word) for word in kept
    )


def commands_of(words):
    """Split a step's words at each operator that is no redirection."""
    commands = [[]]
    for word in words:
        if is_operator(word) and not set(word) & set("<>"):
            commands.append([])
        else:
            commands[-1].append(word)
    return commands


def makes(folder, words):
    """Return whether one of a step's commands is a ``mkdir`` of ``folder``."""
    return any(
        command[:1] == ["mkdir"] and folder in [word.rstrip("/") for word in command]
        for command in commands_of(words)
    )


def shell_text(text):
    """Return a RUN's text without the ``--`` flags in front of its command."""
    return re.sub(r"^(?:--\S+\s+)+", "", text)


def service_programs():
    """Return the file names of the programs the version configs start.

    Without mvfst's ``echo``: that bare name is the shell's own command.
    """
    names = set()
    for path in SERVICES.glob("iut/*/*/version_configs/*.yaml"):
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        for role in ("server", "client"):
            binary = (config.get(role) or {}).get("binary") or {}
            if "name" in binary:
                names.add(PurePosixPath(binary["name"]).name)
    return names - {"echo"}


SERVICE_PROGRAMS = service_programs()


def built_programs_started(text):
    """Return the commands of a RUN's text that start a built program.

    Shell words and assignments in front of a command are left out.
    """
    started = []
    for command in commands_of(words_of(shell_text(text), operators=True)):
        while command and (command[0] in SHELL_WORDS or re.match(r"\w+=", command[0])):
            command = command[1:]
        program = command[0] if command else ""
        if PurePosixPath(program).name in SERVICE_PROGRAMS or (
            "/" in program and program not in PATH_COMMANDS
        ):
            started.append(" ".join(command))
    return started


def user_at(found, place):
    """Return the user the instruction at ``place`` runs as, without its group.

    A stage with no USER line before it takes the user of the stage that its
    FROM names. An image from outside the file counts as run by root.
    """
    start = max(i for i in range(place) if found[i][0] == "FROM")
    users = [text for keyword, text in found[start:place] if keyword == "USER"]
    if users:
        return users[-1].split(":")[0]
    image = next(word for word in found[start][1].split() if word[:2] != "--")
    froms = [i for i in range(start + 1) if found[i][0] == "FROM"]
    for stage, stage_end in zip(froms, froms[1:]):
        words = found[stage][1].lower().split()
        if words[-2:] == ["as", image.lower()]:
            return user_at(found, stage_end)
    return "root"


def names_folder_or_one_above(folder, text):
    """Return whether ``text`` holds ``folder``, or a folder that holds it.

    ``folder`` counts with and without its first slash, and with a path below
    it; a folder above it counts alone or with ``/`` or ``/*`` behind it. The
    root folder does not count.
    """
    above = [str(path) for path in PurePosixPath(folder).parents][:-1]
    patterns = [rf"(?<![\w/-])/?{re.escape(folder.lstrip('/'))}(?![\w.-])"]
    patterns += [rf"(?<![\w./-]){re.escape(path)}/?\*?(?![\w./*-])" for path in above]
    return any(re.search(pattern, text) for pattern in patterns)


def script_below_the_working_folder(words):
    """Write a step's words back as a script that writes only below its folder.

    Every word is quoted, so ``sh`` expands nothing, and an absolute path is
    made relative.
    """
    moved = [
        word if is_operator(word) else f".{word}" if word.startswith("/") else word
        for word in words
    ]
    assert not [
        word for word in moved if word.startswith("/") or ".." in word.split("/")
    ]
    return " ".join(word if is_operator(word) else shlex.quote(word) for word in moved)


def test_the_build_files_of_every_kind_of_service_are_found():
    assert {
        "Dockerfile",
        "Dockerfile.buildkit",
        "iut/bgp/frr_bgp/Dockerfile",
        "iut/minip/ping_pong/Dockerfile.buildkit",
        *LSQUIC_FILES,
    } <= set(BUILD_FILES)
    assert not [path for path in BUILD_FILES if IVY_TESTER in path]


def test_the_plain_build_files_that_install_with_apt_are_found():
    assert {"iut/quic/quic_go/Dockerfile", *APT_FILES} <= set(INSTALL_FILES)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("apt-get --option Dpkg::Use-Pty=0 install -y jq", ["install"]),
        ('apt-get -o "Acquire::http::User-Agent=a b" install -y jq', ["install"]),
        ('["apt-get", "install", "-y", "jq"]', ["install"]),
        (
            "--mount=type=cache,target=/var/lib/apt/lists apt-get update && "
            "apt install -y jq && rm -rf /var/lib/apt/lists/*",
            ["update", "install", "empty"],
        ),
        ("apt-get update; apt-get install -y jq", ["update", "install"]),
        ("apt-get remove -y update-notifier && apt-get install -y jq", ["install"]),
        (
            "apt-get -o Dir::Etc::sourcelist=/etc/apt/update.list install -y jq",
            ["install"],
        ),
        ("apt-get purge -y install-info", []),
        ("apt-get clean && make install", []),
    ],
)
def test_apts_steps_are_read_from_each_form_of_the_command(text, expected):
    assert apt_steps(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("USER_N=root  # Define USER_N with default value", True),
        ("USER_N=root #the user's name", True),
        ('TITLE="a # inside quotes"', False),
        ("COLOUR=a#b", False),
        ("USER_N=root", False),
    ],
)
def test_a_comment_is_told_from_a_value_that_holds_a_hash(text, expected):
    assert holds_a_comment(text) is expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ('echo "<p>a && b</p>" > /page', False),
        ('echo "<p></p>" ">" /page', True),
        ("echo a '&&' b", True),
        (r"echo a \> /page", True),
    ],
)
def test_a_quoted_operator_is_told_from_a_real_one(text, expected):
    assert hides_an_operator(text) is expected


@pytest.mark.parametrize(
    "last_stage, expected",
    [
        ([("FROM", "base AS runtime")], "nobody"),
        ([("FROM", "--platform=linux/amd64 BASE")], "nobody"),
        ([("FROM", "base"), ("USER", "root:root")], "root"),
        ([("FROM", "ubuntu:20.04")], "root"),
    ],
)
def test_a_stage_takes_the_user_of_the_stage_it_is_built_from(last_stage, expected):
    found = [("FROM", "ubuntu:20.04 AS base"), ("USER", "nobody"), *last_stage]

    assert user_at([*found, ("RUN", "true")], len(found)) == expected


@pytest.mark.parametrize("relative_path", BUILD_FILES)
def test_no_arg_line_carries_a_comment(relative_path):
    commented = [
        text for text in arguments_of(relative_path, "ARG") if holds_a_comment(text)
    ]

    assert commented == []


@pytest.mark.parametrize("relative_path", BUILD_FILES)
def test_no_from_line_asks_for_the_target_platform(relative_path):
    stages = arguments_of(relative_path, "FROM")

    assert stages
    assert [text for text in stages if re.search(r"\$\{?TARGETPLATFORM", text)] == []


@pytest.mark.parametrize("relative_path", INSTALL_FILES)
def test_a_build_file_fetches_apts_lists_before_each_install(relative_path):
    installs = 0
    for text in arguments_of(relative_path, "RUN"):
        steps = apt_steps(text)
        for place, step in enumerate(steps):
            if step == "install":
                installs += 1
                assert lists_are_there_after(steps[:place]), text

    assert installs


@pytest.mark.parametrize("relative_path", APT_FILES)
def test_a_build_file_leaves_none_of_apts_lists_in_its_image(relative_path):
    steps = [apt_steps(text) for text in arguments_of(relative_path, "RUN")]

    assert [step for step in steps if lists_are_there_after(step)] == []
    assert any("empty" in step for step in steps)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("rm -rf /var/www", True),
        ("empty/ /var/www/", True),
        ('["/var/www/html"]', True),
        ("cd / && rm -rf var/www", True),
        ("cd /var && rm -rf www", True),
        ("cd /srv && rm -rf ../var/www", True),
        ("rm -rf /var/*", True),
        ('["/var"]', True),
        ("rm -rf /var/lib/apt/lists/*", False),
        ("mkdir -p /var/www2 /srv/var /srv/var/www", False),
        ("cd / && true", False),
    ],
)
def test_a_step_that_can_reach_the_document_root_is_told_by_its_text(text, expected):
    assert names_folder_or_one_above("/var/www", text) is expected


@pytest.mark.parametrize("relative_path", LSQUIC_FILES)
def test_lsquics_last_stage_makes_its_default_document_root_with_a_page(
    relative_path, tmp_path
):
    doc_root = LsquicConfig().doc_root
    found = instructions(relative_path)
    last_from = max(i for i, (keyword, _) in enumerate(found) if keyword == "FROM")
    places = [
        i
        for i, (keyword, text) in enumerate(found)
        if i > last_from
        and keyword == "RUN"
        and doc_root in text
        and makes(doc_root, words_of(shell_text(text), operators=True))
    ]
    assert places, f"no RUN of the last stage makes {doc_root}"
    place = places[0]

    assert user_at(found, place) in ROOT_USERS
    assert [
        text
        for keyword, text in found[place + 1 :]
        if keyword in {"COPY", "ADD", "VOLUME", "RUN"}
        and names_folder_or_one_above(doc_root, text)
    ] == []

    step = shell_text(found[place][1])
    assert not hides_an_operator(step)
    words = list(words_of(step, operators=True))
    assert {word for word in words if is_operator(word)} <= STEP_OPERATORS
    assert {command[0] for command in commands_of(words) if command} <= STEP_COMMANDS
    script = script_below_the_working_folder(words)
    subprocess.run(["/bin/sh", "-c", script], cwd=tmp_path, check=True)
    page = tmp_path / doc_root.lstrip("/") / "index.html"
    assert "lsquic" in page.read_text(encoding="utf-8")


def test_the_programs_of_the_services_are_read_from_their_version_configs():
    assert {
        "picoquicdemo",
        "http3_server.py",
        "quiche-client",
        "miniP_server",
        "bgpd",
    } <= SERVICE_PROGRAMS


@pytest.mark.parametrize(
    "text, expected",
    [
        ("make && ./picoquicdemo --help", ["./picoquicdemo --help"]),
        ("cd /opt/x; (./bin/http_server || true)", ["./bin/http_server"]),
        ("/opt/x/new_program --version", ["/opt/x/new_program --version"]),
        ('"${HOME}/bin/new_program"', ["${HOME}/bin/new_program"]),
        ("picoquicdemo -h > /dev/null", ["picoquicdemo -h > /dev/null"]),
        ("if ! ./tool -V; then exit 1; fi", ["./tool -V"]),
        ("LOG=1 ./tool", ["./tool"]),
        ("--mount=type=cache,target=/c ./tool", ["./tool"]),
        ("make && (./picoquic_ct || true)", []),
        ("(cargo test || true) && make test && make check", []),
        ("cmake --version && python3 -V", []),
        ("true", []),
        ("./autogen.sh && ./configure && make install", []),
        ("cd /opt/x; /usr/local/go/bin/go build -o server/server main.go", []),
        ("test -f /opt/x/picoquicdemo && echo ./picoquicdemo", []),
        ("[ -x ./tool ] && cp ./tool /usr/local/bin/tool", []),
        ('[ "$A" = "b" ] || exit 1', []),
        ("command -v picoquicdemo", []),
        ("bash -eu build_helper.sh -s", []),
    ],
)
def test_a_step_that_starts_a_built_program_is_told_from_one_that_ends(text, expected):
    assert built_programs_started(text) == expected


@pytest.mark.parametrize(
    "relative_path",
    [
        *BUILD_FILES,
        f"testers/{IVY_TESTER}/Dockerfile",
        f"testers/{IVY_TESTER}/Dockerfile.buildkit",
    ],
)
def test_no_build_step_starts_a_program_that_the_image_was_built_for(relative_path):
    folder = (SERVICES / relative_path).parent
    if folder.name == IVY_TESTER and not (folder / "panther_ivy.py").is_file():
        pytest.skip("the panther_ivy submodule is not checked out")
    steps = arguments_of(relative_path, "RUN")

    assert steps
    assert [start for text in steps for start in built_programs_started(text)] == [], (
        "check that the file is there instead, or name a command that ends by "
        "itself in PATH_COMMANDS"
    )


@pytest.mark.parametrize("name", ["Dockerfile", "Dockerfile.buildkit"])
def test_the_step_that_compiles_picoquic_checks_that_its_program_is_there(name):
    steps = [
        commands_of(words_of(shell_text(text), operators=True))
        for text in arguments_of(f"iut/quic/picoquic/{name}", "RUN")
    ]
    compile_step = [commands for commands in steps if ["make"] in commands][-1]

    assert ["test", "-f", "/opt/picoquic/picoquicdemo"] in compile_step
