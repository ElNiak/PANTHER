"""An environment's early-termination request is sent as an environment error."""

from pathlib import Path
from unittest.mock import MagicMock

from panther.core.events.environment.events import EnvironmentErrorEvent
from panther.core.events.experiment.events import ExperimentEvent
from panther.core.observer.impl.experiment_observer import ExperimentObserver
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)


class RecordingEventManager:
    """Keeps every event the emitters send, in order."""

    def __init__(self):
        self.events = []

    def notify(self, event):
        self.events.append(event)

    def register_observer(self, observer, event_types=None):
        pass


def request_early_end(tmp_path: Path):
    """A real Docker Compose environment asks for the experiment to end early.

    Returns the environment and the events its request sent.
    """
    events = RecordingEventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=MagicMock(),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    events.events.clear()
    env.request_early_termination("svc died", {"service": "svc", "exit_code": 1})
    return env, events.events


def test_the_request_sends_one_environment_error_naming_the_environment(tmp_path):
    env, sent = request_early_end(tmp_path)

    assert len(sent) == 1
    event = sent[0]
    assert isinstance(event, EnvironmentErrorEvent)
    assert not isinstance(event, ExperimentEvent)
    assert event.entity_id == f"{env.env_type}_{env.env_sub_type}_{env.env_name}"
    assert event.environment_name == env.env_name
    assert event.error_type == "early_termination"
    assert event.error_message == "Experiment finished early: svc died"
    assert event.data["error_details"] == {"service": "svc", "exit_code": 1}


def test_the_experiment_observer_marks_the_run_finished_early(tmp_path):
    _, sent = request_early_end(tmp_path)
    observer = ExperimentObserver(
        name="early-end", track_timing=False, track_steps=False
    )

    observer.on_event(sent[0])

    assert observer.should_terminate_early() is True
    assert observer.get_experiment_status()["experiment_finished_early"] is True
