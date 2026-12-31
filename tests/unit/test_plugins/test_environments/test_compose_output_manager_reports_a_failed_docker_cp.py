"""The compose output manager reports a ``docker cp`` that fails.

After a run, the output manager lists the regular files of each output folder
in a container and copies each one with ``docker cp`` into a new temporary
folder in the output folder, then moves it to its place in ``logs/<service>/``.
A copy that exits non-zero logs a WARNING naming the file, the service,
docker's exit code and, when it printed any, docker's error output, and never
the DEBUG line ``Copied ...``; a copy that exits 0 but leaves no file logs
``Failed to copy ...``; a copy that succeeds logs ``Copied ...`` and no
WARNING. The container's ``/app/logs`` is the service's host folder itself,
through the compose file's bind mount, so it is neither listed nor copied.

The container can leave a link in that folder at any time. A file whose place is
a link, or lies below one, is not copied, and nothing is written where the link
points; a WARNING names the file and the service. So does the WARNING for a
file whose path leads out of the folder, one ``docker cp`` leaves as something
other than a regular file, and one that cannot be put in its place. Links above
the service's folder are followed. The temporary folder is removed whatever
happens to the file.

Before copying, the manager looks the service's container up by its exact
name: a service ``client`` is not taken for a container ``ivy_client``, either
when it checks that the container exists or when it checks that it runs.

The final output registration copies the outputs, then registers them with
the output collector at once: every ``docker cp`` has returned by then, so it
does not wait.
"""

import errno
import gc
import logging
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from panther.plugins.environments.network_environment.docker_compose.docker_compose_output_manager import (  # noqa: E501
    DockerComposeOutputManager,
)
from panther.plugins.environments.network_environment.mixins.subprocess_executor import (  # noqa: E501
    CommandResult,
)

SERVICE = "ivy_client"
OUTPUT_PATH = "/opt/output"
CONTAINER_FILE = f"{OUTPUT_PATH}/trace.log"
CP_ERROR = "Error response from daemon: permission denied"


def answer(docker_args, returncode, stdout="", stderr=""):
    """Build the result the executor returns for one docker command.

    Args:
        docker_args: The docker command's arguments.
        returncode: The command's exit code.
        stdout: What the command printed on its standard output.
        stderr: What the command printed on its standard error.

    Returns:
        The command's result, as the executor returns it.
    """
    return CommandResult(
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        duration=0.0,
        command=["docker", *docker_args],
    )


def copied_text(source):
    """Return what the container's file at ``source`` holds."""
    return f"from {source}\n"


def write_the_copy(source, destination):
    """Leave the file a ``docker cp`` that exits 0 leaves on the host.

    As docker's source does, this follows a link at the destination it is
    given, writes inside a folder it finds there, and replaces the entry it
    finds at the final place, a link included, instead of writing through it.

    Args:
        source: The copied file's path in the container.
        destination: The path ``docker cp`` was given on the host.
    """
    place = Path(os.path.realpath(destination))
    if place.is_dir():
        place = place / Path(source).name
    if place.is_symlink() or not place.is_dir():
        place.unlink(missing_ok=True)
    place.write_text(copied_text(source))


def write_nothing(source, destination):
    """Leave no file, for a ``docker cp`` that exits 0 without copying.

    Args:
        source: Ignored.
        destination: Ignored.
    """


