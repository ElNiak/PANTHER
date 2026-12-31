"""Tests for the cleanup and the listing of a run's output folders.

``remove_empty_directories`` removes the empty folders under a run's output
folder when the run ends. The compose output manager's final output
registration lists each service's files when the environment is torn down,
before the monitor and the containers are stopped. Both walk the folders
without following links. A container can leave in its logs folder a link
that PANTHER cannot follow, such as one into a folder the host user cannot
search, and a running container can remove a folder while it is walked:
neither function raises; each names the entry or the folder in a WARNING and
goes on to every other file and folder.
"""

import logging
import os
import shutil
from types import SimpleNamespace

import pytest

from panther.core.outputs.output_cleanup import remove_empty_directories
from panther.plugins.environments.network_environment.docker_compose.docker_compose_output_manager import (  # noqa: E501
    DockerComposeOutputManager,
)

CLEANUP_LOGGER = "panther.core.outputs.output_cleanup"
MANAGER_LOGGER = "tests.compose_output_listing"

needs_a_user_other_than_root = pytest.mark.skipif(
    os.geteuid() == 0, reason="root follows a link into a mode-000 folder"
)


@pytest.fixture
def plant_unreadable_link():
    """Plant, in a folder, a link that cannot be followed, as a container can.

    The planter makes an empty folder ``locked`` with mode 000 and a relative
    link ``planted.log`` into it. Each locked folder's mode is put back at the
    end, so that the temporary folder can be removed.

    Yields:
        The planter: it takes the folder and returns the link.
    """
    locked_folders = []

    def plant(folder):
        locked = folder / "locked"
        locked.mkdir(parents=True)
        link = folder / "planted.log"
        link.symlink_to("locked/target")
        os.chmod(locked, 0)
        locked_folders.append(locked)
        with pytest.raises(PermissionError):
            link.stat()
        return link

    try:
        yield plant
    finally:
        for locked in locked_folders:
            if locked.exists():
                os.chmod(locked, 0o755)


@pytest.fixture
def unreadable_link(tmp_path, plant_unreadable_link):
    """Plant a link that cannot be followed in a service's logs folder.

    The link is ``planted.log`` and its folder ``locked``, in
    ``<tmp>/logs/svc``.

    Returns:
        The service's logs folder.
    """
    service_dir = tmp_path / "logs" / "svc"
    plant_unreadable_link(service_dir)
    return service_dir


@pytest.fixture
def plant_readable_links(tmp_path):
    """Plant, in a folder, two readable links to folders, as a container can.

    The planter makes ``dirlink``, a link to the folder ``<tmp>/outside``,
    which holds an empty folder ``inner_empty`` and a 3 MiB file
    ``outside.log``, and ``loop``, a link to the folder itself. A walk that
    followed the first would leave the folder it walks; one that followed the
    second would go round in a cycle.

    Returns:
        The planter: it takes the folder and returns the outside folder.
    """

    def plant(folder):
        outside = tmp_path / "outside"
        (outside / "inner_empty").mkdir(parents=True)
        (outside / "outside.log").write_bytes(b"x" * (3 * 1024 * 1024))
        folder.mkdir(parents=True, exist_ok=True)
        dirlink = folder / "dirlink"
        dirlink.symlink_to(outside, target_is_directory=True)
        loop = folder / "loop"
        loop.symlink_to(".", target_is_directory=True)
        assert dirlink.is_symlink() and (dirlink / "inner_empty").is_dir()
        assert (dirlink / "outside.log").is_file()
        assert loop.is_symlink() and (loop / "dirlink").is_symlink()
        return outside

    return plant


@pytest.fixture
def remove_when_listed(monkeypatch):
    """Remove each folder named ``work`` from inside the walk's listing of it.

    As a running container can: the folder is there when its parent is
    listed, and gone when the walk lists the folder itself. ``os.scandir`` is
    patched for the test; every other call passes through.

    Returns:
        The folders the patch removed, in the order it removed them.
    """
    real_scandir = os.scandir
    removed = []

    def scandir(path="."):
        if not isinstance(path, int):
            name = os.fspath(path)
            if os.path.basename(name) == "work" and name not in removed:
                removed.append(name)
                shutil.rmtree(name)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    return removed


