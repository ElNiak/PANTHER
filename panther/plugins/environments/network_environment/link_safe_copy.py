"""Put what was copied out of a container in the run's folders, following no link.

A container can write in the folders of the run that are mounted in it, so it can
leave a link there, or put one in the stead of a folder, at any time. ``docker
cp`` follows a link at the destination it is given. It therefore writes in a
temporary folder that the container cannot reach, and each file is then renamed
into its place from the folder above it, which is opened without following a link.

A rename makes no second copy, and needs the temporary folder and the place to be
on one file system.

What PANTHER itself writes or reads in those folders is opened in the same way, by
``open()`` with the ``opener`` that ``opener_below`` gives.
"""

import contextlib
import logging
import os
import stat
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Dict, Iterator, List, Optional, Tuple

if TYPE_CHECKING:
    # The executor opens its command logs with this module
    from panther.plugins.environments.network_environment.mixins.subprocess_executor import (  # noqa: E501
        CommandResult,
    )

# How much of two files is compared at a time
_BLOCK = 1024 * 1024


class RefusedPlaceError(OSError):
    """A place in a run's folder where a container left something else.

    Attributes:
        reason: The place's path and what stands there, on one line.
    """

    def __init__(self, reason: str, note: str = ""):
        """Say what stands at the place.

        Args:
            reason: The place's path and what stands there.
            note: Text that the error's message ends with.
        """
        super().__init__(reason + note)
        self.reason = _on_one_line(reason)


def opener_below(folder: Path) -> Callable[[str, int], int]:
    """Return an ``opener`` for ``open()`` that follows no link below a folder.

    Each folder on the way is opened from the one above it, and the file from the
    last one, so a container that puts a link there cannot send the file
    elsewhere, whenever it does so. A file opened for writing has its missing
    folders made. Only a plain file is opened: a named pipe would keep PANTHER
    waiting.

    Args:
        folder: The folder that the opened files lie below. Links on the way to it
            are followed. A container must not be able to replace it.

    Returns:
        The opener. It raises RefusedPlaceError for a link below ``folder``, and
        for a file that is neither a plain one nor a folder.
    """

    def open_below(path: str, flags: int) -> int:
        place = Path(path)
        parts = place.relative_to(folder).parts
        try:
            with _opened_folder(folder, parts[:-1], bool(flags & os.O_CREAT)) as fd:
                return _open_file(fd, place, flags)
        except RefusedPlaceError:
            raise
        except OSError as e:
            # The system was given one name at a time: the error names the path
            raise OSError(e.errno, e.strerror, str(place)) from None

    return open_below


