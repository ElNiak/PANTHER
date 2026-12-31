"""An event's id is the UUID5 of its content, and follows its data."""

from panther.core.events.base.event_base import (
    BaseEvent,
    EventType,
    create_content_based_uuid,
    create_event_signature,
)


def test_an_event_id_is_derived_from_its_content_and_follows_add_data():
    first = BaseEvent("started", EventType.TEST, "t1", {"k": "v"})
    second = BaseEvent("started", EventType.TEST, "t1", {"k": "v"})

    signature = create_event_signature("started", "test", "t1", {"k": "v"})
    assert first.content_signature == signature
    assert first.id == create_content_based_uuid(signature)
    assert second.id == first.id

    first.add_data("extra", 42)
    rebuilt = BaseEvent("started", EventType.TEST, "t1", {"k": "v", "extra": 42})
    assert first.id != second.id
    assert first.id == rebuilt.id
    assert first.content_signature == rebuilt.content_signature
