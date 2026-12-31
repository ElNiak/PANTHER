"""The number of replays set on the web form is the number a run makes.

The form's number input hands its value on as the browser sends it; what the
form saves must still load, up to the most replays a test may have.
"""

import pytest
import yaml
from nicegui import ui

from panther.config.core.models.experiment import ExperimentConfig
from panther.webapp.components.forms.test_list_editor import TestListEditor


@pytest.fixture
def client(render_client):
    with render_client("/replays-of-a-test") as rendered:
        yield rendered


def _iterations_input(client):
    """Return the form's input for the number of replays."""
    [found] = [
        element
        for element in client.layout.descendants()
        if isinstance(element, ui.number) and element.props.get("label") == "Iterations"
    ]
    return found


@pytest.mark.parametrize("typed", [2, 1000, 1000.0])
def test_the_number_typed_is_the_number_of_runs(client, typed):
    editor = TestListEditor()
    editor.set_value(
        [
            {
                "name": "Handshake",
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "server": {
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {
                            "name": "quic",
                            "version": "rfc9000",
                            "role": "server",
                        },
                    }
                },
            }
        ]
    )

    _iterations_input(client).set_value(typed)
    text = yaml.safe_dump({"tests": editor.get_value()})
    [test] = ExperimentConfig(**yaml.safe_load(text)).tests

    assert test.iterations == typed
    replays = test.replays()
    assert len(replays) == typed
    assert replays[-1].name == f"Handshake replay {int(typed)} of {int(typed)}"
    assert {replay.iterations for replay in replays} == {1}