@pytest.fixture
def captured(caplog):
    """Capture the cleanup's and the manager's records, whatever their propagation.

    Yields:
        The test's log capture, at INFO for both loggers.
    """
    loggers = [logging.getLogger(name) for name in (CLEANUP_LOGGER, MANAGER_LOGGER)]
    for logger in loggers:
        logger.addHandler(caplog.handler)
        caplog.set_level(logging.INFO, logger=logger.name)
    yield caplog
    for logger in loggers:
        logger.removeHandler(caplog.handler)


def warnings_naming(caplog, name):
    """Return the WARNING records whose message names an entry.

    A record that reaches the capture twice, through its logger and through
    the root logger when the logger propagates, is counted once.

    Args:
        caplog: The test's log capture.
        name: The entry's name.

    Returns:
        The messages of the distinct WARNING records that hold the name.
    """
    records = {id(record): record for record in caplog.records}.values()
    return [
        record.getMessage()
        for record in records
        if record.levelno == logging.WARNING and name in record.getMessage()
    ]


def write_files(paths):
    """Write a one-byte file at each path, making its folders first.

    Args:
        paths: The files to write.
    """
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")


def make_folders(paths):
    """Make each folder, with its parents.

    Args:
        paths: The folders to make.
    """
    for path in paths:
        path.mkdir(parents=True)


def listing_manager(service_dir):
    """Return a compose output manager whose output folder holds service_dir.

    Args:
        service_dir: A service's logs folder, ``<output>/logs/<service>``.

    Returns:
        The manager, logging to the test's manager logger.
    """
    return DockerComposeOutputManager(
        output_dir=service_dir.parent.parent,
        logger=logging.getLogger(MANAGER_LOGGER),
    )


def messages_of(caplog):
    """Return the messages of the captured records.

    Args:
        caplog: The test's log capture.

    Returns:
        Each record's message, in order.
    """
    return [record.getMessage() for record in caplog.records]


