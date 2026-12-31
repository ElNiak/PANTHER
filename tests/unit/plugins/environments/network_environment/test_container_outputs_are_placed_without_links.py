"""Localhost and Shadow place a container's outputs without following its links.

Both mount the whole output folder in the container, which can so replace any
folder of the run by a link, at any time. What ``docker cp`` brings out goes to a
folder outside the mounted one and is then put in its place: an entry whose place
is a link, or lies below one, is not copied, a WARNING names it, and nothing is
written where the link points. A run that leaves no such link collects what it
collected, with the same modes.

Docker is stood in: its ``docker cp`` follows a link at the destination it is
given, merges folders, and replaces the files it finds below.
"""

import errno
import logging
import os
import resource
import shutil
import signal
import stat
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.plugins.environments.network_environment.localhost_single_container import (  # noqa: E501
    localhost_single_container,
)
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
    LocalhostSingleContainerConfig,
)
from panther.plugins.environments.network_environment.shadow_ns import shadow_ns
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    ShadowNSConfig,
)

CP_REFUSED = "Could not find the file in container"

modes_hold = pytest.mark.skipif(
    os.geteuid() == 0, reason="root enters and writes in a closed folder"
)


@pytest.fixture(autouse=True)
def closed_folders_are_opened_again(tmp_path):
    """Let pytest remove a test's folders, whatever modes the test left on them."""
    yield
    for folder, names, _files in os.walk(tmp_path):
        for name in names:
            if not os.path.islink(os.path.join(folder, name)):
                os.chmod(os.path.join(folder, name), stat.S_IRWXU)


def merge(source, destination):
    """Copy a folder's entries into another as ``docker cp`` does.

    A folder on both sides is merged, and given the source's mode; any other
    entry replaces the file or link it finds, and a link is copied as a link.

    Args:
        source: The folder whose entries are copied.
        destination: The folder they go to.
    """
    for entry in sorted(Path(source).iterdir()):
        place = Path(destination) / entry.name
        if entry.is_dir() and not entry.is_symlink():
            assert not place.is_symlink(), "docker cp refuses a folder over a link"
            place.mkdir(exist_ok=True)
            merge(entry, place)
            shutil.copystat(entry, place)
            continue
        place.unlink(missing_ok=True)
        shutil.copy2(entry, place, follow_symlinks=False)


class Collection:
    """One environment, the container its outputs come from, and what it logs.

    Attributes:
        env: The environment, whose commands reach the stand-in.
        out: The run's output folder, which the container can write to.
        inside: The container's own folders, by their path in it.
        outside: A folder outside the run, which nothing may write to.
        while_copying: Called when ``docker cp`` starts to write.
        modes: The modes ``docker cp`` leaves on what it wrote, by path below
            its destination, inner folders first.
        code: The exit code of every ``docker cp``.
        raises: What ``docker cp`` raises once it has written, if anything.
        copies: The arguments of each ``docker cp``.
    """

    def __init__(self, tmp_path, kind, real_out=None):
        """Build the environment of a run that has one service, ``server``.

        Args:
            tmp_path: The folder to build everything in.
            kind: The environment, "localhost" or "shadow".
            real_out: The folder that the output folder is a link to, if any.
        """
        self.out = tmp_path / "experiment" / "run"
        if real_out is not None:
            real_out.mkdir(parents=True)
            self.out.parent.mkdir()
            self.out.symlink_to(real_out)
        self.inside = {
            name: tmp_path / "container" / name.strip("/").replace("/", "-")
            for name in ("/app/logs", "/results")
        }
        self.outside = tmp_path / "outside"
        self.while_copying = lambda: None
        self.modes = {}
        self.code = 0
        self.raises = None
        self.copies = []
        for folder in (self.out / "logs", *self.inside.values(), self.outside):
            folder.mkdir(parents=True)
        (self.outside / "kept.txt").write_text("left alone\n")
        module, class_name, config = {
            "localhost": (
                localhost_single_container,
                "LocalhostSingleContainerEnvironment",
                LocalhostSingleContainerConfig(),
            ),
            "shadow": (shadow_ns, "ShadowNsEnvironment", ShadowNSConfig()),
        }[kind]
        self.module = module
        self.env = getattr(module, class_name)(
            config, str(self.out), "network_environment", kind, MagicMock()
        )
        self.env.initialize(
            SimpleNamespace(name="run"), self.out, MagicMock(), GlobalConfig()
        )
        self.said = {"debug": [], "warning": [], "error": []}
        service = MagicMock(service_name="server")
        service.get_standard_redirections.return_value = {}
        self.env.services_managers = [service]
        if kind == "shadow":
            (self.out / "shadow-results").mkdir()

    def run(self, command, **_options):
        """Stand in for subprocess.run."""
        code, error = 0, ""
        if command[1] == "cp":
            self.copies.append(command[2:])
            self.while_copying()
            source = self.inside[command[2].partition(":")[2].removesuffix("/.")]
            if source.is_dir():
                merge(source, os.path.realpath(command[3]))
                for name, mode in self.modes.items():
                    (Path(command[3]) / name).chmod(mode)
                code = self.code
            else:
                code = 1
            error = CP_REFUSED if code else ""
            if self.raises is not None:
                raise self.raises
        return subprocess.CompletedProcess(command, code, "", error)

    def collect(self, method="_copy_container_outputs_to_host"):
        """Run one of the environment's copies on the stand-in Docker."""
        said = {
            level: lambda text, *_args, _said=said, **_options: _said.append(text)
            for level, said in self.said.items()
        }
        with (
            patch.object(subprocess, "run", self.run),
            patch.multiple(self.env.logger, **said),
        ):
            getattr(self.env, method)()

    def logged(self, level):
        """Return the messages the environment logged at a level."""
        return [str(text) for text in self.said[level]]

    def assert_nothing_escaped(self):
        """Check the folder outside the run, and that no temporary one stays."""
        assert tree(self.outside) == {"kept.txt": "left alone\n"}
        assert [path.name for path in self.out.parent.iterdir()] == ["run"]


