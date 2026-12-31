"""A later test's events survive the event manager's content cache.

The event manager drops an event whose content signature (type, entity id and
data) it has seen before. ``run_tests`` clears that cache after each test, so
within one experiment a later test whose event repeats an earlier test's id
and data is still delivered. Two stand-in test cases run through the real
``run_tests`` of a real ``ExperimentManager``, and each sends one identical
``ServiceStoppedEvent``.
"""

from types import SimpleNamespace

from panther.core.events.service.events import ServiceStoppedEvent


class _StoppedEvents:
    """Record every ServiceStoppedEvent the event manager delivers."""

    def __init__(self):
        self.seen = []

    def on_event(self, event):
        if isinstance(event, ServiceStoppedEvent):
            self.seen.append(event)


class _StoppingCase:
    """A test case whose run sends the same stopped event as every other."""

    def __init__(self, name, test_dir, event_manager):
        self.test_config = SimpleNamespace(name=name)
        self.test_experiment_dir = test_dir
        self.event_manager = event_manager

    def run(self):
        self.event_manager.notify(
            ServiceStoppedEvent(
                service_id="server", service_name="server", reason="teardown"
            )
        )
        return True


def test_the_second_test_s_identical_stopped_event_is_delivered(
    real_experiment_manager, tmp_path
):
    """Both tests' stopped events reach an observer."""
    manager = real_experiment_manager
    manager.dry_run = False
    recorder = _StoppedEvents()
    manager.event_manager.register_observer(recorder)
    manager.test_cases = [
        _StoppingCase("first_test", tmp_path / "first", manager.event_manager),
        _StoppingCase("second_test", tmp_path / "second", manager.event_manager),
    ]

    assert manager.run_tests() is True

    assert len(recorder.seen) == 2
    assert recorder.seen[0].content_signature == recorder.seen[1].content_signature