class FakeDockerExecutor:
    """Answer the docker commands the output manager runs, without Docker."""

    def __init__(
        self,
        cp_returncode,
        cp_stderr="",
        listed=None,
        all_names=(SERVICE,),
        running_names=(SERVICE,),
        cp_writes=write_the_copy,
    ):
        """Record how ``docker cp`` ends and what each folder holds.

        Args:
            cp_returncode: The exit code every ``docker cp`` returns.
            cp_stderr: What every ``docker cp`` prints on its standard error.
            listed: The files ``find`` lists, by container folder; by default
                one file in ``/opt/output``.
            all_names: The names ``docker ps -a`` prints, whatever its filter.
            running_names: The names ``docker ps`` without ``-a`` prints,
                whatever its filter.
            cp_writes: Called with the file's path in the container and the
                host path when a ``docker cp`` exits 0, to leave what it
                leaves; by default the copied file.
        """
        self.cp_returncode = cp_returncode
        self.cp_stderr = cp_stderr
        self.listed = listed or {OUTPUT_PATH: [CONTAINER_FILE]}
        self.all_names = all_names
        self.running_names = running_names
        self.cp_writes = cp_writes
        self.calls = []

    def execute_docker_command(
        self, docker_args, timeout=300, check=True, log_prefix=None
    ):
        """Return a canned result for the docker subcommand in ``docker_args``.

        Only the folders in ``listed`` exist in the container. ``docker logs``
        and ``docker inspect`` print nothing, so the manager saves neither.

        Args:
            docker_args: The docker command's arguments; the first is the verb.
            timeout: Ignored.
            check: Ignored.
            log_prefix: Ignored.

        Returns:
            The command's result, as the executor returns it.
        """
        self.calls.append(list(docker_args))
        verb = docker_args[0]
        if verb == "ps":
            names = self.all_names if "-a" in docker_args else self.running_names
            return answer(docker_args, 0, stdout="".join(f"{n}\n" for n in names))
        if verb == "exec" and docker_args[2] == "ls":
            if docker_args[4] in self.listed:
                return answer(docker_args, 0, stdout="trace.log\n")
            return answer(docker_args, 2, stderr="No such file or directory")
        if verb == "exec" and docker_args[2] == "find":
            files = self.listed.get(docker_args[3], [])
            return answer(docker_args, 0, stdout="".join(f"{f}\n" for f in files))
        if verb == "cp":
            if self.cp_returncode == 0:
                self.cp_writes(docker_args[1].partition(":")[2], docker_args[2])
            return answer(docker_args, self.cp_returncode, stderr=self.cp_stderr)
        return answer(docker_args, 0)


class RecordingHandler(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        """Start with no records."""
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        """Keep the record.

        Args:
            record: The record the logger emitted.
        """
        self.records.append(record)


def collect(tmp_path, executor, logger_name, host_file=True, service=SERVICE):
    """Run the output collection for one service and return its records.

    Args:
        tmp_path: The run's output folder.
        executor: The fake docker executor.
        logger_name: A name no other test's logger uses.
        host_file: Whether the copy's destination file exists before the
            copy, as it does after an earlier collection.
        service: The name of the service whose outputs are collected.

    Returns:
        The records the manager logged.
    """
    service_dir = tmp_path / "logs" / service
    service_dir.mkdir(parents=True, exist_ok=True)
    if host_file:
        (service_dir / "trace.log").touch()

    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.DEBUG)
    handler = RecordingHandler()
    logger.addHandler(handler)
    try:
        manager = DockerComposeOutputManager(
            tmp_path, logger=logger, docker_executor=executor
        )
        manager.copy_container_outputs_to_host([SimpleNamespace(service_name=service)])
    finally:
        logger.removeHandler(handler)
    return handler.records


def warnings_of(records):
    """Return the messages of the WARNING records."""
    return [r.getMessage() for r in records if r.levelno == logging.WARNING]


def test_a_failed_docker_cp_warns_and_logs_no_copied(tmp_path):
    records = collect(
        tmp_path,
        FakeDockerExecutor(cp_returncode=1, cp_stderr=f"{CP_ERROR}\n"),
        "compose-output-failed-docker-cp-test",
    )

    assert warnings_of(records) == [
        f"Could not copy {CONTAINER_FILE} from {SERVICE}: docker cp exited 1: "
        f"{CP_ERROR}"
    ]
    assert [r for r in records if r.getMessage().startswith("Copied ")] == []


def test_a_failed_docker_cp_with_no_error_output_ends_at_its_exit_code(tmp_path):
    records = collect(
        tmp_path,
        FakeDockerExecutor(cp_returncode=-9),
        "compose-output-silent-docker-cp-test",
    )

    assert warnings_of(records) == [
        f"Could not copy {CONTAINER_FILE} from {SERVICE}: docker cp exited -9"
    ]


@pytest.mark.parametrize(
    "host_file",
    [
        pytest.param(False, id="no-earlier-file"),
        pytest.param(True, id="an-earlier-file"),
    ],
)
def test_a_docker_cp_that_leaves_no_file_warns_failed_to_copy(tmp_path, host_file):
    records = collect(
        tmp_path,
        FakeDockerExecutor(cp_returncode=0, cp_writes=write_nothing),
        "compose-output-docker-cp-leaves-no-file-test",
        host_file=host_file,
    )

    assert warnings_of(records) == [f"Failed to copy {CONTAINER_FILE}"]
    assert [r for r in records if r.getMessage().startswith("Copied ")] == []