def tree(folder):
    """Return each entry below a folder: a text, a link's target, or None."""
    entries = {}
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            entries[str(path.relative_to(folder))] = os.readlink(path)
        else:
            text = path.read_text() if path.is_file() else None
            entries[str(path.relative_to(folder))] = text
    return entries


def fill(folder, files):
    """Write files, given as texts by relative path, in a folder."""
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


# Each copy: the environment, the method that makes it, the folder it reads in
# the container and the one it fills in the run.
COPIES = [
    pytest.param(
        "localhost",
        "_copy_container_outputs_to_host",
        "/app/logs",
        "logs",
        id="localhost-logs",
    ),
    pytest.param(
        "shadow",
        "_copy_container_outputs_to_host",
        "/app/logs",
        "logs",
        id="shadow-logs",
    ),
    pytest.param(
        "shadow",
        "_collect_shadow_results",
        "/results",
        "shadow-results",
        id="shadow-results",
    ),
]
every_copy = pytest.mark.parametrize(("kind", "method", "source", "target"), COPIES)


def replace_by_a_link(path, target):
    """Do what a container can: put a link where a folder of the run was."""
    if path.exists():
        path.rename(path.with_name(f"{path.name}-moved"))
    path.symlink_to(target)


@every_copy
@pytest.mark.parametrize("when", ["before", "during"])
def test_a_target_folder_that_is_a_link_is_not_copied_into(
    tmp_path, kind, method, source, target, when
):
    """Nothing is written outside the run, and one WARNING names the folder."""
    run = Collection(tmp_path, kind)
    fill(run.inside[source], {"server/a.log": "a", "b.log": "b"})
    place = run.out / target

    def plant():
        replace_by_a_link(place, run.outside)

    if when == "before":
        plant()
    else:
        run.while_copying = plant

    run.collect(method)

    run.assert_nothing_escaped()
    assert place.is_symlink()
    named = [text for text in run.logged("warning") if "Could not copy" in text]
    assert named == [
        f"Could not copy {source} from {run.env.docker_name} to {place}: "
        f"{place} is a link, which the copy does not follow"
    ]


@every_copy
def test_an_entry_whose_place_is_a_link_is_skipped_and_the_others_are_copied(
    tmp_path, kind, method, source, target
):
    """A folder's link and a file's are each named; what is beside them is not."""
    run = Collection(tmp_path, kind)
    fill(
        run.inside[source],
        {"server/deep/a.log": "a", "server/b.log": "b", "server/c.log": "c"},
    )
    place = run.out / target / "server"
    place.mkdir()
    (place / "deep").symlink_to(run.outside)
    (place / "b.log").symlink_to(run.outside / "kept.txt")

    run.collect(method)

    run.assert_nothing_escaped()
    assert (place / "c.log").read_text() == "c"
    named = [text for text in run.logged("warning") if "Could not copy" in text]
    assert sorted(named) == [
        f"Could not copy {source}/server/{name} from {run.env.docker_name} to "
        f"{place / name}: {place / name} is a link, which the copy does not follow"
        for name in ("b.log", "deep")
    ]


