"""The picoquic images compile each version's own picotls and picoquic.

``sh`` runs the step that builds the dependencies and the step that builds
picoquic, in the picoquic and picoquic_shadow BuildKit files, as each file
writes it: the image's ``/opt`` and ``/tmp`` are replaced by temporary folders,
and git, cmake, make and jq by stand-ins that compile nothing. A builder keeps
its cache mounts from one version to the next, so the steps run with the trees
an earlier build of another version left in those caches: no file of them may
reach the build. A first build leaves no compiled file in a cache its step
mounts, and the dependency step still takes picotls from its cached clone.
Nothing here calls Docker.
"""

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

import panther.plugins.services.iut.quic

QUIC_IUTS = Path(panther.plugins.services.iut.quic.__file__).parent
DOCKERFILES = ["picoquic/Dockerfile.buildkit", "picoquic_shadow/Dockerfile.buildkit"]
#: Text found only in the RUN of each step.
DEPENDENCY_STEP = "$DEPENDENCIES"
PICOQUIC_STEP = 'git clone -- "${SOURCE_REPOSITORY}" picoquic'
STEPS = [
    (dockerfile, step, folder)
    for dockerfile in DOCKERFILES
    for step, folder in ((DEPENDENCY_STEP, "picotls"), (PICOQUIC_STEP, "picoquic"))
]
STEP_IDS = [f"{dockerfile}-{folder}" for dockerfile, _, folder in STEPS]
PICOTLS_URL = "https://github.com/h2o/picotls.git"
PICOTLS_PIN = "picotls-pin-of-this-version"
PICOQUIC_PIN = "picoquic-pin-of-this-version"
#: The pin each folder's stand-in checkout writes into its source.
PINS = {"picotls": PICOTLS_PIN, "picoquic": PICOQUIC_PIN}
#: What the stand-in cmake and make write: configured or compiled code.
BUILT_HERE = "by this build"
#: What every file an earlier build of another version left holds.
ANOTHER_VERSION = "another version"
#: The trees the caches of a builder hold after a build of another version:
#: picotls's build tree, picoquic's CMake cache and objects, and a picotls
#: clone checked out at the other version.
EARLIER_CACHES = {
    "tmp/build-cache/picotls/source.h": "source of another version",
    "tmp/build-cache/picotls/libpicotls-core.a": "compiled by another version",
    "tmp/build-cache/picotls/CMakeCache.txt": "configured by another version",
    "tmp/picoquic-build/cmake_cache/CMakeCache.txt": "configured by another version",
    "tmp/picoquic-build/cmake_cache/CMakeFiles/tls_api.c.o": (
        "compiled by another version"
    ),
    "tmp/picoquic-build/cmake_cache/Makefile": "configured by another version",
    "tmp/git-cache/picotls/source.h": "source of another version",
}
#: The absolute paths a step may name besides its temporary folders: it only
#: passes them on, to a redirect or to cmake's environment.
PASSED_ON = {"/dev/null", "/usr/include/openssl"}

GIT = """\
printf 'git %s\\n' "$*" >> "$STUB_LOG"
case "$1" in
clone)
    shift
    [ "$1" = "--" ] && shift
    mkdir "$2" && printf 'source as cloned\\n' > "$2/source.h" ;;
checkout)
    printf 'source of %s\\n' "$2" > source.h ;;
esac
"""
CMAKE = f"""\
printf 'cmake in %s\\n' "${{PWD##*/}}" >> "$STUB_LOG"
[ -f CMakeCache.txt ] || printf 'configured {BUILT_HERE}\\n' > CMakeCache.txt
mkdir -p CMakeFiles
"""
# make links what it finds compiled; the stand-in names each file of another
# version it finds in the folder it builds, then compiles.
MAKE = f"""\
[ "$1" = check ] && exit 0
printf 'make in %s sees %s\\n' "${{PWD##*/}}" "$(cat source.h)" >> "$STUB_LOG"
grep -rl '{ANOTHER_VERSION}' . | sed "s|^|another version's file in ${{PWD##*/}}: |" \\
    >> "$STUB_LOG"
mkdir -p CMakeFiles
printf 'compiled {BUILT_HERE}\\n' > CMakeFiles/object.o
printf '#!/bin/sh\\n' > picoquicdemo
printf '#!/bin/sh\\n' > picoquic_ct
chmod +x picoquicdemo picoquic_ct
"""
# jq as the step calls it: `jq -c '.[]'` and `jq -r '.<field>'`.
JQ = """\
import json, sys

value = json.load(sys.stdin)
expression = sys.argv[-1]
items = value if expression == ".[]" else [value[expression[1:]]]
for item in items:
    raw = "-r" in sys.argv[1:-1] and isinstance(item, str)
    print(item if raw else json.dumps(item, separators=(",", ":")))
"""


