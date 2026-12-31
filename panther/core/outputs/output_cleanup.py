"""Utility for cleaning up empty directories after experiment runs.

Docker bind mounts and entrypoint mkdir -p commands create directories
that may never receive files. This module provides safe cleanup of those
empty directories using Path.rmdir() which only succeeds on empty dirs.
"""

import logging
import os
from pathlib import Path
from typing import Iterator

logger = logging.getLogger(__name__)


def walk_entries(root: Path, log: logging.Logger) -> Iterator[Path]:
    """Yield every entry under root, without following links.

    Each folder is listed once, and the walk descends into each subfolder it
    lists, but not into a link to a folder. Every entry is yielded, links
    included, before the walk lists the folders below it. A folder the walk
    cannot list, such as one the host user cannot search or one removed
    during the walk, is named in a WARNING, and the walk goes on with the
    other folders. An entry whose type cannot be read without following it
    is yielded and not descended into.

    Args:
        root: The folder to walk. It is listed, but not yielded.
        log: The logger that names a folder the walk cannot list.

    Yields:
        The path of each entry under root.
    """
    pending = [root]
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(folder) as listing:
                entries = list(listing)
        except OSError as e:
            log.warning("Cannot list the folder %s: %s", folder, e.strerror or e)
            continue
        for entry in entries:
            path = folder / entry.name
            yield path
            try:
                is_folder = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_folder = False
            if is_folder:
                pending.append(path)


def remove_empty_directories(root: Path) -> int:
    """Remove empty directories under root, walking bottom-up.

    Uses Path.rmdir() which only succeeds on empty directories, making
    this operation safe by design - it cannot delete directories with files.

    The folders are found by walk_entries, which does not descend into a link
    to a folder. An entry whose type cannot be read, such as a link a
    container leaves into a folder the host user cannot search, is named in a
    WARNING and left in place. A folder the walk cannot list, such as one
    removed during the cleanup, is named in a WARNING. The cleanup goes on
    past both, to the other entries and folders.

    Args:
        root: Root directory to clean. The root itself is also removed if empty.

    Returns:
        Number of directories removed.
    """
    if not root.exists() or not root.is_dir():
        return 0

    removed = 0

    directories = []
    for path in walk_entries(root, logger):
        try:
            if path.is_dir() and not path.is_symlink():
                directories.append(path)
        except OSError as e:
            logger.warning("Cannot read the type of %s: %s", path, e)

    # Sort all directories deepest-first for bottom-up removal
    dirs = sorted(directories, key=lambda p: len(p.parts), reverse=True)

    for d in dirs:
        try:
            d.rmdir()
            removed += 1
            logger.debug("Removed empty directory: %s", d)
        except OSError as e:
            import errno

            if e.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                logger.warning("Cannot remove directory %s: %s", d, e)

    # Try root itself
    try:
        root.rmdir()
        removed += 1
        logger.debug("Removed empty root directory: %s", root)
    except OSError as e:
        import errno

        if e.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            logger.warning("Cannot remove root directory %s: %s", root, e)

    if removed > 0:
        logger.info("Removed %d empty directories under %s", removed, root)

    return removed
