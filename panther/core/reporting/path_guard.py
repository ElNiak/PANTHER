"""Questions about the files of a run, each under a guard of its own.

A run's folder can hold a folder that may not be entered, a link into one, or a
file that another process removes. ``Path.exists``, ``Path.is_file`` and
``Path.is_dir`` raise for the first two in some Python versions and answer False
in others, so one such path could end a scan in one version and go unnoticed in
the other. A :class:`PathGuard` gives one answer in all of them, and keeps the
paths that could not be read, so that a reader can name them.
"""

import errno
import logging
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, Optional, Tuple, Union

logger = logging.getLogger(__name__)

# The size, the modification time and the change time of a file or a folder;
# None for one that is missing or that the system tells nothing about.
PathState = Optional[Tuple[int, int, int]]


def path_state(path: Union[str, Path]) -> PathState:
    """Return what tells a later look whether a file or folder has changed.

    Args:
        path: The file or folder. A link is followed.

    Returns:
        Its size, modification time and change time (chmod and chown move the
        last one), or None if it is missing, may not be looked at, or is a
        folder that may not be entered.
    """
    try:
        found = os.stat(path)
        if stat.S_ISDIR(found.st_mode):
            found = os.stat(os.path.join(path, os.curdir))
    except (OSError, ValueError):
        return None
    return found.st_size, found.st_mtime_ns, found.st_ctime_ns


def is_unchanged(unread: Dict[Path, PathState]) -> bool:
    """Say whether every path of a ``PathGuard.unread`` is still as it was.

    Args:
        unread: Paths that could not be read, each with its state then.

    Returns:
        False if one of them was repaired, removed or changed since, so that
        reading it again can give something else.
    """
    # lexists: a locked folder has no state, and neither has a removed one.
    return all(
        os.path.lexists(path) and path_state(path) == state
        for path, state in unread.items()
    )


class PathGuard:
    """Looks at files and folders one at a time and keeps those it cannot read.

    Attributes:
        unread: The paths that could not be read, or only in part, each with
            its state before that reading. A folder that may not be entered
            stands for everything in it. A path that is missing is not kept.
    """

    def __init__(self) -> None:
        """Start with no unread path."""
        self.unread: Dict[Path, PathState] = {}

    def look_at(self, path: Union[str, Path]) -> Optional[os.stat_result]:
        """Look at one path, following a link.

        Args:
            path: The file or folder.

        Returns:
            What ``os.stat`` gives, or None if the path is missing, or if the
            system refuses the look, in which case the path is kept as unread.
        """
        try:
            return os.stat(path)
        except (FileNotFoundError, NotADirectoryError, ValueError):
            return None  # ValueError: a name that no file can have
        except OSError as e:
            if e.errno != errno.ENAMETOOLONG:
                self.could_not_read(path, e)
            return None

    def is_folder(self, path: Union[str, Path]) -> bool:
        """Say whether a path is a folder; ``look_at`` says how it is asked."""
        found = self.look_at(path)
        return found is not None and stat.S_ISDIR(found.st_mode)

    def is_file(self, path: Union[str, Path]) -> bool:
        """Say whether a path is a regular file; ``look_at`` says how it is asked."""
        found = self.look_at(path)
        return found is not None and stat.S_ISREG(found.st_mode)

    def forget(self, folder: Union[str, Path]) -> None:
        """Drop what is kept of a folder, itself and all in it.

        Args:
            folder: The folder, before it is read again.
        """
        for path in list(self.unread):
            if Path(folder) in (path, *path.parents):
                del self.unread[path]

    def could_not_read(
        self,
        path: Union[str, Path],
        error: Optional[Exception] = None,
        state: PathState = None,
    ) -> bool:
        """Keep a path as unread, unless it is missing.

        Args:
            path: The file or folder. The outermost folder around it that may
                not be entered is kept in its place, if there is one.
            error: What the reading raised. It says whether the path was
                missing then: another process can have made it anew.
            state: What ``path_state`` gave before the reading that failed.

        Returns:
            True if the path is kept and was not kept before.
        """
        if error is not None and isinstance(
            error.__cause__ or error, (FileNotFoundError, NotADirectoryError)
        ):
            return False
        unread = Path(path)
        for folder in Path(path).parents:
            try:
                os.stat(os.path.join(folder, os.curdir))
                break
            except (FileNotFoundError, NotADirectoryError):
                return False
            except OSError:
                unread, state = folder, None
        if not os.path.lexists(unread):
            return False
        is_new = unread not in self.unread
        self.unread[unread] = state
        logger.debug("Could not read %s", ascii(str(unread)))
        return is_new

    @contextmanager
    def reading(self, path: Union[str, Path]) -> Iterator[None]:
        """Keep a path as unread if the block cannot read or parse it.

        Args:
            path: The file or folder the block reads.

        Yields:
            Nothing.

        Raises:
            OSError: As the block raises it.
            ValueError: As the block raises it, for a text that cannot be
                decoded or parsed.
            RecursionError: As the block raises it, for JSON nested too deeply.
        """
        state = path_state(path)
        try:
            yield
        except (OSError, ValueError, RecursionError) as e:
            self.could_not_read(path, e, state)
            raise
