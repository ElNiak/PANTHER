"""The /api/topology routes serve the configs in experiment-config/base.

``/api/topology/configs`` lists the base directory's file names, as
``ConfigService.list_configs`` does.  ``/config/{filename}/raw`` returns a
listed config as ``ConfigService.load_config`` parses it, and
``/config/{filename}`` returns its graph from
``TopologyService.parse_config_to_graph``.  A name the listing does not hold
returns 404 on both without being loaded, a listed file that is gone returns
404, and a listed file that does not load as a YAML mapping, or grows too
large once its aliases are expanded, returns 422 with a fixed detail
that names no path.  A malformed mapping fails only the graph route, and a
file that cannot be read returns 500.  Every expected value is read from the
services, so a change to the graph's content does not break these tests.
"""

import datetime
import json
import logging
import sys
import tracemalloc

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from panther.webapp.api import topology_api
from panther.webapp.services.config_service import ConfigService
from panther.webapp.services.topology_service import TopologyService

MINIMAL = "experiment_config_example_minimal.yaml"


class _PluginServiceStub:
    """Plugin lookups without a plugin discovery."""

    def list_plugins(self):
        return [{"name": "stub"}]

    def get_plugin_detail(self, name):
        return None


@pytest.fixture
def topology_service(monkeypatch):
    service = TopologyService(plugin_service=_PluginServiceStub())
    monkeypatch.setattr(topology_api, "get_topology_service", lambda: service)
    return service


@pytest.fixture
def client(topology_service):
    app = FastAPI()
    app.include_router(topology_api.router)
    return TestClient(app, raise_server_exceptions=False)


def _listed_path(name):
    return {e["name"]: e["path"] for e in ConfigService().list_configs()}[name]


def _serve_listed(monkeypatch, load_config):
    """List only ``listed.yaml`` and load every path with ``load_config``."""

    def list_configs(self, directory=None):
        return [{"name": "listed.yaml", "path": "/nowhere/listed.yaml"}]

    monkeypatch.setattr(ConfigService, "list_configs", list_configs)
    monkeypatch.setattr(ConfigService, "load_config", load_config)


def test_configs_lists_the_base_file_names(client):
    response = client.get("/api/topology/configs")

    assert response.status_code == 200
    names = [e["name"] for e in ConfigService().list_configs()]
    assert response.json() == {"files": names}
    assert MINIMAL in names


def test_raw_returns_the_loaded_config(client):
    response = client.get(f"/api/topology/config/{MINIMAL}/raw")

    assert response.status_code == 200
    assert response.json() == ConfigService().load_config(_listed_path(MINIMAL))


def test_graph_returns_the_configs_topology(client, topology_service):
    response = client.get(f"/api/topology/config/{MINIMAL}")

    assert response.status_code == 200
    config = ConfigService().load_config(_listed_path(MINIMAL))
    expected = json.loads(json.dumps(topology_service.parse_config_to_graph(config)))
    assert response.json() == expected


@pytest.mark.parametrize(
    "route",
    [
        "/api/topology/config/not_listed.yaml",
        "/api/topology/config/not_listed.yaml/raw",
    ],
)
def test_an_unlisted_name_is_not_found(client, monkeypatch, route):
    loaded = []

    def load_config(self, path):
        loaded.append(path)
        return {"tests": []}

    _serve_listed(monkeypatch, load_config)

    assert client.get(route).status_code == 404
    assert loaded == []


@pytest.mark.parametrize(
    ("error", "status", "detail"),
    [
        (
            ValueError("Config must be a YAML mapping"),
            422,
            "Config file does not load as a YAML mapping",
        ),
        (
            ValueError("Path must be within the root directory (/nowhere)"),
            422,
            "Config file does not load as a YAML mapping",
        ),
        (
            FileNotFoundError("Config file not found: /nowhere/listed.yaml"),
            404,
            "Config file not found",
        ),
    ],
)
@pytest.mark.parametrize(
    "route",
    ["/api/topology/config/listed.yaml", "/api/topology/config/listed.yaml/raw"],
)
def test_a_listed_config_that_does_not_load_is_refused(
    client, monkeypatch, route, error, status, detail
):
    def load_config(self, path):
        raise error

    _serve_listed(monkeypatch, load_config)

    response = client.get(route)

    assert response.status_code == status
    assert response.json()["detail"] == detail
    assert "/nowhere" not in response.text


