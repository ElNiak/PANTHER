"""The Experiments page follows a run again once its tab's connection is back.

NiceGUI keeps a page's client for a while after its connection is lost, and the
same tab can come back to it.  The page keeps its callbacks for that long, so
the tab gets what it missed when it returns: the run's log lines, its status
and its events, and the end of a run that ended meanwhile.  The layout around
every page keeps its toasts and its activity feed likewise.  The callbacks go
once NiceGUI deletes the client.  The run's events still reach every other page
when that client is the one that started the run.

Each page here is a real NiceGUI client with its real outbox, timers and
connection handlers; only the web server and its socket are left out.  A tab
connects through the function that answers a browser's handshake message, as the
simulated user of NiceGUI's own test tools does.  That function, ``_on_handshake``,
is internal to NiceGUI, so a later release may name it otherwise.  A list takes what
NiceGUI would send to the browser.  The run is the service's own on a real thread,
parked at its config load until the test lets it go.
"""

import asyncio
import json
import threading
import time

import pytest
from nicegui import Client, app, core, ui
from nicegui.app.app import State
from nicegui.nicegui import _on_handshake
from nicegui.page import page
from starlette.requests import Request

import panther.config  # noqa: F401 (a test patches a name in it)
from panther.core.events.experiment.events import ExperimentFailedEvent
from panther.core.events.step.events import StepExecutionStartedEvent
from panther.webapp.components import layout
from panther.webapp.pages import experiments
from panther.webapp.services.experiment_service import ExperimentService

#: The longest any wait here lasts, and a reconnect timeout no test reaches.
WAIT_S = 60.0

#: The title above the Experiments page's event feed.
TITLE = "Live Events"


async def _until(condition):
    """Wait until ``condition()`` is true, without blocking the event loop."""
    deadline = time.monotonic() + WAIT_S
    while not condition():
        assert time.monotonic() < deadline, "waited too long"
        await asyncio.sleep(0.02)


class _Tab:
    """A browser tab on the Experiments page, whose connection a test cuts."""

    def __init__(self, sent):
        """Render the page into a new client, which :meth:`connect` connects.

        Args:
            sent: The list of (client id, message type, JSON text) that
                NiceGUI sends.
        """
        self._sent = sent
        self._connections = 0
        self._next_message = None
        request = Request({"type": "http", "path": "/experiments", "headers": []})
        self.client = Client(
            page("/experiments", reconnect_timeout=WAIT_S), request=request
        )
        with self.client:
            layout.create_layout("Experiments")
            experiments.content()

    @property
    def _socket(self):
        # NiceGUI knows by the start of the name that no real socket is there
        return f"test-{self.client.id}-{self._connections}"

    async def connect(self):
        """Connect the page, or connect it again after its connection was lost."""
        self._connections += 1
        message = {
            "client_id": self.client.id,
            "tab_id": f"tab {self.client.id}",
            "document_id": "document",
        }
        if self._next_message is not None:
            message["next_message_id"] = self._next_message
        assert await _on_handshake(self._socket, message)

    def lose_connection(self, *, reconnect_timeout=WAIT_S):
        """Cut the connection, as a network blip or a closed tab does.

        Args:
            reconnect_timeout: How long NiceGUI then keeps the client, in
                seconds.
        """
        self.client.page.reconnect_timeout = reconnect_timeout
        self._next_message = self.client.outbox.next_message_id
        self.client.handle_disconnect(self._socket)

    def click(self, label):
        """Click the button with this label."""
        [button] = [e for e in self._elements() if getattr(e, "text", "") == label]
        for listener in list(button._event_listeners.values()):
            if listener.type == "click":
                self.client.handle_event(
                    {"id": button.id, "listener_id": listener.id, "args": []}
                )

    def received(self, text):
        """Return whether NiceGUI sent the tab a message that holds ``text``."""
        return any(
            client_id == self.client.id and text in data
            for client_id, _, data in list(self._sent)
        )

    def shows(self, text):
        """Return whether a visible element of the page holds ``text``."""
        return any(
            text in str(getattr(element, "text", "")) and element.visible
            for element in self._elements()
        )

    def bar_label(self):
        """Return the text beside the progress bar."""
        [bar] = [e for e in self._elements() if isinstance(e, ui.linear_progress)]
        return bar.parent_slot.children[0].text

    def feed(self):
        """Return the types of the events that the Live Events table lists."""
        [title] = [e for e in self._elements() if getattr(e, "text", "") == TITLE]
        siblings = title.parent_slot.children
        column = siblings[siblings.index(title) + 1]
        return [
            row["event_type"]
            for table in column.descendants()
            if isinstance(table, ui.table)
            for row in table.rows
        ]

    def toasts(self):
        """Return the toasts NiceGUI sent the tab, as JSON text."""
        return [
            data
            for client_id, kind, data in list(self._sent)
            if client_id == self.client.id and kind == "notify"
        ]

    def _elements(self):
        return list(self.client.elements.values())