def run_steps(dockerfile):
    """Return the file's RUN instructions as (cache mount targets, script).

    Comment lines go, as Docker drops them even inside a continued
    instruction, and continued lines are joined.
    """
    steps = []
    pending = ""
    for line in (QUIC_IUTS / dockerfile).read_text().splitlines():
        if line.strip().startswith("#"):
            continue
        if line.rstrip().endswith("\\"):
            pending += line.rstrip()[:-1] + " "
            continue
        instruction, pending = (pending + line).strip(), ""
        if not instruction.startswith("RUN "):
            continue
        script, mounts = instruction[len("RUN ") :].lstrip(), []
        while script.startswith("--"):
            flag, script = script.split(None, 1)
            options = dict(
                option.split("=", 1)
                for option in flag.removeprefix("--mount=").split(",")
            )
            if flag.startswith("--mount=") and options.get("type") == "cache":
                mounts.append(options["target"])
        steps.append((mounts, script))
    return steps


def find_step(dockerfile, text):
    """Return the cache mount targets and script of the file's RUN holding text."""
    found = [
        (mounts, script) for mounts, script in run_steps(dockerfile) if text in script
    ]
    assert len(found) == 1, found
    return found[0]


def default_repository(dockerfile):
    """Return the default of the file's ``ARG SOURCE_REPOSITORY``."""
    text = (QUIC_IUTS / dockerfile).read_text()
    return re.search(r"^ARG SOURCE_REPOSITORY=(\S+)$", text, re.M).group(1)