@pytest.mark.parametrize(
    "route",
    ["/api/topology/config/listed.yaml", "/api/topology/config/listed.yaml/raw"],
)
def test_a_listed_config_that_cannot_be_read_is_a_server_error(
    client, monkeypatch, route
):
    def load_config(self, path):
        raise PermissionError("Permission denied: '/nowhere/listed.yaml'")

    _serve_listed(monkeypatch, load_config)

    response = client.get(route)

    assert response.status_code == 500
    assert "/nowhere" not in response.text


@pytest.fixture
def api_log(caplog):
    """Capture the module's own WARNING records, whatever its propagation."""
    logger = logging.getLogger(topology_api.__name__)
    logger.addHandler(caplog.handler)
    caplog.set_level(logging.WARNING, logger=topology_api.__name__)
    yield caplog
    logger.removeHandler(caplog.handler)


def test_a_refused_config_is_logged_with_its_reason(client, monkeypatch, api_log):
    def load_config(self, path):
        raise ValueError("Invalid YAML: expected a node")

    _serve_listed(monkeypatch, load_config)

    response = client.get("/api/topology/config/listed.yaml/raw")

    assert response.status_code == 422
    messages = [
        r.getMessage() for r in api_log.records if r.name == topology_api.__name__
    ]
    assert any(
        "listed.yaml" in m and "Invalid YAML: expected a node" in m for m in messages
    )


def test_a_malformed_mapping_fails_the_graph_route_only(client, monkeypatch):
    def load_config(self, path):
        return {"tests": None}

    _serve_listed(monkeypatch, load_config)

    assert client.get("/api/topology/config/listed.yaml").status_code == 500
    raw = client.get("/api/topology/config/listed.yaml/raw")
    assert raw.status_code == 200
    assert raw.json() == {"tests": None}


def _too_large(shape):
    """Return a value whose expanded size passes the size budget.

    Most shapes pass it only once their sharing is expanded; ``set_of_strings``
    and ``huge_integer`` (240,824 digits) are too large as written, and
    ``recursive`` holds itself.
    """
    if shape == "aliased":
        value = ["x", "x"]
        for _ in range(17):
            value = [value, value]
        return value
    if shape == "long_strings":
        return ["y" * 5000] * 64
    if shape == "long_keys":
        return [{"k" * 5000: 1}] * 64
    if shape == "long_bytes":
        return [b"y" * 5000] * 64
    if shape == "set_of_strings":
        return {"y" * 5000 + str(i) for i in range(64)}
    if shape == "pairs":
        # yaml.safe_load builds a list of tuples for !!omap and !!pairs.
        return [("k", "y" * 5000)] * 64
    if shape == "long_integer_keys":
        return [{10**3999: 1}] * 64
    if shape == "floats":
        return [0.12345678901234567] * 20_000
    if shape == "huge_integer":
        return 1 << 800_000
    value = [1]
    value.append(value)
    return value


@pytest.mark.parametrize(
    "shape",
    [
        "aliased",
        "long_strings",
        "long_keys",
        "long_bytes",
        "set_of_strings",
        "pairs",
        "long_integer_keys",
        "floats",
        "huge_integer",
        "recursive",
    ],
)
@pytest.mark.parametrize(
    "route",
    ["/api/topology/config/listed.yaml", "/api/topology/config/listed.yaml/raw"],
)
def test_a_config_too_large_once_expanded_is_refused(
    client, monkeypatch, api_log, route, shape
):
    value = _too_large(shape)

    def load_config(self, path):
        return {"tests": [], "a": value}

    _serve_listed(monkeypatch, load_config)

    response = client.get(route)

    assert response.status_code == 422
    assert response.json()["detail"] == "Config file is too large"
    messages = [
        r.getMessage()
        for r in api_log.records
        if r.name == topology_api.__name__ and r.levelno == logging.WARNING
    ]
    assert any("listed.yaml" in m and "expands past size" in m for m in messages)