@every_copy
def test_a_folder_swapped_before_the_move_is_not_written_through(
    tmp_path, kind, method, source, target, monkeypatch
):
    """The file goes to the folder that was opened, not to a link in its stead."""
    run = Collection(tmp_path, kind)
    fill(run.inside[source], {"server/a.log": "a"})
    place = run.out / target / "server"
    place.mkdir()
    replace, swapped = os.replace, []

    def swap_and_replace(copied, name, **options):
        if not swapped:
            swapped.append(name)
            replace_by_a_link(place, run.outside)
        return replace(copied, name, **options)

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", swap_and_replace)
        run.collect(method)

    assert swapped
    run.assert_nothing_escaped()
    assert tree(place.with_name("server-moved")) == {"a.log": "a"}


@every_copy
def test_a_run_without_links_collects_the_same_files_and_modes(
    tmp_path, kind, method, source, target
):
    """Folders are merged, empty ones made, modes and times are the container's."""
    run = Collection(tmp_path, kind)
    inside = run.inside[source]
    fill(inside, {"server/a.log": "new", "server/deep/b.pcap": "b", "c.log": "c"})
    (inside / "server/empty").mkdir()
    (inside / "server/latest").symlink_to("a.log")
    modes = {"server/a.log": 0o604, "server/deep": 0o711, "server/empty": 0o555}
    for name, mode in modes.items():
        (inside / name).chmod(mode)
        os.utime(inside / name, (1_000_000_000, 1_000_000_000))
    place = run.out / target
    fill(place, {"server/a.log": "old", "server/kept.log": "kept"})

    run.collect(method)

    assert tree(place) == {
        "c.log": "c",
        "server": None,
        "server/a.log": "new",
        "server/deep": None,
        "server/deep/b.pcap": "b",
        "server/empty": None,
        "server/kept.log": "kept",
        "server/latest": "a.log",
    }
    for name, mode in modes.items():
        status = (place / name).stat()
        assert (stat.S_IMODE(status.st_mode), status.st_mtime) == (mode, 1_000_000_000)
    run.assert_nothing_escaped()
    assert [text for text in run.logged("warning") if "copy" in text] == []


@every_copy
def test_a_link_the_container_holds_is_placed_as_a_link_each_time(
    tmp_path, kind, method, source, target
):
    """A second copy finds the first one's link, and that is nothing to say."""
    run = Collection(tmp_path, kind)
    fill(run.inside[source], {"server/a.log": "a"})
    (run.inside[source] / "server/latest").symlink_to(run.outside / "kept.txt")

    run.collect(method)
    run.collect(method)

    run.assert_nothing_escaped()
    placed = run.out / target / "server/latest"
    assert os.readlink(placed) == str(run.outside / "kept.txt")
    assert [text for text in run.logged("warning") if "copy" in text] == []


def test_an_entry_of_another_kind_in_the_way_stops_no_other(tmp_path):
    """A file does not replace a folder, nor a folder a file; a link does a file."""
    run = Collection(tmp_path, "localhost")
    inside, place = run.inside["/app/logs"], run.out / "logs"
    fill(inside, {"a": "file", "b/c.log": "c", "d.log": "d"})
    (inside / "link").symlink_to("d.log")
    fill(place, {"a/kept.log": "kept", "b": "kept", "link": "replaced"})

    run.collect()

    assert tree(place) == {
        "a": None,
        "a/kept.log": "kept",
        "b": "kept",
        "d.log": "d",
        "link": "d.log",
    }
    assert run.logged("warning") == [
        f"Could not copy /app/logs/{name} from {run.env.docker_name} to "
        f"{place / name}: {os.strerror(error)}"
        for name, error in (("a", errno.EISDIR), ("b", errno.ENOTDIR))
    ]