def host_script(script, root):
    """Return the step's script with the image's /opt and /tmp under ``root``.

    The script runs on this host, so every absolute path it then names must
    lie under ``root``, apart from the ones it only passes on.
    """
    assert re.fullmatch(r"[\w./-]+", str(root)), root
    rewritten = re.sub(
        r"(?<![\w./])/(opt|tmp)(?![\w.-])",
        lambda found: f"{root}/{found.group(1)}",
        script,
    )
    lexer = shlex.shlex(rewritten, posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    for word in lexer:
        for path in (word, word.partition("=")[2]):
            if path.startswith("/") and path not in PASSED_ON:
                assert path.startswith(f"{root}/"), (path, rewritten)
    return rewritten


class Builder:
    """A builder's caches and one image's folders, all under ``root``."""

    def __init__(self, dockerfile, root):
        self.dockerfile = dockerfile
        self.root = root
        self.log = root / "stand-ins.log"
        self.images = 0
        self.stubs = root / "stand-ins"
        self.stubs.mkdir()
        for name, body in (("git", GIT), ("cmake", CMAKE), ("make", MAKE)):
            self.stand_in(name, body)
        program = self.stubs / "jq.py"
        program.write_text(JQ)
        python = shlex.quote(sys.executable)
        self.stand_in("jq", f'exec {python} {shlex.quote(str(program))} "$@"\n')

    def stand_in(self, name, body):
        """Write an executable stand-in for ``name``."""
        stub = self.stubs / name
        stub.write_text(f"#!/bin/sh\n{body}")
        stub.chmod(0o755)

    def keep_earlier_caches(self):
        """Fill the caches with the trees a build of another version left."""
        for relative, content in EARLIER_CACHES.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content + "\n")

    def run(self, step):
        """Run the step in a new image; return its log lines, checked to end at 0."""
        mounts, script = find_step(self.dockerfile, step)
        image = self.root / "opt"
        if image.exists():
            self.images += 1
            image.rename(self.root / f"earlier-image-{self.images}")
        image.mkdir()
        for target in mounts:
            (self.root / target.lstrip("/")).mkdir(parents=True, exist_ok=True)
        self.log.write_text("")
        dependencies = [{"name": "picotls", "url": PICOTLS_URL, "commit": PICOTLS_PIN}]
        result = subprocess.run(
            ["/bin/sh", "-c", host_script(script, self.root)],
            cwd=self.root,
            env={
                "PATH": f"{self.stubs}:/usr/bin:/bin",
                "HOME": str(self.root),
                "STUB_LOG": str(self.log),
                "DEPENDENCIES": json.dumps(dependencies, separators=(",", ":")),
                "VERSION": PICOQUIC_PIN,
                "SOURCE_REPOSITORY": default_repository(self.dockerfile),
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        return self.log.read_text().splitlines()

    def built_files_in(self, target):
        """Return each file under a cache target that holds configured or built code."""
        cache = self.root / target.lstrip("/")
        return sorted(
            str(path.relative_to(cache))
            for path in cache.rglob("*")
            if path.is_file() and BUILT_HERE in path.read_text(errors="replace")
        )


@pytest.mark.parametrize("dockerfile, step, folder", STEPS, ids=STEP_IDS)
def test_no_file_of_another_versions_build_reaches_the_build(
    dockerfile, step, folder, tmp_path
):
    """With the caches holding another version's trees, make sees only its own.

    The checkout of this version's pin is what make compiles; no file of
    picotls's build tree or picoquic's CMake cache and objects, saved by
    another version, lies in the folder it builds.
    """
    builder = Builder(dockerfile, tmp_path)
    builder.keep_earlier_caches()

    log = builder.run(step)

    assert [line for line in log if line.startswith("make in")] == [
        f"make in {folder} sees source of {PINS[folder]}"
    ]
    assert [line for line in log if line.startswith("another version's")] == []


@pytest.mark.parametrize("dockerfile, step, folder", STEPS, ids=STEP_IDS)
def test_a_first_build_leaves_no_compiled_file_in_a_cache_it_mounts(
    dockerfile, step, folder, tmp_path
):
    """Every cache the step mounts holds no configured or compiled file after it."""
    builder = Builder(dockerfile, tmp_path)
    mounts, _ = find_step(dockerfile, step)

    log = builder.run(step)

    assert f"make in {folder} sees source of {PINS[folder]}" in log
    assert {target: builder.built_files_in(target) for target in mounts} == {
        target: [] for target in mounts
    }


@pytest.mark.parametrize("dockerfile", DOCKERFILES)
def test_the_dependency_step_still_takes_picotls_from_its_cached_clone(
    dockerfile, tmp_path
):
    """The first build clones picotls into the git cache; the next one reuses it.

    The cached clone is saved before anything is compiled, and the next build
    fetches it and checks out its own pin again, so it compiles that pin.
    """
    builder = Builder(dockerfile, tmp_path)
    mounts, _ = find_step(dockerfile, DEPENDENCY_STEP)
    assert "/tmp/git-cache" in mounts

    first = builder.run(DEPENDENCY_STEP)
    second = builder.run(DEPENDENCY_STEP)

    git = [line for line in first if line.startswith("git ")]
    assert git[:2] == [
        f"git clone {PICOTLS_URL} picotls",
        f"git checkout {PICOTLS_PIN}",
    ]
    cached = tmp_path / "tmp/git-cache/picotls/source.h"
    assert cached.read_text() == f"source of {PICOTLS_PIN}\n"
    git = [line for line in second if line.startswith("git ")]
    assert git[:2] == ["git fetch", f"git checkout {PICOTLS_PIN}"]
    assert f"make in picotls sees source of {PICOTLS_PIN}" in second