class TestRemoveEmptyDirectories:
    """Tests for remove_empty_directories utility."""

    def test_single_empty_dir(self, tmp_path):
        root = tmp_path / "root"
        root.mkdir()
        empty = root / "empty"
        empty.mkdir()

        removed = remove_empty_directories(root)

        assert removed == 2  # empty dir + root itself
        assert not root.exists()

    def test_cascading_empty_dirs(self, tmp_path):
        root = tmp_path / "root"
        (root / "a" / "b" / "c").mkdir(parents=True)

        removed = remove_empty_directories(root)

        assert removed == 4  # c, b, a, root
        assert not root.exists()

    def test_preserves_files(self, tmp_path):
        root = tmp_path / "root"
        root.mkdir()
        (root / "empty").mkdir()
        (root / "has_file").mkdir()
        (root / "has_file" / "data.txt").write_text("content")

        removed = remove_empty_directories(root)

        assert removed == 1  # only "empty" removed
        assert root.exists()
        assert not (root / "empty").exists()
        assert (root / "has_file" / "data.txt").exists()

    def test_mixed_tree(self, tmp_path):
        root = tmp_path / "root"
        (root / "a" / "deep" / "empty").mkdir(parents=True)
        (root / "b").mkdir()
        (root / "b" / "keep.log").write_text("log")
        (root / "c" / "d").mkdir(parents=True)

        removed = remove_empty_directories(root)

        # a/deep/empty, a/deep, a, c/d, c = 5 empty dirs removed
        assert removed == 5
        assert root.exists()  # root has b/ with file
        assert (root / "b" / "keep.log").exists()

    def test_a_link_to_a_folder_stays_without_a_warning(self, tmp_path, captured):
        root, target = tmp_path / "root", tmp_path / "target"
        root.mkdir()
        target.mkdir()
        (root / "link").symlink_to(target)

        removed = remove_empty_directories(root)

        assert removed == 0
        assert (root / "link").is_symlink() and target.is_dir()
        assert messages_of(captured) == []

    def test_nonexistent_root(self, tmp_path):
        removed = remove_empty_directories(tmp_path / "nonexistent")
        assert removed == 0

    def test_file_as_root(self, tmp_path):
        f = tmp_path / "file.txt"
        f.write_text("x")
        removed = remove_empty_directories(f)
        assert removed == 0
        assert f.exists()

    def test_already_empty_root(self, tmp_path):
        root = tmp_path / "root"
        root.mkdir()

        removed = remove_empty_directories(root)

        assert removed == 1
        assert not root.exists()

    def test_nested_with_file_at_middle(self, tmp_path):
        root = tmp_path / "root"
        (root / "a" / "b" / "c").mkdir(parents=True)
        (root / "a" / "b" / "file.txt").write_text("data")

        removed = remove_empty_directories(root)

        # Only c is empty; a and b have content
        assert removed == 1
        assert (root / "a" / "b" / "file.txt").exists()
        assert not (root / "a" / "b" / "c").exists()

    @needs_a_user_other_than_root
    def test_a_link_it_cannot_follow_is_named_and_the_empty_folders_still_go(
        self, unreadable_link, captured
    ):
        root = unreadable_link.parent
        empty = [root / f"empty{i}" for i in range(4)]
        empty += [unreadable_link / f"empty{i}" for i in range(4)]
        empty += [unreadable_link / f"sub{i}" / "empty" for i in range(4)]
        make_folders(empty)
        kept = [unreadable_link / f"sub{i}" / "keep.log" for i in range(4)]
        write_files(kept)

        removed = remove_empty_directories(root)

        # Every empty folder and the empty locked folder go; the service's
        # folder keeps the link and each sub folder a file, so they and the
        # root stay.
        assert removed == len(empty) + 1
        assert [folder for folder in empty if folder.exists()] == []
        assert not (unreadable_link / "locked").exists()
        assert (unreadable_link / "planted.log").is_symlink()
        assert all(path.exists() for path in kept)
        assert len(warnings_naming(captured, "planted.log")) == 1

    @needs_a_user_other_than_root
    def test_the_empty_folders_below_a_link_it_cannot_follow_still_go(
        self, tmp_path, plant_unreadable_link, captured
    ):
        root = tmp_path / "logs"
        inner = root / "svc" / "inner"
        link = plant_unreadable_link(inner)
        empty = [inner / f"sub{i}" / "empty" for i in range(8)]
        empty += [inner / f"sub{i}" / "deeper" / "empty" for i in range(8)]
        make_folders(empty)
        write_files([inner / f"sub{i}" / "deeper" / "keep.log" for i in range(8)])
        write_files([inner / f"sub{i}" / "keep.log" for i in range(8)])

        removed = remove_empty_directories(root)

        assert removed == len(empty) + 1
        assert [folder for folder in empty if folder.exists()] == []
        assert link.is_symlink()
        assert len(warnings_naming(captured, "planted.log")) == 1
        locked = f"Cannot list the folder {inner / 'locked'}"
        assert len(warnings_naming(captured, locked)) == 1

    def test_a_folder_removed_during_the_cleanup_is_named_and_the_rest_go(
        self, tmp_path, remove_when_listed, captured
    ):
        root = tmp_path / "logs"
        service_dir = root / "svc"
        empty = [service_dir / f"sub{i}" / "empty" for i in range(5)]
        make_folders(empty)
        write_files([service_dir / f"sub{i}" / "keep.log" for i in range(5)])
        work = [service_dir / f"sub{i}" / "work" for i in range(5)]
        make_folders(folder / "empty" for folder in work)

        removed = remove_empty_directories(root)

        assert sorted(remove_when_listed) == sorted(str(folder) for folder in work)
        assert removed == len(empty)
        assert [folder for folder in empty if folder.exists()] == []
        for folder in work:
            named = f"Cannot list the folder {folder}"
            assert len(warnings_naming(captured, named)) == 1

    def test_no_folder_is_removed_through_a_link_to_a_folder(
        self, tmp_path, plant_readable_links
    ):
        root = tmp_path / "logs"
        service_dir = root / "svc"
        outside = plant_readable_links(service_dir)
        empty = service_dir / "empty"
        empty.mkdir()

        removed = remove_empty_directories(root)

        assert (outside / "inner_empty").is_dir()
        assert (outside / "outside.log").is_file()
        assert not empty.exists()
        assert removed == 1