def test_a_successful_docker_cp_logs_copied_and_no_warning(tmp_path):
    records = collect(
        tmp_path,
        FakeDockerExecutor(cp_returncode=0),
        "compose-output-successful-docker-cp-test",
    )

    assert [r for r in records if r.levelno >= logging.WARNING] == []
    copied = [r for r in records if r.getMessage().startswith("Copied ")]
    assert len(copied) == 1
    assert copied[0].levelno == logging.DEBUG
    host_file = tmp_path / "logs" / SERVICE / "trace.log"
    assert host_file.read_text() == copied_text(CONTAINER_FILE)


def make_outside_folder(tmp_path):
    """Make a folder outside the run's output folder, holding one file.

    Args:
        tmp_path: The test's folder.

    Returns:
        The folder's path.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "trace.log").write_text("left alone\n")
    return outside


def texts_in(folder):
    """Return the text of each file in a folder by name, None for a folder."""
    return {
        path.name: path.read_text() if path.is_file() else None
        for path in folder.iterdir()
    }


def open_folders():
    """Return how many descriptors of folders this process has open.

    Only folders are counted: how many other descriptors the process has open
    can change during a collection. Folders that only garbage still holds are
    closed first.
    """
    gc.collect()
    count = 0
    for name in os.listdir("/dev/fd"):
        try:
            count += stat.S_ISDIR(os.fstat(int(name)).st_mode)
        except OSError:
            # The descriptor the listing itself used is closed by now
            continue
    return count


# Each case: the listed file and the link, both relative to the folder they are
# in, and what the link points to, relative to the outside folder.
LINKED_PLACES = [
    pytest.param("a/trace.log", "a", ".", id="a-linked-folder"),
    pytest.param("a/b/trace.log", "a/b", ".", id="a-linked-folder-below-a-folder"),
    pytest.param("a/b/trace.log", "a", ".", id="a-folder-below-a-linked-folder"),
    pytest.param("trace.log", "trace.log", "trace.log", id="a-link-to-a-file"),
    pytest.param("trace.log", "trace.log", "missing.log", id="a-dangling-link"),
    pytest.param("trace.log", "trace.log", ".", id="a-link-to-a-folder"),
    pytest.param(
        "trace.log",
        "trace.log/trace.log",
        "trace.log",
        id="a-link-in-a-folder-at-the-files-name",
    ),
]


@pytest.mark.parametrize(("file_name", "link_name", "target"), LINKED_PLACES)
def test_a_file_whose_place_is_or_lies_below_a_link_is_not_copied(
    tmp_path, file_name, link_name, target
):
    outside = make_outside_folder(tmp_path)
    run_dir = tmp_path / "run"
    service_dir = run_dir / "logs" / SERVICE
    link = service_dir / link_name
    link.parent.mkdir(parents=True)
    link.symlink_to(outside / target)
    listed = [f"{OUTPUT_PATH}/{file_name}", f"{OUTPUT_PATH}/other.log"]
    folders_open = open_folders()

    records = collect(
        run_dir,
        FakeDockerExecutor(cp_returncode=0, listed={OUTPUT_PATH: listed}),
        "compose-output-linked-place-test",
        host_file=False,
    )

    assert open_folders() == folders_open
    assert texts_in(outside) == {"trace.log": "left alone\n"}
    assert link.is_symlink()
    assert warnings_of(records) == [
        f"Could not copy {listed[0]} from {SERVICE} to {service_dir / file_name}: "
        f"{link} is a link, which the copy does not follow"
    ]
    # The next file is still copied
    assert (service_dir / "other.log").read_text() == copied_text(listed[1])


def test_a_folder_swapped_for_a_link_during_the_copy_is_not_written_through(tmp_path):
    outside = make_outside_folder(tmp_path)
    run_dir = tmp_path / "run"
    swapped = run_dir / "logs" / SERVICE / "a"
    swapped.mkdir(parents=True)
    container_file = f"{OUTPUT_PATH}/a/trace.log"

    def swap_and_write(source, destination):
        swapped.rmdir()
        swapped.symlink_to(outside)
        write_the_copy(source, destination)

    records = collect(
        run_dir,
        FakeDockerExecutor(
            cp_returncode=0,
            listed={OUTPUT_PATH: [container_file]},
            cp_writes=swap_and_write,
        ),
        "compose-output-swapped-folder-test",
        host_file=False,
    )

    assert texts_in(outside) == {"trace.log": "left alone\n"}
    assert warnings_of(records) == [
        f"Could not copy {container_file} from {SERVICE} to "
        f"{swapped / 'trace.log'}: {swapped} is a link, which the copy does not "
        f"follow"
    ]


def test_a_folder_swapped_for_a_link_before_the_move_is_not_written_through(
    tmp_path, monkeypatch
):
    outside = make_outside_folder(tmp_path)
    run_dir = tmp_path / "run"
    swapped = run_dir / "logs" / SERVICE / "a"
    swapped.mkdir(parents=True)
    moved = swapped.with_name("moved")
    real_replace = os.replace

    def swap_and_replace(source, destination, **kwargs):
        swapped.rename(moved)
        swapped.symlink_to(outside)
        return real_replace(source, destination, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", swap_and_replace)
        collect(
            run_dir,
            FakeDockerExecutor(
                cp_returncode=0, listed={OUTPUT_PATH: [f"{OUTPUT_PATH}/a/trace.log"]}
            ),
            "compose-output-swapped-before-move-test",
            host_file=False,
        )

    assert texts_in(outside) == {"trace.log": "left alone\n"}
    # The file is in the folder that was opened, wherever that one is now
    assert texts_in(moved) == {
        "trace.log": copied_text(f"{OUTPUT_PATH}/a/trace.log"),
    }


def test_a_folder_swapped_while_the_next_is_opened_is_not_written_through(
    tmp_path, monkeypatch
):
    outside = make_outside_folder(tmp_path)
    run_dir = tmp_path / "run"
    swapped = run_dir / "logs" / SERVICE / "a"
    (swapped / "b").mkdir(parents=True)
    moved = swapped.with_name("moved")
    real_open = os.open

    def open_and_swap(path, *args, **kwargs):
        descriptor = real_open(path, *args, **kwargs)
        if Path(path).name == "a" and not moved.exists():
            swapped.rename(moved)
            swapped.symlink_to(outside)
        return descriptor

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", open_and_swap)
        collect(
            run_dir,
            FakeDockerExecutor(
                cp_returncode=0, listed={OUTPUT_PATH: [f"{OUTPUT_PATH}/a/b/trace.log"]}
            ),
            "compose-output-swapped-while-opening-test",
            host_file=False,
        )

    assert texts_in(outside) == {"trace.log": "left alone\n"}
    assert texts_in(moved / "b") == {
        "trace.log": copied_text(f"{OUTPUT_PATH}/a/b/trace.log"),
    }


def test_a_link_put_at_the_files_name_before_the_move_is_replaced(
    tmp_path, monkeypatch
):
    outside = make_outside_folder(tmp_path)
    run_dir = tmp_path / "run"
    host_file = run_dir / "logs" / SERVICE / "trace.log"
    planted = []
    real_replace = os.replace

    def link_and_replace(source, destination, **kwargs):
        host_file.symlink_to(outside / "trace.log")
        planted.append(host_file.is_symlink())
        return real_replace(source, destination, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", link_and_replace)
        collect(
            run_dir,
            FakeDockerExecutor(cp_returncode=0),
            "compose-output-link-before-move-test",
            host_file=False,
        )

    assert planted == [True]
    assert texts_in(outside) == {"trace.log": "left alone\n"}
    assert not host_file.is_symlink()
    assert host_file.read_text() == copied_text(CONTAINER_FILE)


def test_a_link_one_copy_leaves_is_not_written_through_by_the_next(tmp_path):
    outside = make_outside_folder(tmp_path)
    run_dir = tmp_path / "run"

    def leave_a_link_first(source, destination):
        if source == "/tmp/trace.log":
            Path(destination).symlink_to(outside / "trace.log")
        else:
            write_the_copy(source, destination)

    records = collect(
        run_dir,
        FakeDockerExecutor(
            cp_returncode=0,
            listed={"/tmp": ["/tmp/trace.log"], OUTPUT_PATH: [CONTAINER_FILE]},
            cp_writes=leave_a_link_first,
        ),
        "compose-output-link-copied-first-test",
        host_file=False,
    )

    host_file = run_dir / "logs" / SERVICE / "trace.log"
    assert texts_in(outside) == {"trace.log": "left alone\n"}
    assert not host_file.is_symlink()
    assert host_file.read_text() == copied_text(CONTAINER_FILE)
    assert warnings_of(records) == [
        f"Could not copy /tmp/trace.log from {SERVICE}: docker cp left something "
        f"other than a regular file"
    ]


@pytest.mark.parametrize(
    "leave_it",
    [
        pytest.param(lambda place: place.mkdir(), id="a-folder"),
        pytest.param(
            lambda place: place.symlink_to("missing"), id="a-link-to-a-missing-target"
        ),
    ],
)
def test_a_copy_that_is_not_a_regular_file_is_not_kept(tmp_path, leave_it):
    records = collect(
        tmp_path,
        FakeDockerExecutor(
            cp_returncode=0,
            cp_writes=lambda source, destination: leave_it(Path(destination)),
        ),
        "compose-output-copied-other-kind-test",
        host_file=False,
    )

    assert warnings_of(records) == [
        f"Could not copy {CONTAINER_FILE} from {SERVICE}: docker cp left something "
        f"other than a regular file"
    ]
    assert list((tmp_path / "logs" / SERVICE).iterdir()) == []


@pytest.mark.parametrize(
    "container_file",
    [
        pytest.param(f"{OUTPUT_PATH}/../../trace.log", id="a-path-above-the-folder"),
        pytest.param(f"{OUTPUT_PATH}/a/../../trace.log", id="a-parent-further-down"),
        pytest.param(f"{OUTPUT_PATH}/.", id="the-folder-itself"),
    ],
)
def test_a_path_that_names_no_file_in_the_folder_is_not_copied(
    tmp_path, container_file
):
    executor = FakeDockerExecutor(
        cp_returncode=0, listed={OUTPUT_PATH: [container_file]}
    )
    records = collect(
        tmp_path, executor, "compose-output-path-outside-test", host_file=False
    )

    service_dir = tmp_path / "logs" / SERVICE
    assert [call for call in executor.calls if call[0] == "cp"] == []
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []
    assert warnings_of(records) == [
        f"Could not copy {container_file} from {SERVICE}: its path does not name a "
        f"file inside {service_dir}"
    ]


# Each case: the listed file, the folder or file that stands in its way, and
# the system's error for it.
BLOCKED_PLACES = [
    pytest.param(
        "a/trace.log", "a", "file", errno.ENOTDIR, id="a-file-at-a-folders-name"
    ),
    pytest.param(
        "trace.log",
        "trace.log/trace.log",
        "folder",
        errno.EISDIR,
        id="a-folder-inside-a-folder",
    ),
]


@pytest.mark.parametrize(("file_name", "in_the_way", "kind", "error"), BLOCKED_PLACES)
def test_a_file_that_cannot_be_placed_is_named_in_a_warning(
    tmp_path, file_name, in_the_way, kind, error
):
    service_dir = tmp_path / "logs" / SERVICE
    blocker = service_dir / in_the_way
    blocker.parent.mkdir(parents=True)
    if kind == "file":
        blocker.write_text("left alone\n")
    else:
        blocker.mkdir()
    listed = [f"{OUTPUT_PATH}/{file_name}", f"{OUTPUT_PATH}/other.log"]
    folders_open = open_folders()

    records = collect(
        tmp_path,
        FakeDockerExecutor(cp_returncode=0, listed={OUTPUT_PATH: listed}),
        "compose-output-blocked-place-test",
        host_file=False,
    )

    assert open_folders() == folders_open
    # The temporary folder, gone by now, is not named
    assert warnings_of(records) == [
        f"Could not copy {listed[0]} from {SERVICE} to {service_dir / file_name}: "
        f"{os.strerror(error)}"
    ]
    assert (service_dir / "other.log").read_text() == copied_text(listed[1])


def test_the_copied_files_are_placed_as_docker_cp_places_them(tmp_path):
    service_dir = tmp_path / "logs" / SERVICE
    (service_dir / "kept" / "deep").mkdir(parents=True)
    (service_dir / "folder.log").mkdir()
    old_file = service_dir / "old.log"
    old_file.write_text("an earlier copy\n")
    listed = [
        f"{OUTPUT_PATH}/new/deep/trace.log",
        f"{OUTPUT_PATH}/kept/deep/trace.log",
        f"{OUTPUT_PATH}/old.log",
        f"{OUTPUT_PATH}/folder.log",
    ]

    def write_with_a_mode(source, destination):
        write_the_copy(source, destination)
        if source.endswith("trace.log"):
            Path(destination).chmod(0o604)

    folders_open = open_folders()
    records = collect(
        tmp_path,
        FakeDockerExecutor(
            cp_returncode=0, listed={OUTPUT_PATH: listed}, cp_writes=write_with_a_mode
        ),
        "compose-output-placed-files-test",
        host_file=False,
    )

    places = [
        service_dir / "new" / "deep" / "trace.log",
        service_dir / "kept" / "deep" / "trace.log",
        old_file,
        service_dir / "folder.log" / "folder.log",
    ]
    assert open_folders() == folders_open
    assert warnings_of(records) == []
    assert [place.read_text() for place in places] == [copied_text(f) for f in listed]
    assert [stat.S_IMODE(place.stat().st_mode) for place in places[:2]] == [0o604] * 2


@pytest.mark.skipif(
    not (hasattr(os, "O_PATH") or hasattr(os, "O_SEARCH")),
    reason="this Python offers neither O_PATH nor O_SEARCH, so the copy opens "
    "folders for reading",
)
@pytest.mark.parametrize(
    ("file_name", "folder_name", "mode"),
    [
        pytest.param("a/trace.log", "a", 0o300, id="a-folder"),
        pytest.param("a/b/trace.log", "a", 0o111, id="a-folder-above-a-writable-one"),
        pytest.param("trace.log", ".", 0o300, id="the-services-folder"),
    ],
)
def test_a_folder_that_cannot_be_listed_still_takes_its_file(
    tmp_path, file_name, folder_name, mode
):
    service_dir = tmp_path / "logs" / SERVICE
    host_file = service_dir / file_name
    host_file.parent.mkdir(parents=True)
    container_file = f"{OUTPUT_PATH}/{file_name}"
    folder = service_dir / folder_name
    folder.chmod(mode)
    try:
        records = collect(
            tmp_path,
            FakeDockerExecutor(cp_returncode=0, listed={OUTPUT_PATH: [container_file]}),
            "compose-output-unlistable-folder-test",
            host_file=False,
        )
    finally:
        folder.chmod(0o755)

    assert warnings_of(records) == []
    assert host_file.read_text() == copied_text(container_file)


@pytest.mark.parametrize("linked", [".", "logs", f"logs/{SERVICE}"])
def test_a_link_above_the_services_files_is_followed(tmp_path, linked):
    run_dir = tmp_path / "run"
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link = run_dir / linked
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(real_dir)

    records = collect(
        run_dir,
        FakeDockerExecutor(cp_returncode=0),
        "compose-output-link-above-test",
        host_file=False,
    )

    host_file = run_dir / "logs" / SERVICE / "trace.log"
    assert warnings_of(records) == []
    assert link.is_symlink()
    assert host_file.read_text() == copied_text(CONTAINER_FILE)


@pytest.mark.parametrize(
    ("cp_returncode", "cp_writes"),
    [
        pytest.param(0, write_the_copy, id="a-copied-file"),
        pytest.param(0, write_nothing, id="no-file"),
        pytest.param(
            0,
            lambda source, destination: Path(destination).symlink_to("missing"),
            id="a-link",
        ),
        pytest.param(1, write_nothing, id="a-failed-copy"),
    ],
)
def test_the_temporary_folder_is_in_the_output_folder_and_is_removed(
    tmp_path, cp_returncode, cp_writes
):
    executor = FakeDockerExecutor(cp_returncode=cp_returncode, cp_writes=cp_writes)
    collect(tmp_path, executor, "compose-output-no-folder-left-test")

    destinations = [Path(call[2]) for call in executor.calls if call[0] == "cp"]
    # Not in logs/<service>/, where the container could reach it
    assert [path.parent.parent for path in destinations] == [tmp_path]
    assert destinations[0].parent.name.startswith(".")
    assert [path.name for path in tmp_path.iterdir()] == ["logs"]


def test_an_interrupted_copy_leaves_no_temporary_folder(tmp_path):
    def interrupt(source, destination):
        write_the_copy(source, destination)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        collect(
            tmp_path,
            FakeDockerExecutor(cp_returncode=0, cp_writes=interrupt),
            "compose-output-interrupted-copy-test",
        )

    assert [path.name for path in tmp_path.iterdir()] == ["logs"]


# Each case: the listed file and the folder the copy goes on to, both relative
# to the service's folder, whose descriptor is closed on the way.
@pytest.mark.parametrize(
    ("file_name", "folder_name"),
    [
        pytest.param("a/trace.log", "a", id="a-folder-above-the-file"),
        pytest.param("trace.log", "trace.log", id="a-folder-at-the-files-name"),
    ],
)
def test_an_interrupt_while_a_left_folder_is_closed_reaches_the_caller(
    tmp_path, monkeypatch, file_name, folder_name
):
    (tmp_path / "logs" / SERVICE / folder_name).mkdir(parents=True)
    listed = [f"{OUTPUT_PATH}/{file_name}"]
    interrupted = []
    real_close = os.close

    def close_and_interrupt(descriptor):
        real_close(descriptor)
        if not interrupted:
            interrupted.append(descriptor)
            raise KeyboardInterrupt

    folders_open = open_folders()
    with monkeypatch.context() as patched:
        patched.setattr(os, "close", close_and_interrupt)
        with pytest.raises(KeyboardInterrupt):
            collect(
                tmp_path,
                FakeDockerExecutor(cp_returncode=0, listed={OUTPUT_PATH: listed}),
                "compose-output-interrupted-close-test",
                host_file=False,
            )

    assert open_folders() == folders_open
    assert [path.name for path in tmp_path.iterdir()] == ["logs"]


def test_the_module_can_be_imported_where_os_lacks_the_unix_flags():
    code = (
        "import os\n"
        "for name in ('O_DIRECTORY', 'O_NOFOLLOW', 'O_PATH', 'O_SEARCH'):\n"
        "    vars(os).pop(name, None)\n"
        f"import {DockerComposeOutputManager.__module__}\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    subprocess.run([sys.executable, "-c", code], env=env, check=True, timeout=120)


def test_a_temporary_folder_that_cannot_be_removed_stops_nothing(tmp_path, monkeypatch):
    def refuse_removal(path, *args, **kwargs):
        raise PermissionError("the removal was refused")

    listed = [CONTAINER_FILE, f"{OUTPUT_PATH}/other.log"]
    with monkeypatch.context() as patched:
        patched.setattr(os, "rmdir", refuse_removal)
        records = collect(
            tmp_path,
            FakeDockerExecutor(cp_returncode=0, listed={OUTPUT_PATH: listed}),
            "compose-output-unremovable-folder-test",
            host_file=False,
        )

    warnings = warnings_of(records)
    assert len(warnings) == 2
    for container_file, warning in zip(listed, warnings):
        assert warning.startswith("Could not remove the temporary folder ")
        assert container_file in warning
        assert SERVICE in warning
        assert "the removal was refused" in warning
    assert texts_in(tmp_path / "logs" / SERVICE) == {
        "trace.log": copied_text(listed[0]),
        "other.log": copied_text(listed[1]),
    }


def test_a_temporary_folder_that_cannot_be_made_is_named_in_a_warning(
    tmp_path, monkeypatch
):
    def refuse_folder(*args, **kwargs):
        raise PermissionError("the folder was refused")

    listed = [CONTAINER_FILE, f"{OUTPUT_PATH}/other.log"]
    executor = FakeDockerExecutor(cp_returncode=0, listed={OUTPUT_PATH: listed})
    with monkeypatch.context() as patched:
        patched.setattr(tempfile, "mkdtemp", refuse_folder)
        records = collect(
            tmp_path, executor, "compose-output-refused-folder-test", host_file=False
        )

    assert [call for call in executor.calls if call[0] == "cp"] == []
    assert warnings_of(records) == [
        f"Could not copy {container_file} from {SERVICE}: no temporary folder could "
        f"be made for it: the folder was refused"
        for container_file in listed
    ]


def test_the_file_listing_keeps_only_regular_files_for_every_suffix(tmp_path):
    executor = FakeDockerExecutor(cp_returncode=0)
    collect(tmp_path, executor, "compose-output-find-expression-test")

    finds = [call for call in executor.calls if call[:3] == ["exec", SERVICE, "find"]]
    assert finds[0][3:] == [
        OUTPUT_PATH,
        "-type",
        "f",
        "(",
        "-name",
        "*.log",
        "-o",
        "-name",
        "*.pcap",
        "-o",
        "-name",
        "*.json",
        "-o",
        "-name",
        "*.txt",
        "-o",
        "-name",
        "*.out",
        "-o",
        "-name",
        "*.err",
        ")",
    ]


def test_the_bind_mounted_app_logs_folder_is_neither_listed_nor_copied(tmp_path):
    executor = FakeDockerExecutor(
        cp_returncode=1,
        cp_stderr=f"{CP_ERROR}\n",
        listed={
            "/app/logs": ["/app/logs/compile/ivy_compile.log"],
            OUTPUT_PATH: [CONTAINER_FILE],
        },
    )
    records = collect(tmp_path, executor, "compose-output-bind-mount-test")

    assert [call for call in executor.calls if "/app/logs" in " ".join(call)] == []
    assert warnings_of(records) == [
        f"Could not copy {CONTAINER_FILE} from {SERVICE}: docker cp exited 1: "
        f"{CP_ERROR}"
    ]


def running_lines(records, service):
    """Return the messages that say whether the service's container runs."""
    prefix = f"Container {service} running: "
    return [r.getMessage() for r in records if r.getMessage().startswith(prefix)]