@every_copy
def test_docker_writes_outside_the_mounted_folder(
    tmp_path, kind, method, source, target
):
    """The container cannot reach the folder; it is on the run's file system."""
    run = Collection(tmp_path, kind)
    fill(run.inside[source], {"a.log": "a"})

    run.collect(method)

    ((asked, destination),) = run.copies
    assert asked == f"{run.env.docker_name}:{source}/."
    assert Path(destination).parent == run.out.parent.resolve()
    assert Path(destination).name.startswith(".")
    run.assert_nothing_escaped()


@pytest.mark.parametrize(
    ("kind", "method", "level", "said"),
    [
        (
            "localhost",
            "_copy_container_outputs_to_host",
            "debug",
            "No additional outputs to copy",
        ),
        (
            "shadow",
            "_collect_shadow_results",
            "error",
            "Failed to collect Shadow results",
        ),
    ],
)
def test_a_missing_source_folder_is_reported_as_before(
    tmp_path, kind, method, level, said
):
    """The environment's own line says it, and no WARNING is added."""
    run = Collection(tmp_path, kind)
    for folder in run.inside.values():
        folder.rmdir()

    run.collect(method)

    assert [text for text in run.logged(level) if text.startswith(said)]
    assert run.logged("warning") == []
    run.assert_nothing_escaped()


@every_copy
@pytest.mark.parametrize("ending", ["fails", "times-out", "is-interrupted"])
def test_what_an_unfinished_copy_brought_out_is_kept(
    tmp_path, kind, method, source, target, ending
):
    """The verdict may rest on it, and it stayed when docker wrote in place."""
    run = Collection(tmp_path, kind)
    fill(run.inside[source], {"server/a.log": "a"})
    if ending == "fails":
        run.code = 1
    elif ending == "times-out":
        run.raises = subprocess.TimeoutExpired("docker cp", 30)
    else:
        run.raises = KeyboardInterrupt()

    if ending == "is-interrupted":
        with pytest.raises(KeyboardInterrupt):
            run.collect(method)
    else:
        run.collect(method)

    assert (run.out / target / "server/a.log").read_text() == "a"
    run.assert_nothing_escaped()


@pytest.mark.parametrize("there", [False, True], ids=["missing", "the-same"])
def test_a_folder_that_takes_no_file_is_named_once(tmp_path, monkeypatch, there):
    """One WARNING for a folder's files that fail alike, whatever their number.

    Only a file that may not be written goes unnamed when it is there already.
    """
    run = Collection(tmp_path, "localhost")
    files = {f"server/{n}.log": "" for n in range(3)}
    fill(run.inside["/app/logs"], files)
    if there:
        fill(run.out / "logs", files)

    def refuse(*_args, **_options):
        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", refuse)
        run.collect()

    place = run.out / "logs/server/0.log"
    assert run.logged("warning") == [
        f"Could not copy /app/logs/server/0.log from {run.env.docker_name} to "
        f"{place}: {os.strerror(errno.EXDEV)} (and 2 more entries of "
        "/app/logs/server)"
    ]
    run.assert_nothing_escaped()


def test_a_name_that_is_no_utf_8_or_holds_a_line_break_is_shown_escaped(
    tmp_path, monkeypatch
):
    """The WARNING stays one line that a UTF-8 log can hold."""
    from panther.plugins.environments.network_environment import link_safe_copy

    records = []
    logger = logging.getLogger("link-safe-copy-names-test")
    monkeypatch.setattr(logger, "warning", records.append)

    link_safe_copy.warn_not_copied(
        logger, "/app/logs/a\nb\udcff", "box", tmp_path, OSError("no")
    )

    assert records == [
        f"Could not copy /app/logs/a\\nb\\udcff from box to {tmp_path}: no"
    ]


def test_without_a_temporary_folder_nothing_is_copied_and_a_warning_says_so(
    tmp_path, monkeypatch
):
    """Localhost's own line for a copy that raises is a DEBUG one."""
    run = Collection(tmp_path, "localhost")

    def refuse(*_args, **_options):
        raise PermissionError("the folder was refused")

    with monkeypatch.context() as patched:
        patched.setattr(tempfile, "mkdtemp", refuse)
        run.collect()

    assert run.copies == []
    assert run.logged("warning") == [
        f"Could not copy /app/logs from {run.env.docker_name}: no temporary folder "
        "could be made for it: the folder was refused"
    ]