class TestComposeOutputListing:
    """The compose output manager's listing goes past what it cannot read."""

    @needs_a_user_other_than_root
    def test_the_listing_names_the_link_and_counts_the_files_beside_it(
        self, unreadable_link, captured
    ):
        files = [unreadable_link / f"file{i:02d}.log" for i in range(10)]
        files += [
            unreadable_link / f"sub{i}" / f"file{j}.log"
            for i in range(5)
            for j in range(2)
        ]
        write_files(files)

        listing_manager(unreadable_link).log_actual_output_files()

        messages = messages_of(captured)
        assert "Service svc: 20 files, 0.00 MB" in messages
        assert "Total output: 20 files, 0.00 MB" in messages
        assert len(warnings_naming(captured, "planted.log")) == 1

    @needs_a_user_other_than_root
    def test_the_files_below_a_link_it_cannot_follow_are_counted(
        self, tmp_path, plant_unreadable_link, captured
    ):
        service_dir = tmp_path / "logs" / "svc"
        inner = service_dir / "inner"
        plant_unreadable_link(inner)
        files = [inner / f"sub{i}" / "file.log" for i in range(8)]
        files += [inner / f"sub{i}" / "deeper" / "file.log" for i in range(8)]
        write_files(files)

        listing_manager(service_dir).log_actual_output_files()

        messages = messages_of(captured)
        assert "Service svc: 16 files, 0.00 MB" in messages
        assert "Total output: 16 files, 0.00 MB" in messages
        assert len(warnings_naming(captured, "planted.log")) == 1
        locked = f"Cannot list the folder {inner / 'locked'}"
        assert len(warnings_naming(captured, locked)) == 1

    def test_a_folder_removed_during_the_listing_is_named_and_the_rest_counted(
        self, tmp_path, remove_when_listed, captured
    ):
        service_dir = tmp_path / "logs" / "svc"
        files = [service_dir / f"file{i}.log" for i in range(4)]
        files += [service_dir / f"sub{i}" / "file.log" for i in range(5)]
        write_files(files)
        work = [service_dir / f"sub{i}" / "work" for i in range(5)]
        write_files(folder / "file.log" for folder in work)

        listing_manager(service_dir).log_actual_output_files()

        messages = messages_of(captured)
        assert sorted(remove_when_listed) == sorted(str(folder) for folder in work)
        assert "Service svc: 9 files, 0.00 MB" in messages
        assert "Total output: 9 files, 0.00 MB" in messages
        for folder in work:
            named = f"Cannot list the folder {folder}"
            assert len(warnings_naming(captured, named)) == 1

    def test_no_file_is_counted_through_a_link_to_a_folder(
        self, tmp_path, plant_readable_links, captured
    ):
        service_dir = tmp_path / "logs" / "svc"
        plant_readable_links(service_dir)
        write_files([service_dir / "file.log", service_dir / "sub" / "file.log"])

        listing_manager(service_dir).log_actual_output_files()

        # Only the two one-byte files count: not the outside file, and
        # nothing twice through the loop.
        messages = messages_of(captured)
        assert "Service svc: 2 files, 0.00 MB" in messages
        assert "Total output: 2 files, 0.00 MB" in messages

    @needs_a_user_other_than_root
    def test_the_final_registration_completes_past_the_link(
        self, unreadable_link, captured
    ):
        registered = []
        collector = SimpleNamespace(
            register_service_outputs=lambda managers, log_dir_of: registered.append(
                managers
            )
        )
        manager = DockerComposeOutputManager(
            output_dir=unreadable_link.parent.parent,
            logger=logging.getLogger(MANAGER_LOGGER),
            output_collector=collector,
        )

        manager.perform_final_output_registration([])

        messages = [record.getMessage() for record in captured.records]
        assert registered == [[]]
        assert "Final output registration completed" in messages
