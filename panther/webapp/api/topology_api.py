"""Topology API Endpoints.

Read-only FastAPI routes over the experiment configs in
``experiment-config/base``, loaded through ``ConfigService`` as the topology
page loads them: ``/configs`` lists their file names, ``/config/{filename}``
returns a listed config's topology graph from
``TopologyService.parse_config_to_graph`` (the ECharts structure the topology
page draws), and ``/config/{filename}/raw`` returns its parsed content.  A name
the listing does not hold returns 404.  A listed file that does not load as a
YAML mapping (not valid YAML, not a mapping, or a link that leaves the project
or names a file that is not YAML) returns 422 with a fixed detail, and the
reason is logged.  So does a config whose size passes 200,000 once its YAML
aliases are expanded, as the routes' JSON expands them, where each key and
each value counts one and each character of a string or of bytes one more,
but a number counts the characters of its text: ``4433`` counts four.
Only the config is counted: the answer has no size limit, so a small file
that repeats a test with many services can give a graph of many megabytes,
and every page waits while it is built.
A config that
loads as a mapping but has a malformed shape (for example ``tests: null``, a
non-empty mapping as ``tests``, a test that is not a mapping, or
``services: null``) makes the graph route return 500, as the topology page
fails on it; its raw route still returns it.  A listed file that cannot be
read returns 500, and so does a key or value JSON cannot encode (binary data
that is not UTF-8 text) on the raw route, or on the graph route when the graph
shows it.  So does, on both routes, a file nested too deep for the YAML loader.
Under the NiceGUI app that mounts this router, ``.nan`` and ``.inf`` are
written as null, an integer that does not fit in 64 bits returns 500 as above,
and a 404 is answered by NiceGUI's HTML error page rather than JSON.  An app
with FastAPI's own JSON writer returns 500 for ``.nan`` and ``.inf`` and
writes such an integer.  No page calls these routes.
"""

import logging
import math
from typing import Any

from fastapi import APIRouter, HTTPException

from panther.webapp.services.config_service import ConfigService
from panther.webapp.services.topology_service import get_topology_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/topology", tags=["topology"])

_MAX_EXPANDED_SIZE = 200_000

# An integer of at most this many bits has at most 640 digits. Python always
# writes that many: its limit on the digits it writes cannot be set lower.
_MAX_WRITTEN_BITS = 2_126


def _number_length(number: int | float) -> int:
    """Return how many characters ``number``'s text has, as Python writes it.

    A sign, a point and an exponent count too.  The length of an integer of
    more than ``_MAX_WRITTEN_BITS`` bits is worked out from its bits, to
    within one, and the integer is not written: Python refuses to write one
    past its digit limit (4,300 by default), and without a limit it takes
    seconds for a very long one.
    """
    if isinstance(number, int) and number.bit_length() > _MAX_WRITTEN_BITS:
        return int(number.bit_length() * math.log10(2)) + 1
    return len(repr(number))


def _expanded_size_exceeds(config: dict, limit: int) -> bool:
    """Return True when ``config``'s size, aliases expanded, passes ``limit``.

    A YAML alias shares one object between places, and the routes' JSON
    writes it out at each place, so a small file can expand to an exponential
    size, or to an infinite one through a recursive alias.  The walk counts
    every place the JSON writes a key or a value: one for each, and one more
    for each character of a string or of bytes.  A number counts the
    characters of its text instead of one; a boolean, a null and a date
    count one.  Each value still waiting to be counted adds at least one, so
    the walk stops once the count and the values waiting together pass
    ``limit``; it never holds more than ``limit`` values plus one
    container's.
    """
    pending = [config]
    size = 0
    while pending:
        value = pending.pop()
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            size += _number_length(value)
        else:
            size += 1
        if isinstance(value, (str, bytes)):
            size += len(value)
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, (list, tuple, set)):
            pending.extend(value)
        if size + len(pending) > limit:
            return True
    return False


def _load_listed_config(filename: str) -> dict:
    """Load the config of that name in the ``experiment-config/base`` listing.

    The name is looked up in ``ConfigService.list_configs`` and its listed
    path is loaded, so only a listed file is served: ``load_config`` alone
    would resolve a bare name against the process's working directory.

    Args:
        filename: The bare file name of a listed config.

    Returns:
        The parsed config.

    Raises:
        HTTPException: 404 when the listing does not hold ``filename`` or its
            file is gone, 422 when the file does not load as a YAML mapping
            or its size passes ``_MAX_EXPANDED_SIZE`` once its aliases are
            expanded.  An error reading the file is not caught, so the route
            returns 500.
    """
    config_service = ConfigService()
    paths = {entry["name"]: entry["path"] for entry in config_service.list_configs()}
    if filename not in paths:
        raise HTTPException(status_code=404, detail="Config file not found")
    try:
        config = config_service.load_config(paths[filename])
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Config file not found") from exc
    except ValueError as exc:
        logger.warning("Listed config %r does not load: %s", filename, exc)
        raise HTTPException(
            status_code=422, detail="Config file does not load as a YAML mapping"
        ) from exc
    if _expanded_size_exceeds(config, _MAX_EXPANDED_SIZE):
        logger.warning(
            "Listed config %r expands past size %d", filename, _MAX_EXPANDED_SIZE
        )
        raise HTTPException(status_code=422, detail="Config file is too large")
    return config


# response_model=None: FastAPI would otherwise check and convert each answer
# against the return annotation.
@router.get("/configs", response_model=None)
async def list_config_files() -> dict[str, list[str]]:
    """List the config files in ``experiment-config/base``.

    Returns:
        dict[str, list[str]]: The bare file names, under ``"files"``.
    """
    return {"files": [entry["name"] for entry in ConfigService().list_configs()]}


@router.get("/config/{filename}", response_model=None)
async def get_config_graph(filename: str) -> dict[str, Any]:
    """Get the topology graph of a listed config file.

    Args:
        filename: Name of the config file to load

    Returns:
        dict[str, Any]: The ``parse_config_to_graph`` structure: one graph per test and
        the aggregated view.
    """
    return get_topology_service().parse_config_to_graph(_load_listed_config(filename))


@router.get("/config/{filename}/raw", response_model=None)
async def get_raw_config(filename: str) -> dict:
    """Get raw configuration data.

    Args:
        filename: Name of the config file to load

    Returns:
        Raw config dictionary
    """
    return _load_listed_config(filename)