def test_shadow_adds_its_own_line_when_no_temporary_folder_can_be_made(
    tmp_path, monkeypatch
):
    """The copy's WARNING says why, the environment's line what is lost."""
    run = Collection(tmp_path, "shadow")

    def refuse(*_args, **_options):
        raise PermissionError("the folder was refused")

    with monkeypatch.context() as patched:
        patched.setattr(tempfile, "mkdtemp", refuse)
        run.collect()
        run.collect("_collect_shadow_results")

    assert run.copies == []
    unmade = (
        f"from {run.env.docker_name}: no temporary folder could be made for it: "
        "the folder was refused"
    )
    assert run.logged("warning") == [
        f"Could not copy /app/logs {unmade}",
        "The services' outputs could not be copied out of the Shadow container: "
        "the folder was refused",
        f"Could not copy /results {unmade}",
    ]
    assert run.logged("error") == [
        "Failed to collect Shadow results: the folder was refused"
    ]


# The modes of the refused folder and of one below it
@pytest.mark.parametrize(
    ("outer", "inner"),
    [
        pytest.param(0o333, 0o755, id="not-readable"),
        pytest.param(0o000, 0o755, id="closed"),
        pytest.param(0o755, 0o333, id="one-below-not-readable"),
        pytest.param(0o000, 0o000, id="both-closed"),
    ],
)
def test_a_refused_folder_leaves_no_temporary_one_whatever_its_mode(
    tmp_path, outer, inner
):
    """A folder that stayed beside the run would be reported as a test."""
    run = Collection(tmp_path, "localhost")
    fill(run.inside["/app/logs"], {"server/deep/a.log": "a", "server/b.log": "b"})
    # The removal takes this link away, and nothing of the folder it leads to
    (run.inside["/app/logs"] / "server/deep/link").symlink_to(run.outside)
    run.modes = {"server/deep": inner, "server": outer}
    place = run.out / "logs/server"
    place.symlink_to(run.outside)

    run.collect()

    run.assert_nothing_escaped()
    assert run.logged("warning") == [
        f"Could not copy /app/logs/server from {run.env.docker_name} to {place}: "
        f"{place} is a link, which the copy does not follow"
    ]


def test_a_tree_deeper_than_the_open_file_limit_leaves_no_temporary_folder(tmp_path):
    """What lies too deep is named, and the removal opens no folder per level."""
    run = Collection(tmp_path, "localhost")
    fill(run.inside["/app/logs"], {"d/" * 80 + "a.log": "a", "b.log": "b"})
    lowest_free = os.open(tmp_path, os.O_RDONLY)
    os.close(lowest_free)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)

    resource.setrlimit(resource.RLIMIT_NOFILE, (lowest_free + 40, hard))
    try:
        run.collect()
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

    run.assert_nothing_escaped()
    assert (run.out / "logs/b.log").read_text() == "b"
    (warning,) = run.logged("warning")
    assert warning.startswith("Could not copy /app/logs/d/d/")
    assert warning.endswith(os.strerror(errno.EMFILE))


def test_a_file_takes_the_place_of_a_link_that_the_first_copy_placed(tmp_path):
    """The container's link became a file between Localhost's two collections."""
    run = Collection(tmp_path, "localhost")
    source = run.inside["/app/logs"] / "server/x.log"
    fill(run.inside["/app/logs"], {"server/real.log": "early"})
    source.symlink_to(run.outside / "kept.txt")
    run.collect()
    source.unlink()
    source.write_text("the final text")

    run.collect()

    run.assert_nothing_escaped()
    placed = run.out / "logs/server/x.log"
    assert not placed.is_symlink()
    assert placed.read_text() == "the final text"
    assert run.logged("warning") == []


@pytest.mark.parametrize("link", ["changed", "put-in-the-files-place"])
def test_a_file_takes_the_place_of_no_other_link_at_the_second_copy(tmp_path, link):
    """The container changed the placed link, or put one where a file was placed."""
    run = Collection(tmp_path, "localhost")
    source = run.inside["/app/logs"] / "server/x.log"
    fill(run.inside["/app/logs"], {"server/x.log": "early"})
    if link == "changed":
        source.unlink()
        source.symlink_to("real.log")
    run.collect()
    placed = run.out / "logs/server/x.log"
    placed.unlink()
    placed.symlink_to(run.outside / "kept.txt")
    source.unlink()
    source.write_text("the final text")

    run.collect()

    run.assert_nothing_escaped()
    assert os.readlink(placed) == str(run.outside / "kept.txt")
    assert run.logged("warning") == [
        f"Could not copy /app/logs/server/x.log from {run.env.docker_name} to "
        f"{placed}: {placed} is a link, which the copy does not follow"
    ]


