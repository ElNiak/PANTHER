"""Shared utilities for network environment implementations."""

import logging
from typing import Any, Dict, Iterable, Optional

from panther.core.docker_builder.caching.docker_image_cache import (
    PANTHER_BUILT_LABEL,
    PANTHER_PROJECT_LABEL,
)

logger = logging.getLogger(__name__)

# The most seconds one docker command of a cleanup may take, so that a daemon
# that never answers cannot hold the end of a run
LIST_TIMEOUT_SECONDS = 30
REMOVE_TIMEOUT_SECONDS = 120


def first_error_line(result: Any) -> str:
    """Return a failed command's first error line, or its exit status.

    A line that starts with ``WARNING`` is passed over when another follows,
    since a warning is not what made the command fail.

    Args:
        result: The finished command, with its ``stderr`` and ``returncode``.

    Returns:
        The first line of ``stderr`` that is not a warning, its first line when
        all are, or ``exit status N`` when it is empty.
    """
    lines = [x.strip() for x in (result.stderr or "").splitlines() if x.strip()]
    if not lines:
        return f"exit status {result.returncode}"
    return next((x for x in lines if not x.startswith("WARNING")), lines[0])


class RemovedResourceCounts(Dict[str, int]):
    """The Docker resources a cleanup removed, counted by kind.

    ``failed_kinds`` names, in cleanup order, each kind whose listing or
    removal failed. ``copy()`` keeps it; ``dict(removed)`` gives the plain
    dictionary of counts, which cannot.

    A result compares equal to the plain dictionary of its counts, and to
    another result only when their ``failed_kinds`` are equal too. Equality is
    therefore not transitive: two results with the same counts and different
    ``failed_kinds`` each equal the plain dictionary, but not each other.
    """

    def __init__(
        self,
        counts: Optional[Dict[str, int]] = None,
        failed_kinds: Iterable[str] = (),
    ):
        """Hold ``counts`` and the kinds that could not be cleaned.

        Args:
            counts: Removed resources, by kind; none when left out.
            failed_kinds: The kinds whose listing or removal failed.
        """
        super().__init__(counts or {})
        self.failed_kinds = list(failed_kinds)

    def __repr__(self) -> str:
        """Show the counts and the kinds that failed."""
        return (
            f"{type(self).__name__}({super().__repr__()}, "
            f"failed_kinds={self.failed_kinds!r})"
        )

    def __eq__(self, other: object) -> bool:
        """Compare the counts, and with another result its failed kinds too."""
        if (
            isinstance(other, RemovedResourceCounts)
            and self.failed_kinds != other.failed_kinds
        ):
            return False
        return super().__eq__(other)

    def __ne__(self, other: object) -> bool:
        """Negate ``==``; ``dict`` would compare the counts alone."""
        return not self == other

    def copy(self) -> "RemovedResourceCounts":
        """Return a copy that keeps the failed kinds."""
        return RemovedResourceCounts(self, self.failed_kinds)


class NetworkEnvironmentUtils:
    """Shared utilities for all network environments."""

    @staticmethod
    def cleanup_docker_resources(
        prefix: str,
        remove_images: bool = True,
        remove_volumes: bool = True,
        remove_networks: bool = True,
    ) -> RemovedResourceCounts:
        """Clean up the Docker resources PANTHER made for one project.

        A container, volume or network is removed when it carries PANTHER's
        project label with exactly ``prefix`` as its value, and an image when
        PANTHER built it and its repository is named exactly ``prefix``. What
        only has a like name, another test's or not PANTHER's, is left.

        A docker command that fails (it cannot run, or docker exits with an
        error status, for example when the daemon is unreachable or a removal
        is refused) is logged at WARNING with docker's first error line, and
        the cleanup goes on with the next kind. A docker command that does not
        finish in time, ``LIST_TIMEOUT_SECONDS`` for a listing and
        ``REMOVE_TIMEOUT_SECONDS`` for a removal, is stopped and logged at
        WARNING with that limit, and with the first refusal of the kind that
        came before it; the cleanup then goes on with the next kind too. Only
        the resources docker removed are counted; a removal that was stopped
        counts none of its own.

        Args:
            prefix: The project's name, matched whole
            remove_images: Whether to remove images
            remove_volumes: Whether to remove volumes
            remove_networks: Whether to remove networks

        Returns:
            Dictionary with counts of removed resources; its ``failed_kinds``
            attribute names each kind a docker command failed for.
        """
        import subprocess

        of_project = ["--filter", f"label={PANTHER_PROJECT_LABEL}={prefix}"]
        built = ["--filter", f"label={PANTHER_BUILT_LABEL}=true"]
        kinds = [
            (
                "containers",
                True,
                ["docker", "ps", "-a", "-q", *of_project],
                ["docker", "rm", "-f"],
            ),
            (
                "images",
                remove_images,
                ["docker", "images", "-q", *built, prefix],
                ["docker", "rmi", "-f"],
            ),
            (
                "volumes",
                remove_volumes,
                ["docker", "volume", "ls", "-q", *of_project],
                ["docker", "volume", "rm", "-f"],
            ),
            (
                "networks",
                remove_networks,
                ["docker", "network", "ls", "-q", *of_project],
                ["docker", "network", "rm"],
            ),
        ]
        removed = {kind: 0 for kind, _, _, _ in kinds}
        failed_kinds = []

        for kind, wanted, list_cmd, remove_cmd in kinds:
            if not wanted:
                continue
            refused = []
            try:
                listing = subprocess.run(
                    list_cmd,
                    capture_output=True,
                    text=True,
                    timeout=LIST_TIMEOUT_SECONDS,
                )
                if listing.returncode != 0:
                    failed_kinds.append(kind)
                    logger.warning(
                        "Could not list Docker %s with prefix '%s': %s",
                        kind,
                        prefix,
                        first_error_line(listing),
                    )
                    continue
                ids = listing.stdout.split()
                if not ids:
                    continue
                # docker network rm stops at the first network it cannot remove,
                # so networks are removed one by one; the others in one call.
                batches = [[i] for i in ids] if kind == "networks" else [ids]
                for batch in batches:
                    removal = subprocess.run(
                        remove_cmd + batch,
                        capture_output=True,
                        text=True,
                        timeout=REMOVE_TIMEOUT_SECONDS,
                    )
                    if removal.returncode == 0:
                        removed[kind] += len(batch)
                    else:
                        refused.append(first_error_line(removal))
                if refused:
                    failed_kinds.append(kind)
                    logger.warning(
                        "Could not remove Docker %s with prefix '%s' (%d of %d "
                        "refused): %s",
                        kind,
                        prefix,
                        len(ids) - removed[kind],
                        len(ids),
                        refused[0],
                    )
            except subprocess.TimeoutExpired as e:
                # The exception's own text prints the command, every id included.
                failed_kinds.append(kind)
                logger.warning(
                    "Could not %s Docker %s with prefix '%s': docker did not "
                    "finish within %s s%s",
                    "list" if e.cmd == list_cmd else "remove",
                    kind,
                    prefix,
                    e.timeout,
                    f"; refused before that: {refused[0]}" if refused else "",
                )
            except (OSError, ValueError) as e:
                failed_kinds.append(kind)
                logger.warning(
                    "Could not clean up Docker %s with prefix '%s': %s", kind, prefix, e
                )

        return RemovedResourceCounts(removed, failed_kinds)