@pytest.fixture
def in_the_web_app(monkeypatch):
    """Return a function that runs a scenario as if the web app were started.

    The scenario is called with the service, the event that lets its run go,
    and a function that opens a tab.
    """
    sent = []

    async def emit(event, data=None, *args, room=None, **kwargs):
        sent.append((room, event, json.dumps(data, default=str)))

    release = threading.Event()

    def load_experiment(*args, **kwargs):
        release.wait(WAIT_S)
        raise OSError("the config is gone")

    async def main(scenario):
        monkeypatch.setattr(core, "loop", asyncio.get_running_loop())
        service = ExperimentService()
        service._config_path = "some/config.yaml"
        # No test here reads the observer's state from the app's storage file
        monkeypatch.setattr(service, "_save_observer_state", lambda: None)
        monkeypatch.setattr(experiments, "get_experiment_service", lambda: service)
        monkeypatch.setattr(layout, "get_experiment_service", lambda: service)
        tabs = []

        async def open_tab():
            tabs.append(_Tab(sent))
            await tabs[-1].connect()
            return tabs[-1]

        try:
            await scenario(service, release, open_tab)
            release.set()
            await _until(lambda: not service.is_running)
        finally:
            release.set()
            for tab in tabs:
                if tab.client.id in Client.instances:
                    tab.client.delete()

    monkeypatch.setattr(app, "_state", State.STARTED)
    monkeypatch.setattr(app.config, "message_history_length", 1000, raising=False)
    monkeypatch.setattr(core.sio, "emit", emit)
    monkeypatch.setattr("panther.config.load_experiment", load_experiment)
    return lambda scenario: asyncio.run(main(scenario))


async def _start_run(service, tab):
    """Click Run in ``tab`` and wait until the tab shows the run."""
    tab.click("Run Experiment")
    await _until(lambda: service.status == "Loading config...")
    await _until(lambda: tab.received("Starting experiment with config"))


def test_a_tab_that_comes_back_during_a_run_follows_it_again(in_the_web_app):
    """Its bar and feed show the next step, its log and status the run's end."""

    async def scenario(service, release, open_tab):
        tab = await open_tab()
        await _start_run(service, tab)

        tab.lose_connection()
        await asyncio.sleep(0)
        await tab.connect()
        service.web_observer.on_event(StepExecutionStartedEvent("s1", "after the blip"))

        await _until(lambda: tab.received("after the blip"))
        await _until(lambda: tab.bar_label() == "after the blip")
        await _until(lambda: tab.feed() == ["step.execution_started"])
        release.set()
        await _until(lambda: tab.received("ERROR: the config is gone"))

    in_the_web_app(scenario)


def test_a_run_that_ends_while_a_tab_is_away_shows_as_ended_on_its_return(
    in_the_web_app,
):
    """The tab gets the log line and the status it missed, and Run is back."""

    async def scenario(service, release, open_tab):
        tab = await open_tab()
        await _start_run(service, tab)
        assert tab.shows("Stop")

        tab.lose_connection()
        release.set()
        await _until(lambda: not service.is_running)
        assert not tab.received("the config is gone")
        await tab.connect()

        await _until(lambda: tab.received("ERROR: the config is gone"))
        await _until(lambda: tab.shows("Status: Error: the config is gone"))
        await _until(lambda: tab.shows("Run Experiment"))
        assert not tab.shows("Stop")

    in_the_web_app(scenario)


def test_a_tab_that_comes_back_gets_its_toasts_and_activity(in_the_web_app):
    """Those of a critical event it missed, and those of the next one."""

    async def scenario(service, release, open_tab):
        tab = await open_tab()

        tab.lose_connection()
        service.web_observer.on_event(ExperimentFailedEvent("missed", "boom"))
        assert tab.toasts() == []
        await tab.connect()
        await _until(lambda: len(tab.toasts()) == 1)
        service.web_observer.on_event(ExperimentFailedEvent("after the blip", "boom"))
        await _until(lambda: len(tab.toasts()) == 2)

        for toast, name in zip(tab.toasts(), ("missed", "after the blip")):
            assert name in toast
            assert tab.shows(f"{name} @ ")

    in_the_web_app(scenario)


def test_a_tab_that_stays_away_is_dropped_with_its_callbacks(in_the_web_app):
    """Only the tab that is still there is called once NiceGUI deletes the other."""

    async def scenario(service, release, open_tab):
        tab, other = await open_tab(), await open_tab()
        assert len(service._log_callbacks) == len(service._status_callbacks) == 2
        subscriptions = len(service.web_observer._subscriptions)

        tab.lose_connection(reconnect_timeout=0)
        await _until(lambda: tab.client.id not in Client.instances)

        assert len(service._log_callbacks) == len(service._status_callbacks) == 1
        assert len(service.web_observer._subscriptions) == subscriptions / 2
        await _start_run(service, other)
        assert len(service.web_observer._subscriptions) == subscriptions / 2

    in_the_web_app(scenario)


@pytest.mark.parametrize("opened", ("before the loss", "after the loss"))
def test_a_page_follows_a_run_whose_own_tab_is_gone(in_the_web_app, opened):
    """Another tab, or the same one loaded anew, shows a step while the run lasts."""

    async def scenario(service, release, open_tab):
        tab = await open_tab()
        other = await open_tab() if opened == "before the loss" else None
        await _start_run(service, tab)

        tab.lose_connection(reconnect_timeout=0)
        await _until(lambda: tab.client.id not in Client.instances)
        other = other or await open_tab()
        service.web_observer.on_event(StepExecutionStartedEvent("s1", "the next step"))

        await _until(lambda: other.bar_label() == "the next step")
        await _until(lambda: other.feed() == ["step.execution_started"])
        assert service.is_running
        assert other.shows("Stop")

    in_the_web_app(scenario)