def names_below(folder: Path, place: Path) -> List[str]:
    """Return the names in a folder, reached through no link below another.

    Args:
        folder: The folder to start from, as for opener_below.
        place: The path of the folder to list, below ``folder``.

    Returns:
        The names, sorted.

    Raises:
        OSError: When the folder is missing or cannot be listed;
            RefusedPlaceError when it is a link or lies below one.
    """
    parts = place.relative_to(folder).parts
    with _opened_folder(folder, parts[:-1], False) as above_fd:
        # Listing a folder needs no right to enter it
        listed_fd = _enter_folder(above_fd, place, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return sorted(os.listdir(listed_fd))
        finally:
            os.close(listed_fd)


def place_file(copied_file: Path, folder: Path, parts: Tuple[str, ...]) -> None:
    """Move a file to its place below a folder without following a link.

    Each folder on the way is made when it is missing and opened from the
    folder above it, never through a link, so a container that swaps one
    for a link while the file is being placed cannot send it elsewhere.
    ``folder`` itself is opened as usual, so links on the way to it are
    followed. A file already at the place is replaced; when a folder
    stands there, the file goes inside it under its own name, as
    ``docker cp`` does.

    Args:
        copied_file: The regular file to move, on the same file system.
        folder: The folder the place is relative to.
        parts: The parts of the place's path relative to ``folder``, with
            no ``..`` among them.

    Raises:
        OSError: When a link stands on the way below ``folder`` or at the
            place, or when a folder cannot be made or opened, or the file
            cannot be moved.
    """
    place = folder.joinpath(*parts)
    with _opened_folder(folder, parts[:-1]) as folder_fd:
        if stat.S_ISDIR(_mode_unless_link(folder_fd, place)):
            inner_fd = _enter_folder(folder_fd, place)
            try:
                _replace(copied_file, inner_fd, place / copied_file.name, {}, True)
            finally:
                os.close(inner_fd)
        else:
            _replace(copied_file, folder_fd, place, {}, True)


def copy_folder(
    run: Callable[[List[str]], "CommandResult"],
    container: str,
    source: str,
    folder: Path,
    name: str,
    logger: logging.Logger,
    placed_links: Optional[Dict[str, str]] = None,
) -> "CommandResult":
    """Copy a container's folder into one of a run, following no link there.

    ``docker cp`` writes in a new folder beside ``folder``, and each entry is
    then moved to its place in ``folder / name``. The folders are merged and take
    the container's modes and times, and a file or link in the way of a link of
    the container is replaced. An entry whose place is a link, or lies below one,
    or that cannot be placed, is left out and named in a WARNING, a folder for
    all that it holds; the others are still placed. Each place that is a link, or
    holds a larger file as below, is named by itself; the entries of one folder
    that fail for another common reason share a WARNING. A file that may not be
    written is not named when its place already holds the same content, as in a
    folder that the container and the run share.

    What an unfinished copy brought out is placed too, whether ``docker cp``
    failed, timed out or was interrupted. Its files may be cut off, so none
    replaces a larger file: that one stays, and a WARNING names the place.

    A folder that an earlier copy placed with a mode that keeps its owner from
    entering it or writing in it, such as 0600 or 0555, takes no file from a
    later copy: giving it another mode by its name could change something outside
    the run. What one that cannot be entered holds is named, as the folder itself
    or as its entries, depending on the system; an empty one may go unnamed. In a
    read-only one only new and changed files are named.

    Placing holds one folder open per level, so what lies deeper than the
    open-file limit is left out and named.

    Args:
        run: Runs a command, given as a list of words.
        container: The container's name.
        source: The folder's path in the container.
        folder: The run's folder, mounted in the container. Links on the way to
            it are followed.
        name: The name, in ``folder``, of the folder to copy into.
        logger: Where what is not copied is named.
        placed_links: The links that earlier copies into ``folder`` placed, each
            place with its target, which this copy brings up to date. A file may
            replace such a link while it still has that target.

    Returns:
        What ``run`` returned.

    Raises:
        OSError: When the temporary folder cannot be made, which a WARNING says
            too. What ``run`` raises is raised as well.
    """
    try:
        temporary = _make_folder_beside(folder)
    except OSError as e:
        logger.warning(
            f"Could not copy {source} from {container}: no temporary folder could "
            f"be made for it: {e}"
        )
        raise
    result = None
    try:
        try:
            result = run(["docker", "cp", f"{container}:{source}/.", str(temporary)])
            return result
        finally:
            # docker cp may have given it the container's mode
            temporary.chmod(stat.S_IRWXU)
            # A copy that succeeded makes the target folder, even for an empty one
            succeeded = result is not None and result.returncode == 0
            if succeeded or any(temporary.iterdir()):
                try:
                    with _opened_folder(folder, (name,)) as folder_fd:
                        _place_entries(
                            temporary,
                            folder_fd,
                            folder / name,
                            source,
                            container,
                            logger,
                            {} if placed_links is None else placed_links,
                            succeeded,
                        )
                except OSError as e:
                    warn_not_copied(logger, source, container, folder / name, e)
    finally:
        remove_temporary_folder(temporary, f"copy {source} from {container}", logger)


def warn_not_copied(
    logger: logging.Logger,
    source: str,
    container: str,
    place: Path,
    error: BaseException,
    others: str = "",
) -> None:
    """Name an entry of a container that was not copied, and why, in a WARNING.

    A container chooses its files' names: a line break or a byte that is not
    UTF-8 is shown escaped.

    Args:
        logger: The logger to use.
        source: The entry's path in the container.
        container: The container's name.
        place: Where the entry was to go.
        error: What stopped it.
        others: Text to end the message with.
    """
    reason = getattr(error, "strerror", None) or error
    text = f"Could not copy {source} from {container} to {place}: {reason}{others}"
    logger.warning(_on_one_line(text))


def _on_one_line(text: str) -> str:
    """Return a text with its line breaks and what is not UTF-8 shown escaped."""
    return (
        text.replace("\n", "\\n")
        .replace("\r", "\\r")
        .encode("utf-8", "backslashreplace")
        .decode("utf-8")
    )


def remove_temporary_folder(
    temporary: Path, purpose: str, logger: logging.Logger
) -> None:
    """Remove a temporary folder, or name it in a WARNING when it cannot be.

    No container can reach the folder, so it is removed by path, with no folder
    held open: neither its depth nor the modes that a container gave its folders
    keep it there. Its links are removed, not followed.

    Args:
        temporary: The folder to remove, with all that it holds.
        purpose: What the folder was made to do.
        logger: The logger to use.
    """
    folders = [str(temporary)]
    try:
        # The list grows as folders are found, each after the one that holds it
        for folder in folders:
            os.chmod(folder, stat.S_IRWXU)
            with os.scandir(folder) as found:
                entries = list(found)
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    folders.append(entry.path)
                else:
                    os.unlink(entry.path)
        for folder in reversed(folders):
            os.rmdir(folder)
    except OSError as e:
        logger.warning(
            f"Could not remove the temporary folder {temporary} made to {purpose}: {e}"
        )


def _make_folder_beside(folder: Path) -> Path:
    """Make a temporary folder in the one that holds ``folder``.

    ``folder`` is mounted in the container, and the folder that holds it is not.
    """
    return Path(tempfile.mkdtemp(prefix=".", dir=Path(folder).resolve().parent))


def _place_entries(
    copied: Path,
    folder_fd: int,
    place: Path,
    source: str,
    container: str,
    logger: logging.Logger,
    placed_links: Dict[str, str],
    succeeded: bool,
) -> None:
    """Move the entries of a copied folder into an open folder.

    Args:
        copied: The copied folder, which the container cannot reach.
        folder_fd: The open folder the entries go to.
        place: The path of that folder.
        source: The path of the copied folder in the container.
        container: The container's name.
        logger: Where what is not placed is named.
        placed_links: The links earlier copies placed, as for copy_folder.
        succeeded: Whether the copy brought out every file whole.
    """
    # An entry can only be moved out of a folder that can be written
    copied.chmod(stat.S_IRWXU)
    refused: Dict[str, List[Tuple[str, BaseException]]] = {}
    for entry in sorted(copied.iterdir()):
        try:
            if stat.S_ISDIR(entry.lstat().st_mode):
                _place_folder(
                    entry,
                    folder_fd,
                    place / entry.name,
                    f"{source}/{entry.name}",
                    container,
                    logger,
                    placed_links,
                    succeeded,
                )
            else:
                _replace(entry, folder_fd, place / entry.name, placed_links, succeeded)
        # Folders too deep for the recursion are left out as others are
        except (OSError, RecursionError) as e:
            if isinstance(e, PermissionError) and _is_already_there(
                entry, folder_fd, place / entry.name
            ):
                continue
            reason = str(getattr(e, "strerror", None) or e)
            refused.setdefault(reason, []).append((entry.name, e))
    for entries in refused.values():
        name, error = entries[0]
        others = f" (and {len(entries) - 1} more entries of {source})"
        warn_not_copied(
            logger,
            f"{source}/{name}",
            container,
            place / name,
            error,
            others if len(entries) > 1 else "",
        )


def _place_folder(
    copied: Path,
    folder_fd: int,
    place: Path,
    source: str,
    container: str,
    logger: logging.Logger,
    placed_links: Dict[str, str],
    succeeded: bool,
) -> None:
    """Merge a copied folder into the one at its place, made when it is missing.

    Args:
        copied: The copied folder.
        folder_fd: The open folder that holds ``place``.
        place: The path of the folder to merge into; only its name is looked up.
        source: The path of the copied folder in the container.
        container: The container's name.
        logger: Where what is not placed is named.
        placed_links: The links earlier copies placed, as for copy_folder.
        succeeded: Whether the copy brought out every file whole.

    Raises:
        OSError: When ``place`` is a link, or cannot be made or opened.
    """
    status = copied.lstat()
    with contextlib.suppress(FileExistsError):
        os.mkdir(place.name, dir_fd=folder_fd)
    inner_fd = _enter_folder(folder_fd, place)
    try:
        _place_entries(
            copied, inner_fd, place, source, container, logger, placed_links, succeeded
        )
        # A folder that another user owns keeps its own mode and times. The mode
        # comes last: it may close the folder to its owner.
        with contextlib.suppress(PermissionError):
            times = (status.st_atime_ns, status.st_mtime_ns)
            os.utime(".", ns=times, dir_fd=inner_fd)
            os.chmod(".", stat.S_IMODE(status.st_mode), dir_fd=inner_fd)
    finally:
        os.close(inner_fd)


def _replace(
    copied: Path,
    folder_fd: int,
    place: Path,
    placed_links: Dict[str, str],
    succeeded: bool,
) -> None:
    """Move a file or a link to its place in an open folder.

    A file takes the place of no link but one that an earlier copy placed, while it
    still has its target. A link takes the place of any: it is moved as a link.

    Args:
        copied: The file or link to move, on the same file system.
        folder_fd: The open folder that holds ``place``.
        place: The path to move it to; only its name is looked up.
        placed_links: The links earlier copies placed, each place with its
            target. This move is noted there.
        succeeded: Whether ``copied`` is whole. If it may be cut off, it replaces
            no larger file.

    Raises:
        OSError: When a file's place is any other link, or holds a larger file that
            stays, when the place is a folder, or when the move fails.
    """
    target = os.readlink(copied) if copied.is_symlink() else None
    placed = placed_links.pop(str(place), None)
    if target is None:
        mode = _mode_unless_link(folder_fd, place, placed)
        if not succeeded and stat.S_ISREG(mode):
            there = os.stat(place.name, dir_fd=folder_fd, follow_symlinks=False)
            if there.st_size > copied.lstat().st_size:
                raise OSError(f"{place} is larger, and docker cp did not succeed")
    # A link put at the name after this check is replaced, not followed
    os.replace(copied, place.name, dst_dir_fd=folder_fd)
    if target is not None:
        placed_links[str(place)] = target


def _is_already_there(copied: Path, folder_fd: int, place: Path) -> bool:
    """Return whether an open folder holds a file with a copied file's content.

    Args:
        copied: The copied entry.
        folder_fd: The open folder that holds ``place``.
        place: The path of the other file; only its name is looked up, and
            nothing but a regular file is opened.

    Returns:
        True when both are regular files with the same bytes; False otherwise, and
        when either cannot be read.
    """

    def open_theirs(_name: str, flags: int) -> int:
        return _open_file(folder_fd, place, flags)

    try:
        modes = (copied.lstat().st_mode, _mode_unless_link(folder_fd, place))
        if not all(stat.S_ISREG(mode) for mode in modes):
            return False
        with (
            open(copied, "rb") as ours,
            open(place.name, "rb", opener=open_theirs) as theirs,
        ):
            status = os.fstat(theirs.fileno())
            if (
                not stat.S_ISREG(status.st_mode)
                or status.st_size != os.fstat(ours.fileno()).st_size
            ):
                return False
            while block := ours.read(_BLOCK):
                if theirs.read(_BLOCK) != block:
                    return False
            return True
    except OSError:
        return False


@contextlib.contextmanager
def _opened_folder(
    folder: Path, parts: Tuple[str, ...], make: bool = True
) -> Iterator[int]:
    """Open a folder below another, following no link below that one.

    Args:
        folder: The folder to start from, opened as usual.
        parts: The names of the folders on the way.
        make: Whether each of these is made when it is missing.

    Yields:
        The file descriptor of the last folder, closed at the end.

    Raises:
        OSError: When a folder cannot be made or opened, or is a link.
    """
    place = folder
    # folder_fd always names the folder to close at the end: it takes the next
    # one before the one being left is closed, so an interrupt between the two
    # closes none a second time.
    folder_fd = os.open(folder, _folder_flags())
    try:
        for part in parts:
            place = place / part
            if make:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, dir_fd=folder_fd)
            left_fd, folder_fd = folder_fd, _enter_folder(folder_fd, place)
            os.close(left_fd)
        yield folder_fd
    finally:
        os.close(folder_fd)