def test_both_container_checks_filter_on_the_services_exact_name(tmp_path):
    executor = FakeDockerExecutor(
        cp_returncode=0,
        all_names=("client", "ivy_client"),
        running_names=("client", "ivy_client"),
    )
    collect(
        tmp_path, executor, "compose-output-exact-name-filter-test", service="client"
    )

    assert [call for call in executor.calls if call[0] == "ps"] == [
        ["ps", "-a", "--filter", "name=^client$", "--format", "{{.Names}}"],
        ["ps", "--filter", "name=^client$", "--format", "{{.Names}}"],
    ]


def test_a_service_is_found_beside_a_container_whose_name_holds_its_own(tmp_path):
    executor = FakeDockerExecutor(
        cp_returncode=0,
        all_names=("ivy_client", "client"),
        running_names=("ivy_client", "client"),
    )
    records = collect(
        tmp_path, executor, "compose-output-found-beside-test", service="client"
    )

    assert [r for r in records if r.levelno >= logging.WARNING] == []
    assert running_lines(records, "client") == ["Container client running: True"]
    copies = [call for call in executor.calls if call[0] == "cp"]
    assert [call[1] for call in copies] == [f"client:{CONTAINER_FILE}"]


def test_a_container_whose_name_holds_the_services_is_not_taken_for_it(tmp_path):
    executor = FakeDockerExecutor(
        cp_returncode=0, all_names=("ivy_client",), running_names=("ivy_client",)
    )
    records = collect(
        tmp_path, executor, "compose-output-not-found-test", service="client"
    )

    assert warnings_of(records) == [
        "Container client not found, skipping output collection"
    ]
    assert [call[0] for call in executor.calls] == ["ps"]