@pytest.mark.parametrize(
    ("length", "status"),
    [(199_989, 200), (199_990, 422)],
    ids=["size-200000-served", "size-200001-refused"],
)
@pytest.mark.parametrize(
    "route",
    ["/api/topology/config/listed.yaml", "/api/topology/config/listed.yaml/raw"],
)
def test_the_size_budget_is_200000(client, monkeypatch, route, length, status):
    """A config of size 200,000 is served and one of 200,001 is refused.

    ``{"tests": [], "a": <string of n characters>}`` counts 11 + n: one for
    the mapping, each key and each value, and one more for each character of
    a key or a string value.
    """

    def load_config(self, path):
        return {"tests": [], "a": "y" * length}

    _serve_listed(monkeypatch, load_config)

    assert client.get(route).status_code == status


@pytest.mark.parametrize(
    ("last", "status"),
    [(1, 200), (12, 422)],
    ids=["size-200000-served", "size-200001-refused"],
)
@pytest.mark.parametrize(
    "route",
    ["/api/topology/config/listed.yaml", "/api/topology/config/listed.yaml/raw"],
)
def test_a_number_counts_the_length_of_its_text(
    client, monkeypatch, route, last, status
):
    """A number counts its characters, sign and point included, and no more.

    ``{"tests": [], "a": [...]}`` counts 11 without the list's items, and
    49,997 times ``-1.5`` counts 199,988, so the last item decides.
    """

    def load_config(self, path):
        return {"tests": [], "a": [-1.5] * 49_997 + [last]}

    _serve_listed(monkeypatch, load_config)

    assert client.get(route).status_code == status


def test_a_boolean_a_null_and_a_date_count_one(client, monkeypatch):
    """199,989 of them beside the 11 of the rest count 200,000: served."""

    def load_config(self, path):
        values = [True, None, datetime.date(2026, 1, 2)]
        return {"tests": [], "a": values * 66_663}

    _serve_listed(monkeypatch, load_config)

    assert client.get("/api/topology/config/listed.yaml").status_code == 200


@pytest.mark.parametrize(
    "route",
    ["/api/topology/config/listed.yaml", "/api/topology/config/listed.yaml/raw"],
)
def test_a_small_file_that_repeats_a_long_number_is_refused(client, monkeypatch, route):
    """A 4,000-digit integer under six doubling alias levels passes the budget."""
    lines = ["tests: []", "a0: &a0 " + "1" * 4000]
    lines += [f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]" for i in range(1, 7)]
    text = "\n".join(lines)
    assert len(text) < 5000

    def load_config(self, path):
        return yaml.safe_load(text)

    _serve_listed(monkeypatch, load_config)

    response = client.get(route)

    assert response.status_code == 422
    assert response.json()["detail"] == "Config file is too large"


def test_an_integer_python_does_not_write_is_counted_without_an_error(
    client, monkeypatch
):
    """The graph of a config that holds a 4,816-digit integer is still served.

    Python refuses to write an integer of more than 4,300 digits in decimal,
    but YAML loads a longer one from its hexadecimal form.
    """

    def load_config(self, path):
        return yaml.safe_load("tests: []\na: 0x1" + "0" * 3999)

    _serve_listed(monkeypatch, load_config)

    assert client.get("/api/topology/config/listed.yaml").status_code == 200


@pytest.mark.parametrize(
    ("length", "status"),
    [(195_171, 200), (195_174, 422)],
    ids=["size-199999-served", "size-200002-refused"],
)
def test_an_integer_python_does_not_write_counts_its_digits_to_within_one(
    client, monkeypatch, length, status
):
    """A 4,816-digit integer beside a string of n characters counts 4,828 + n.

    The integer's length is worked out to within one, so the two sizes leave
    room for one character on each side of the limit.
    """

    def load_config(self, path):
        return {"tests": [], "a": [1 << 15_996, "y" * length]}

    _serve_listed(monkeypatch, load_config)

    assert client.get("/api/topology/config/listed.yaml").status_code == status