def _folder_flags() -> int:
    """Return the flags that open a folder to place a copied file in it.

    The folder is opened for search only, since a folder the host user can
    write but not list still takes a file. That needs a Python that offers
    ``O_PATH`` (Linux) or ``O_SEARCH`` (macOS), and one built against an
    older macOS SDK offers neither: the folder is then opened for reading.
    The flags are worked out at each use, so the module can be imported
    where ``os`` lacks these names.
    """
    return os.O_DIRECTORY | getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))


def _enter_folder(folder_fd: int, path: Path, flags: Optional[int] = None) -> int:
    """Open a folder from the open folder that holds it.

    Args:
        folder_fd: The open folder that holds ``path``. It stays open: the
            caller closes it, and the returned one too.
        path: The path of the folder to open; only its name is looked up.
        flags: The flags to open it with; None for those of _folder_flags.

    Returns:
        The file descriptor of the opened folder.

    Raises:
        OSError: When ``path`` is a link, is not a folder or cannot be
            opened.
    """
    if flags is None:
        flags = _folder_flags()
    try:
        return os.open(path.name, flags | os.O_NOFOLLOW, dir_fd=folder_fd)
    except OSError:
        # The error can be the same for a link and for a plain file, so
        # the link is looked for, to be named as one
        _mode_unless_link(folder_fd, path)
        raise