def test_another_running_container_does_not_make_the_service_running(tmp_path):
    executor = FakeDockerExecutor(
        cp_returncode=0,
        all_names=("client", "ivy_client"),
        running_names=("ivy_client",),
    )
    records = collect(
        tmp_path, executor, "compose-output-not-running-test", service="client"
    )

    assert running_lines(records, "client") == ["Container client running: False"]


class RecordingCollector:
    """Keep each registration the output manager asks for."""

    def __init__(self):
        """Start with no registrations."""
        self.registrations = []

    def register_service_outputs(self, services_managers, log_directory_of):
        """Keep the services and the log folder of each.

        Args:
            services_managers: The services whose outputs are registered.
            log_directory_of: Returns a service's log folder from its name.
        """
        self.registrations.append(
            [
                (service.service_name, log_directory_of(service.service_name))
                for service in services_managers
            ]
        )


def test_the_final_registration_registers_the_copied_outputs_without_waiting(
    tmp_path, monkeypatch
):
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    (tmp_path / "logs" / SERVICE).mkdir(parents=True)
    (tmp_path / "logs" / SERVICE / "trace.log").touch()
    executor = FakeDockerExecutor(cp_returncode=0)
    collector = RecordingCollector()
    manager = DockerComposeOutputManager(
        tmp_path,
        logger=logging.getLogger("compose-output-final-registration-test"),
        docker_executor=executor,
        output_collector=collector,
    )

    manager.perform_final_output_registration([SimpleNamespace(service_name=SERVICE)])

    assert sleeps == []
    assert [call[1] for call in executor.calls if call[0] == "cp"] == [
        f"{SERVICE}:{CONTAINER_FILE}"
    ]
    assert collector.registrations == [
        [(SERVICE, manager.get_service_log_directory(SERVICE))]
    ]
