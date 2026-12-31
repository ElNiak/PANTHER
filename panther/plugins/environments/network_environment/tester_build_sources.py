"""What a formal tester mounts, given to the build of a test's image.

Docker Compose mounts a tester's own volumes in its container, where the tester
compiles its test. Localhost and Shadow compile while they build the test's image,
and a build has no volumes: each folder is a named build context instead, which the
environment's Dockerfile template reads by its name.

Two kinds of volume would not work, and no shipped tester has one: a single file that
is not read-only, since a build context is a folder, and a model's folder whose own
``.dockerignore`` leaves its sources out.
"""

import os
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Tuple

# A volume: host part, container path and mode. The container path is absolute, so a
# colon before it belongs to the host part
_VOLUME = re.compile(r"(.+):(/[^:]*)(?::([^:/]*))?", re.DOTALL)


@dataclass(frozen=True)
class TesterBuildSource:
    """One volume of a formal tester, as the build of the test's image gets it.

    Attributes:
        context: The name of the build context.
        folder: This computer's folder that the context is.
        path: What the tester's stage takes from the folder; ``.`` is all of it.
        target: Where the tester reads it in its image.
        read_only: Whether the volume is mounted read-only. The build copies such a
            volume whole. The tester writes in any other, so that one holds more than
            sources, and the template takes only what a compilation reads.
    """

    context: str
    folder: str
    path: str
    target: str
    read_only: bool


def _own_mounts(service: Any) -> List[Tuple[str, str, bool]]:
    """Return what a tester mounts itself of this computer.

    Each is the host path, the container path and whether it is read-only. A host part
    with a slash, or that starts with ``.`` or ``~``, is a path. It is made absolute
    against the directory panther runs from, as ``_config_volumes()`` does with one that
    starts with ``.``, ``~`` or ``/``. Any other is the name of a Docker volume, which a
    build cannot read, and is left out. No shipped configuration gives a tester a path
    that is not absolute.

    The volumes of the service's configuration are left out: Localhost and Shadow
    ignore those.
    """
    volumes = getattr(service, "volumes", None)
    if not isinstance(volumes, (list, tuple)):
        return []
    own = [volume for volume in volumes if isinstance(volume, str)]
    configured = getattr(service, "_config_volumes", list)()
    for volume in configured:
        if volume in own:
            own.remove(volume)
    mounts = []
    for volume in filter(None, map(_VOLUME.fullmatch, own)):
        host, target, mode = volume.groups()
        if "/" in host or host.startswith((".", "~")):
            host = os.path.abspath(os.path.expanduser(host))
            mounts.append((host, target, "ro" in (mode or "").split(",")))
    return mounts


def tester_build_sources(
    services: Iterable[Any],
) -> Dict[str, List[TesterBuildSource]]:
    """Return what the build of a test's image takes from this computer.

    Docker applies the ``.dockerignore`` at the root of a build context, and a
    folder that a tester mounts may hold one that leaves everything out. The context
    of a read-only volume is therefore the folder around it.

    Args:
        services: The test's service managers.

    Returns:
        The sources of each formal tester, by its service name. A service that is no
        formal tester has no entry.
    """
    sources: Dict[str, List[TesterBuildSource]] = {}
    for number, service in enumerate(services, start=1):
        is_formal_tester = getattr(service, "is_formal_verification_tester", None)
        if is_formal_tester is None or not is_formal_tester():
            continue
        found = sources[service.service_name] = []
        for place, mount in enumerate(_own_mounts(service), start=1):
            host, target, read_only = mount
            folder, path = os.path.split(host) if read_only else (host, ".")
            # A context's name is an image name to Docker: a service's name may
            # hold what an image's cannot, so the numbers stand for it
            context = f"panther-tester-{number}-{place}"
            found.append(TesterBuildSource(context, folder, path, target, read_only))
    return sources