def _open_file(folder_fd: int, place: Path, flags: int) -> int:
    """Open a plain file of an open folder, without following a link.

    Args:
        folder_fd: The open folder that holds ``place``.
        place: The path of the file; only its name is looked up.
        flags: The flags to open it with. A file they make gets the modes that
            ``open()`` gives.

    Returns:
        The file descriptor. It may be a folder's, which ``open()`` refuses.

    Raises:
        OSError: When the file cannot be opened; RefusedPlaceError when it is a
            link, or neither a plain file nor a folder.
    """
    if _may_be_opened(_mode_unless_link(folder_fd, place)):
        # The container can swap the file after this look at it. Opening a named
        # pipe would wait for its other end, and a terminal could become this
        # process's own.
        flags |= os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
        try:
            file_fd = os.open(place.name, flags, 0o666, dir_fd=folder_fd)
        except OSError:
            # The error does not say what was put there: a second look does
            if _may_be_opened(_mode_unless_link(folder_fd, place)):
                raise
        else:
            if _may_be_opened(os.fstat(file_fd).st_mode):
                return file_fd
            os.close(file_fd)
    raise RefusedPlaceError(f"{place} is not a plain file")


def _may_be_opened(mode: int) -> bool:
    """Return whether a mode is a plain file's, a folder's, or 0 for no entry."""
    return not mode or stat.S_ISREG(mode) or stat.S_ISDIR(mode)


def _mode_unless_link(folder_fd: int, path: Path, allowed: Optional[str] = None) -> int:
    """Return the mode of an entry of an open folder, refusing a link.

    Args:
        folder_fd: The open folder that holds ``path``.
        path: The path of the entry; only its name is looked up.
        allowed: The target of the one link that is not refused.

    Returns:
        The entry's ``st_mode``, or 0 when there is no such entry.

    Raises:
        OSError: When the entry is a link, or cannot be read.
    """
    try:
        mode = os.stat(path.name, dir_fd=folder_fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return 0
    if stat.S_ISLNK(mode) and (
        allowed is None or os.readlink(path.name, dir_fd=folder_fd) != allowed
    ):
        raise RefusedPlaceError(f"{path} is a link", ", which the copy does not follow")
    return mode
