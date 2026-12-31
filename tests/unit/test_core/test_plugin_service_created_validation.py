"""The plugin emitter refuses a service-created event that lacks an identifier."""

import pytest

from panther.core.events.plugin.emitter import PluginEventEmitter
from panther.core.events.plugin.events import PluginServiceCreatedEvent


class RecordingEventManager:
    """Stands in for the EventManager and keeps every event it is given."""

    def __init__(self):
        self.events = []

    def notify(self, event):
        self.events.append(event)


def created_kwargs(**overrides):
    kwargs = {
        "plugin_id": "service:picoquic",
        "plugin_name": "picoquic",
        "plugin_type": "iut",
        "service_id": "picoquic",
        "service_name": "picoquic",
        "service_type": "iut",
        "service_config": {"protocol": "quic"},
    }
    kwargs.update(overrides)
    return kwargs


def test_a_complete_call_emits_one_service_created_event():
    manager = RecordingEventManager()

    PluginEventEmitter(manager).emit_plugin_service_created(**created_kwargs())

    assert len(manager.events) == 1
    event = manager.events[0]
    assert isinstance(event, PluginServiceCreatedEvent)
    assert event.service_id == "picoquic"
    assert event.service_name == "picoquic"


@pytest.mark.parametrize("missing", ["plugin_id", "service_id", "service_name"])
def test_a_missing_identifier_raises_and_emits_nothing(missing):
    manager = RecordingEventManager()
    emitter = PluginEventEmitter(manager)

    with pytest.raises(ValueError, match=missing):
        emitter.emit_plugin_service_created(**created_kwargs(**{missing: None}))

    assert manager.events == []
