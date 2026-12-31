"""The shipped experiment configs publish no service's container port 5000.

Nothing in PANTHER listens on or reads a service's container port 5000, and on
macOS the host's port 5000 is often held by a system listener, so a shipped
config that published it failed at deploy there. The loading test needs no
Docker daemon: ConfigurationManager still opens a Docker client, and a missing
daemon is only logged.
"""

from pathlib import Path

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.config.core.models.service import read_port_mapping

REPO = Path(__file__).resolve().parents[3]
CONFIG_ROOT = REPO / "experiment-config"
EXECUTION_EXAMPLES = CONFIG_ROOT / "examples" / "execution_environment"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _port_rows():
    """Return one row per port mapping of a test's service in a shipped config.

    Each row is (file, test name, service, implementation name, mapping, host
    port, container port), read from the file as written, before any default.
    """
    rows = []
    for path in sorted(CONFIG_ROOT.rglob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            continue
        for test in data.get("tests") or []:
            for service_name, service in (test.get("services") or {}).items():
                implementation = (service.get("implementation") or {}).get("name")
                for mapping in service.get("ports") or []:
                    host, container, _ = read_port_mapping(str(mapping))
                    rows.append(
                        (
                            str(path.relative_to(REPO)),
                            test.get("name"),
                            service_name,
                            implementation,
                            mapping,
                            host,
                            container,
                        )
                    )
    return rows


def test_no_shipped_config_publishes_a_services_container_port_5000():
    rows = _port_rows()

    # The scan reads the shipped configs' port lists at all.
    assert rows
    assert [row for row in rows if row[6] == 5000] == []


def test_a_client_whose_only_mapping_was_port_5000_loads_with_no_ports():
    # Without a ports list, the loader's default for a QUIC client publishes
    # nothing, so these clients publish no host port at all.
    _, gdb = ConfigurationManager().load_full_config(
        str(EXECUTION_EXAMPLES / "gdb.yaml")
    )
    _, iterations = ConfigurationManager().load_full_config(
        str(EXECUTION_EXAMPLES / "iterations.yaml")
    )
    [gdb_test] = gdb.tests
    [iterations_test] = iterations.tests

    assert gdb_test.services["ivy_client"].ports == []
    assert iterations_test.services["picoquic_client"].ports == []
