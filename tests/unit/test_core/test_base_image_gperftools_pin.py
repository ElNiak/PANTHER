"""Both base-image Dockerfiles take gperftools' sources from one pinned tag.

``sh`` runs the step that fetches gperftools as each file writes it, with the
repository's URL and the image's paths replaced by temporary ones, against a
local repository whose branch has moved past the tag. The BuildKit file keeps a
clone in a cache that other checkouts of PANTHER share, so its step also runs
with a clone already there. Nothing here builds gperftools or calls Docker.
"""

import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest

import panther.plugins.services

SERVICES = Path(panther.plugins.services.__file__).parent
PLAIN = "Dockerfile"
BUILDKIT = "Dockerfile.buildkit"
REPOSITORY = "https://github.com/gperftools/gperftools"

#: git reads no configuration of this machine and reaches no network.
GIT_ENV = {
    **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_ALLOW_PROTOCOL": "file",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}


def named_tags(dockerfile):
    """Return every gperftools release tag the file names, in order."""
    return re.findall(r"\bgperftools-\d[\w.]*", (SERVICES / dockerfile).read_text())


def fetch_step(dockerfile):
    """Return the script of the file's one RUN that names gperftools' repository."""
    joined = (SERVICES / dockerfile).read_text().replace("\\\n", " ")
    steps = [
        line
        for line in joined.splitlines()
        if line.startswith("RUN ") and REPOSITORY in line
    ]
    assert len(steps) == 1, steps
    return re.sub(r"--mount=\S+", "", steps[0].removeprefix("RUN "))


def git(*arguments, cwd):
    """Run git in ``cwd`` and fail the test when it fails."""
    subprocess.run(
        ["git", *arguments], cwd=cwd, env=GIT_ENV, check=True, capture_output=True
    )


class Build:
    """The places one Dockerfile's fetch step uses, all under ``root``."""

    def __init__(self, dockerfile, root):
        self.dockerfile = dockerfile
        self.upstream = root / "upstream"
        self.cache = root / "cache"
        self.tree = root / "tree"
        self.upstream.mkdir()
        git("init", "--initial-branch=master", cwd=self.upstream)

    def commit(self, sources):
        """Make ``sources`` the newest commit of the repository's branch."""
        (self.upstream / "sources").write_text(sources)
        git("add", "sources", cwd=self.upstream)
        git("commit", "-m", sources, cwd=self.upstream)

    def tag(self):
        """Tag the newest commit with each tag the Dockerfile names."""
        for name in named_tags(self.dockerfile):
            git("tag", name, cwd=self.upstream)

    def keep_a_clone(self):
        """Put a clone of the repository's branch in the cache."""
        git("clone", "--no-tags", self.upstream, self.cache, cwd=self.upstream)

    def fetch(self):
        """Run the Dockerfile's fetch step and return the finished process."""
        places = {
            REPOSITORY: self.upstream,
            "/tmp/git-cache/gperftools": self.cache,
            "/tmp/gperftools": self.tree,
            "/gperftools": self.tree,
        }
        known = "|".join(re.escape(place) for place in places)
        step = fetch_step(self.dockerfile)
        # The step runs on this host, so it may name no place but the replaced ones.
        assert "/" not in re.sub(known, "", step), step
        script = re.sub(
            known, lambda found: shlex.quote(str(places[found.group()])), step
        )
        return subprocess.run(
            ["sh", "-c", script],
            cwd=self.upstream.parent,
            env=GIT_ENV,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )

    def fetched_sources(self):
        """Run the fetch step and return the sources it leaves for the build."""
        result = self.fetch()
        assert result.returncode == 0, result.stderr
        return (self.tree / "sources").read_text()


def test_both_files_name_the_same_tag_once():
    plain = named_tags(PLAIN)
    assert len(plain) == 1
    assert named_tags(BUILDKIT) == plain


@pytest.mark.parametrize("dockerfile", [PLAIN, BUILDKIT])
def test_an_empty_cache_builds_the_tag(dockerfile, tmp_path):
    build = Build(dockerfile, tmp_path)
    build.commit("tagged")
    build.tag()
    build.commit("newest")

    assert build.fetched_sources() == "tagged"


@pytest.mark.parametrize("cloned", ["before the tag", "after the tag"])
def test_a_cached_clone_builds_the_tag_and_can_still_be_pulled(cloned, tmp_path):
    build = Build(BUILDKIT, tmp_path)
    build.commit("oldest")
    if cloned == "before the tag":
        build.keep_a_clone()
    build.commit("tagged")
    build.tag()
    build.commit("newer")
    if cloned == "after the tag":
        build.keep_a_clone()

    assert build.fetched_sources() == "tagged"

    # What a checkout that does not pin the tag runs in the shared cache.
    build.commit("newest")
    git("pull", cwd=build.cache)
    assert (build.cache / "sources").read_text() == "newest"


def test_the_clone_an_earlier_build_cached_builds_the_tag_again(tmp_path):
    build = Build(BUILDKIT, tmp_path)
    build.commit("tagged")
    build.tag()
    build.commit("newest")
    build.fetched_sources()
    build.tree.rename(tmp_path / "earlier_tree")

    assert build.fetched_sources() == "tagged"


@pytest.mark.parametrize(
    "dockerfile, cached",
    [(PLAIN, False), (BUILDKIT, False), (BUILDKIT, True)],
    ids=["plain", "buildkit-empty-cache", "buildkit-cached-clone"],
)
def test_a_repository_without_the_tag_fails_the_build(dockerfile, cached, tmp_path):
    build = Build(dockerfile, tmp_path)
    build.commit("newest")
    if cached:
        build.keep_a_clone()

    assert build.fetch().returncode != 0