def test_a_placed_link_is_forgotten_once_a_file_took_its_place(tmp_path):
    """The container may put the same link back; that one was not placed."""
    run = Collection(tmp_path, "localhost")
    source = run.inside["/app/logs"] / "server/x.log"
    source.parent.mkdir()
    source.symlink_to(run.outside / "kept.txt")
    run.collect()
    source.unlink()
    source.write_text("a file")
    run.collect()
    placed = run.out / "logs/server/x.log"
    assert placed.read_text() == "a file"
    placed.unlink()
    placed.symlink_to(run.outside / "kept.txt")

    run.collect()

    run.assert_nothing_escaped()
    assert placed.is_symlink()
    assert run.logged("warning") == [
        f"Could not copy /app/logs/server/x.log from {run.env.docker_name} to "
        f"{placed}: {placed} is a link, which the copy does not follow"
    ]


@every_copy
@pytest.mark.parametrize("ending", ["succeeds", "fails", "times-out"])
def test_an_unfinished_copy_replaces_no_larger_file(
    tmp_path, kind, method, source, target, ending
):
    """Its file may be cut off, as on a full disk, and the one there complete."""
    run = Collection(tmp_path, kind)
    files = {"server/a.pcap": "cut", "server/b.log": "new", "server/c.log": "longer"}
    fill(run.inside[source], files)
    place = run.out / target
    fill(
        place,
        {"server/a.pcap": "complete", "server/b.log": "old", "server/c.log": "long"},
    )
    if ending == "fails":
        run.code = 1
    elif ending == "times-out":
        run.raises = subprocess.TimeoutExpired("docker cp", 30)

    run.collect(method)

    kept = ending != "succeeds"
    larger = place / "server/a.pcap"
    assert larger.read_text() == ("complete" if kept else "cut")
    assert (place / "server/b.log").read_text() == "new"
    assert (place / "server/c.log").read_text() == "longer"
    named = [text for text in run.logged("warning") if text.startswith("Could not")]
    refused = (
        f"Could not copy {source}/server/a.pcap from {run.env.docker_name} to "
        f"{larger}: {larger} is larger, and docker cp did not succeed"
    )
    assert named == ([refused] if kept else [])
    run.assert_nothing_escaped()


BLOCKS = "x" * 2**20


@modes_hold
@pytest.mark.parametrize(
    ("copied", "there", "named"),
    [
        pytest.param("text", "text", False, id="the-same"),
        pytest.param(f"{BLOCKS}a", f"{BLOCKS}a", False, id="the-same-in-two-blocks"),
        pytest.param("text", "tent", True, id="another-text"),
        pytest.param(f"{BLOCKS}a", f"{BLOCKS}b", True, id="another-second-block"),
        pytest.param(BLOCKS, f"{BLOCKS}more", True, id="a-longer-one"),
        pytest.param("text", None, True, id="nothing"),
    ],
)
def test_a_file_that_may_not_be_written_is_named_unless_it_is_already_there(
    tmp_path, copied, there, named
):
    """/results is the run's own folder, in which root may have written."""
    run = Collection(tmp_path, "shadow")
    fill(run.inside["/results"], {"hosts/a.log": copied})
    folder = run.out / "shadow-results/hosts"
    folder.mkdir()
    if there is not None:
        (folder / "a.log").write_text(there)
    folder.chmod(0o555)

    run.collect("_collect_shadow_results")

    refused = (
        f"Could not copy /results/hosts/a.log from {run.env.docker_name} to "
        f"{folder / 'a.log'}: {os.strerror(errno.EACCES)}"
    )
    assert run.logged("warning") == ([refused] if named else [])
    assert run.logged("error") == []
    assert tree(folder) == ({} if there is None else {"a.log": there})
    run.assert_nothing_escaped()


