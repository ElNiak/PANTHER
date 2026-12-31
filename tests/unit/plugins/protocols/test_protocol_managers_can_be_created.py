"""A protocol manager can be created, and an event sent to it does nothing.

``IProtocolManager`` passes an event on to the next base class, and ``IPlugin``
does nothing with it. So a protocol without events of its own needs no method
for them, and one with a further plugin base that has the method keeps getting
its events. PANTHER's own managers take their configuration from their
registration, and their logger is the inherited one, named after their module
and class.
"""

import importlib
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from panther.core.events.service.events import ServiceStartedEvent
from panther.core.utils.feature_registry import feature_registry
from panther.plugins import protocols
from panther.plugins.plugin_interface import IPlugin
from panther.plugins.protocols.protocol_interface import IProtocolManager

REPO_ROOT = Path(protocols.__file__).resolve().parents[3]
CLIENT_SERVER = "panther.plugins.protocols.client_server"

#: (module, class, the feature whose level its logger takes)
MANAGERS = [
    (f"{CLIENT_SERVER}.bgp.bgp", "BGPProtocol", "protocol_communication"),
    (f"{CLIENT_SERVER}.minip.minip", "MiniPProtocol", "protocol_communication"),
    (f"{CLIENT_SERVER}.quic.quic", "QUICProtocol", "quic_services"),
]

#: Prints the names of the loggers there are once the BGP module is imported.
LOGGERS_AFTER_THE_IMPORT = f"""
import json, logging
import {CLIENT_SERVER}.bgp.bgp
print(json.dumps(sorted(logging.Logger.manager.loggerDict)))
"""


class ProtocolWithoutEvents(IProtocolManager):
    """A protocol plugin that defines no method for events."""

    def load_config(self):
        """Return the configuration, so that no file is read."""
        return {"port": 4443}


class KeepsEvents(IPlugin):
    """A plugin base that keeps the events it is sent."""

    def handle_event(self, event):
        """Keep the event."""
        self.seen = event


class ProtocolWithAnEventBase(ProtocolWithoutEvents, KeepsEvents):
    """A protocol plugin that names the plugin base after the interface."""


def _an_event():
    return ServiceStartedEvent(service_id="a_service", service_name="a_service")


@pytest.mark.parametrize(
    ("module", "class_name", "feature"), MANAGERS, ids=[name for _, name, _ in MANAGERS]
)
def test_a_protocol_manager_is_created_without_arguments(module, class_name, feature):
    """It gives its registered defaults, ignores an event and has a logger."""
    manager_class = getattr(importlib.import_module(module), class_name)

    manager = manager_class()

    defaults = manager_class.get_protocol_metadata()["default_config"]
    assert manager.load_config() == defaults
    assert manager.handle_event(_an_event()) is None
    assert manager.logger.name == f"{module}.{class_name}"
    assert feature_registry.detect_feature(manager.logger.name) == feature


def test_the_packages_example_runs():
    """The example in the package's docstring runs as it is written."""
    example = protocols.__doc__.split("```python\n")[1].split("```")[0]
    names = {}

    exec(textwrap.dedent(example), names)

    assert names["config"]["alpn_protocols"] == ["h3", "hq-interop"]
    assert names["port"] == 4443


def test_a_protocol_plugin_needs_no_method_for_events():
    """A plugin that defines none is created and ignores an event."""
    plugin = ProtocolWithoutEvents("my_protocol")

    assert plugin.service_config_to_test == {"port": 4443}
    assert plugin.handle_event(_an_event()) is None


def test_a_plugin_base_named_after_the_interface_gets_the_event():
    """The interface's own method does not stop the event."""
    plugin = ProtocolWithAnEventBase("my_protocol")
    event = _an_event()

    plugin.handle_event(event)

    assert plugin.seen is event


def test_the_bgp_module_makes_no_logger_of_its_own():
    """A fresh interpreter that imports the module has no logger named after it."""
    result = subprocess.run(
        [sys.executable, "-c", LOGGERS_AFTER_THE_IMPORT],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    loggers = json.loads(result.stdout.splitlines()[-1])

    # The registration's own logger shows that the module was imported
    assert "PluginDecorator" in loggers
    assert [name for name in loggers if name.startswith(CLIENT_SERVER)] == []