@pytest.fixture
def set_digit_limit():
    """Set Python's limit on the digits it writes; give the old one back."""
    if not hasattr(sys, "set_int_max_str_digits"):
        pytest.skip("this Python has no limit on the digits it writes")
    before = sys.get_int_max_str_digits()
    yield sys.set_int_max_str_digits
    sys.set_int_max_str_digits(before)


@pytest.mark.parametrize("limit", [0, 640, 4300])
def test_a_long_integer_counts_the_same_under_every_digit_limit(
    client, monkeypatch, set_digit_limit, limit
):
    """A long integer's length comes from its bits, also with the limit off (0).

    The integer has 6,021 digits and its bits give 6,022, so the config counts
    200,001; it would count 200,000 if the integer were written out.
    """

    def load_config(self, path):
        return {"tests": [], "a": [1 << 20_001, "y" * 193_967]}

    _serve_listed(monkeypatch, load_config)
    set_digit_limit(limit)

    assert client.get("/api/topology/config/listed.yaml").status_code == 422


@pytest.mark.parametrize(
    ("digits", "limit"), [(1001, 640), (4301, 4300)], ids=["lowest", "default"]
)
def test_an_integer_just_past_a_digit_limit_is_counted_without_an_error(
    client, monkeypatch, set_digit_limit, digits, limit
):
    def load_config(self, path):
        return {"tests": [], "a": 10 ** (digits - 1)}

    _serve_listed(monkeypatch, load_config)
    set_digit_limit(limit)

    assert client.get("/api/topology/config/listed.yaml").status_code == 200


@pytest.mark.parametrize(
    ("last", "status"),
    [(float("inf"), 200), (float("-inf"), 422)],
    ids=["size-200000-served", "size-200001-refused"],
)
def test_infinity_and_nan_count_the_length_of_their_text(
    client, monkeypatch, last, status
):
    """``inf`` and ``nan`` count three and ``-inf`` counts four.

    The three together count ten, so the list without its last item counts
    199,986, beside the 11 of the rest.
    """

    def load_config(self, path):
        inf, nan = float("inf"), float("nan")
        return {"tests": [], "a": [inf, -inf, nan] * 19_998 + [nan, nan, last]}

    _serve_listed(monkeypatch, load_config)

    assert client.get("/api/topology/config/listed.yaml").status_code == status


def test_every_listed_config_is_served_on_both_routes(client):
    names = [e["name"] for e in ConfigService().list_configs()]
    assert MINIMAL in names

    refused = []
    for name in names:
        for route in (
            f"/api/topology/config/{name}",
            f"/api/topology/config/{name}/raw",
        ):
            status = client.get(route).status_code
            if status != 200:
                refused.append((name, route, status))

    assert refused == []


#: The most the refusal below may allocate. The walk keeps at most the budget's
#: values plus one list's waiting, and 200,000 references take about 1.6 MB; a
#: walk that kept twice as many would exceed this bound.
MEMORY_BOUND = 3_000_000


def test_a_wide_recursive_alias_is_refused_without_growing_memory(client, monkeypatch):
    """Refusing a list that holds itself many times allocates little.

    The size walk stops once its count and the values still waiting pass the
    budget, so the stack it keeps stays near the budget whatever the width.
    The memory is measured from what is traced just before the request, and a
    tracer that was already running is left running.
    """
    wide = []
    wide.extend([wide] * 50)

    def load_config(self, path):
        return {"tests": [], "a": wide}

    _serve_listed(monkeypatch, load_config)

    started_here = not tracemalloc.is_tracing()
    if started_here:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        before, _ = tracemalloc.get_traced_memory()
        response = client.get("/api/topology/config/listed.yaml/raw")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        if started_here:
            tracemalloc.stop()

    assert response.status_code == 422
    assert peak - before < MEMORY_BOUND, f"grew {peak - before} bytes"