@modes_hold
def test_only_a_regular_file_is_opened_to_be_compared(tmp_path, monkeypatch):
    """Opening a device that the container left there could do something."""
    run = Collection(tmp_path, "shadow")
    fill(run.inside["/results"], {"hosts/a.log": ""})
    folder = run.out / "shadow-results/hosts"
    folder.mkdir()
    os.mkfifo(folder / "a.log")
    folder.chmod(0o555)
    opened = []
    real_open = os.open

    def record(path, *args, **options):
        opened.append(str(path))
        return real_open(path, *args, **options)

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", record)
        run.collect("_collect_shadow_results")

    assert "hosts" in opened
    assert "a.log" not in opened
    (warning,) = run.logged("warning")
    assert warning.startswith("Could not copy /results/hosts/a.log ")
    assert run.logged("error") == []


@modes_hold
@pytest.mark.parametrize("swapped_for", ["pipe", "link"])
def test_what_takes_the_files_place_before_it_is_opened_is_not_compared(
    tmp_path, monkeypatch, swapped_for
):
    """The container can swap the file after the look at it."""
    run = Collection(tmp_path, "shadow")
    text = "" if swapped_for == "pipe" else (run.outside / "kept.txt").read_text()
    fill(run.inside["/results"], {"hosts/a.log": text})
    folder = run.out / "shadow-results/hosts"
    fill(folder, {"a.log": text})
    folder.chmod(0o555)
    real_open = os.open

    def swap_and_open(path, *args, **options):
        if path == "a.log":
            folder.chmod(0o755)
            (folder / "a.log").unlink()
            if swapped_for == "pipe":
                os.mkfifo(folder / "a.log")
            else:
                (folder / "a.log").symlink_to(run.outside / "kept.txt")
            folder.chmod(0o555)
        return real_open(path, *args, **options)

    def give_up(*_args):
        # No OSError, which the copy would take for a file it cannot read
        raise AssertionError("the pipe was waited for")

    before = signal.signal(signal.SIGALRM, give_up)
    signal.alarm(20)
    try:
        with monkeypatch.context() as patched:
            patched.setattr(os, "open", swap_and_open)
            run.collect("_collect_shadow_results")
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)

    assert not stat.S_ISREG((folder / "a.log").lstat().st_mode)
    (warning,) = run.logged("warning")
    assert warning.startswith("Could not copy /results/hosts/a.log ")
    assert run.logged("error") == []


@modes_hold
@pytest.mark.parametrize("link", ["copied", "there"])
def test_a_link_to_the_same_content_is_not_the_same_file(tmp_path, link):
    """Neither the copied link nor the one at the place is followed to compare."""
    run = Collection(tmp_path, "localhost")
    source = run.inside["/app/logs"] / "server/x.log"
    source.parent.mkdir()
    placed = run.out / "logs/server/x.log"
    text = (run.outside / "kept.txt").read_text()
    if link == "copied":
        fill(placed.parent, {"x.log": text})
        source.symlink_to(run.outside / "kept.txt")
    else:
        source.symlink_to(run.outside / "kept.txt")
        run.collect()
        source.unlink()
        source.write_text(text)
    placed.parent.chmod(0o555)

    run.collect()

    assert placed.is_symlink() == (link == "there")
    assert run.logged("warning") == [
        f"Could not copy /app/logs/server/x.log from {run.env.docker_name} to "
        f"{placed}: {os.strerror(errno.EACCES)}"
    ]


@modes_hold
def test_a_folder_placed_closed_is_named_by_the_second_copy(tmp_path):
    """It is not opened again by its name, which a link could take meanwhile.

    macOS refuses to open the folder, which is then named; Linux opens it and
    refuses what is looked up in it, so its file is named.
    """
    run = Collection(tmp_path, "localhost")
    fill(run.inside["/app/logs"], {"closed/a.log": "a"})
    run.modes = {"closed": 0o600}

    run.collect()
    assert run.logged("warning") == []
    run.collect()

    (warning,) = run.logged("warning")
    assert warning.startswith("Could not copy /app/logs/closed")
    assert warning.endswith(os.strerror(errno.EACCES))
    place = run.out / "logs/closed"
    assert stat.S_IMODE(place.stat().st_mode) == 0o600
    run.assert_nothing_escaped()


@modes_hold
def test_only_a_changed_file_of_a_read_only_folder_is_named(tmp_path):
    """The second copy cannot write in the folder that the first one placed."""
    run = Collection(tmp_path, "localhost")
    fill(run.inside["/app/logs"], {"ro/a.log": "early", "ro/b.log": "b"})
    run.modes = {"ro": 0o555}
    run.collect()
    (run.inside["/app/logs"] / "ro/a.log").write_text("the final text")

    run.collect()

    place = run.out / "logs/ro/a.log"
    assert place.read_text() == "early"
    assert run.logged("warning") == [
        f"Could not copy /app/logs/ro/a.log from {run.env.docker_name} to {place}: "
        f"{os.strerror(errno.EACCES)}"
    ]


@pytest.mark.parametrize("made", [True, False], ids=["succeeds", "fails"])
def test_an_empty_folder_makes_its_target_when_docker_cp_succeeds(tmp_path, made):
    """As docker cp made it when it wrote in place; a failed copy makes none."""
    run = Collection(tmp_path, "shadow")
    target = run.out / "shadow-results"
    target.rmdir()
    run.code = 0 if made else 1

    run.collect("_collect_shadow_results")

    assert target.is_dir() == made
    assert run.logged("warning") == []
    assert bool(run.logged("error")) != made
    run.assert_nothing_escaped()


@every_copy
def test_a_read_only_folder_that_holds_a_file_is_copied(
    tmp_path, kind, method, source, target
):
    """A file can only be moved out of a folder that can be written."""
    run = Collection(tmp_path, kind)
    fill(run.inside[source], {"server/a.log": "a"})
    run.modes = {"server": 0o555}

    run.collect(method)

    place = run.out / target / "server"
    assert (place / "a.log").read_text() == "a"
    assert stat.S_IMODE(place.stat().st_mode) == 0o555
    assert run.logged("warning") == []
    run.assert_nothing_escaped()


@pytest.mark.parametrize("code", [0, 1], ids=["succeeds", "fails"])
def test_a_temporary_folder_that_docker_cp_closes_is_emptied_all_the_same(
    tmp_path, code
):
    """Docker may give the copy's destination the mode of the container's folder."""
    run = Collection(tmp_path, "localhost")
    fill(run.inside["/app/logs"], {"a.log": "a"})
    run.modes = {".": 0o000}
    run.code = code

    run.collect()

    assert (run.out / "logs/a.log").read_text() == "a"
    assert run.logged("warning") == []
    run.assert_nothing_escaped()


def test_the_temporary_folder_lies_beside_the_folder_a_link_leads_to(tmp_path):
    """Beside the link it could be on another file system than the run."""
    real_out = tmp_path / "elsewhere/run"
    run = Collection(tmp_path, "localhost", real_out)
    fill(run.inside["/app/logs"], {"a.log": "a"})

    run.collect()

    ((_, destination),) = run.copies
    assert Path(destination).parent == real_out.parent.resolve()
    assert (real_out / "logs/a.log").read_text() == "a"
    assert [path.name for path in real_out.parent.iterdir()] == ["run"]
    run.assert_nothing_escaped()


def test_a_folder_of_another_user_keeps_its_mode_and_takes_the_files(
    tmp_path, monkeypatch
):
    """Only its owner may change a folder's mode, and that loses no file."""
    run = Collection(tmp_path, "localhost")
    fill(run.inside["/app/logs"], {"server/a.log": "a", "z.log": "z"})
    real_chmod = os.chmod

    def refuse(path, mode, *, dir_fd=None, **options):
        if dir_fd is not None:
            raise PermissionError(errno.EPERM, os.strerror(errno.EPERM))
        real_chmod(path, mode, **options)

    with monkeypatch.context() as patched:
        patched.setattr(os, "chmod", refuse)
        run.collect()

    logs = run.out / "logs"
    assert (logs / "server/a.log").read_text() == "a"
    assert (logs / "z.log").read_text() == "z"
    assert run.logged("warning") == []
    run.assert_nothing_escaped()


def test_an_entry_too_deep_for_the_recursion_stops_no_other(tmp_path, monkeypatch):
    """It is named as any other entry that cannot be placed."""
    run = Collection(tmp_path, "localhost")
    fill(run.inside["/app/logs"], {"a.log": "a", "b.log": "b"})
    real_replace = os.replace

    def refuse_one(source, name, **options):
        if name == "a.log":
            raise RecursionError("too deep")
        real_replace(source, name, **options)

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", refuse_one)
        run.collect()

    logs = run.out / "logs"
    assert (logs / "b.log").read_text() == "b"
    assert run.logged("warning") == [
        f"Could not copy /app/logs/a.log from {run.env.docker_name} to "
        f"{logs / 'a.log'}: too deep"
    ]
    run.assert_nothing_escaped()
