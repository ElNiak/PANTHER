"""A stop asked for from outside ends a run after the test that is at work.

The Experiments page's Stop cannot interrupt a test, so the experiment manager
asks a function that its caller hands in, once before each test or replay. When
it says stop, no further test starts, and the run ends as after a Ctrl-C: the
tests that did not run are reported in the same way. While the test at work goes
on, the page's status line says that the run stops after it. ``panther run``
hands in no function.

The web runs here go through the real service, on a thread of its own, with a
real experiment manager and real test cases; only what needs Docker is stood in
for. The page's own code runs on a stand-in for NiceGUI's ``ui``.
"""

import asyncio
import contextlib
import importlib
import json
import logging
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from panther.config.core.models.experiment import ExperimentConfig
from panther.core.exceptions.experiment_exceptions import TestExecutionError
from panther.core.exceptions.fast_fail import ResourceExhaustionException
from panther.core.test_cases.analysis.output_analyzer import OutputAnalyzer
from panther.core.test_cases.test_case_impl import TestCase
from panther.webapp.services.experiment_service import ExperimentService

NEEDS_DOCKER = (
    "setup_services",
    "prepare_services",
    "setup_environment",
    "deploy_services",
    "execute_steps",
    "validate_assertions",
    "teardown_environment",
)

RUNNING = "Status: Running tests..."
WAITING = "Status: Running tests... (stop requested: the run stops after this test)"

#: The longest that anything here waits for another thread
WAIT_S = 20.0


def _test(name, iterations=1):
    """Return the settings of a test with a server and a client."""

    def service(role, **protocol):
        return {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {
                "name": "quic",
                "version": "rfc9000",
                "role": role,
                **protocol,
            },
        }

    return {
        "name": name,
        "iterations": iterations,
        "network_environment": {"type": "docker_compose"},
        "services": {
            "server": service("server"),
            "client": service("client", target="server"),
        },
    }


THREE = (_test("first"), _test("second"), _test("third"))


class _Moments:
    """The moments of a run, each with the folder of its test, and acts at them."""

    def __init__(self):
        self.reached = []
        self._acts = {}

    def at(self, moment, folder, act):
        """Call ``act`` when the test of that folder reaches the moment."""
        self._acts[moment, folder] = act

    def reach(self, moment, folder):
        """Note the moment, and act if a test asked for it."""
        self.reached.append((moment, folder))
        self._acts.get((moment, folder), lambda: None)()

    def folders(self, moment):
        """Return the folders of the tests that reached the moment, in order."""
        return [folder for reached, folder in self.reached if reached == moment]


class _Events:
    """Keep the events the event manager delivers."""

    def __init__(self):
        self.events = []

    def on_event(self, event):
        """Keep the event."""
        self.events.append(event)

    def ends(self):
        """Return the type and the error of each event that ends the run."""
        kinds = ("finished_early", "failed", "completed")
        return [
            (event.get_type(), event.data.get("error_message"))
            for event in self.events
            if event.get_type() in [f"experiment.{kind}" for kind in kinds]
        ]


@pytest.fixture
def moments(monkeypatch):
    """Stand in for the phases that need Docker, and note when each is reached."""
    seen = _Moments()

    def phase(name):
        return lambda case: seen.reach(name, case.test_experiment_dir.name)

    for name in NEEDS_DOCKER:
        monkeypatch.setattr(TestCase, name, phase(name))

    def collect_outputs(analyzer):
        seen.reach("collect_outputs", analyzer.test_case.test_experiment_dir.name)
        return {}

    def analysis(analyzer, outputs):
        return {"tester": {"status": "completed", "results": {"passed": True}}}

    monkeypatch.setattr(OutputAnalyzer, "collect_outputs", collect_outputs)
    monkeypatch.setattr(OutputAnalyzer, "run_tester_analysis", analysis)
    return seen


@pytest.fixture
def manager(real_experiment_manager, no_handler_left, moments, monkeypatch):
    """Return a real manager that runs its tests; its moments include "over"."""
    real_experiment_manager.dry_run = False
    real_experiment_manager.metrics_collector = None
    plain = real_experiment_manager._take_low_disk

    def take_low_disk(case):
        # The manager's own first step once a test is over
        moments.reach("over", case.test_experiment_dir.name)
        return plain(case)

    monkeypatch.setattr(real_experiment_manager, "_take_low_disk", take_low_disk)
    real_experiment_manager.seen = _Events()
    real_experiment_manager.event_manager.register_observer(
        real_experiment_manager.seen
    )
    yield real_experiment_manager
    real_experiment_manager.cleanup()


@pytest.fixture
def service(manager, monkeypatch, tmp_path):
    """Return the web app's service, whose runs use the manager above."""
    configuration = importlib.import_module("panther.config.core.manager")
    shared = configuration.ConfigurationManager()
    monkeypatch.setattr(configuration, "get_config_manager", lambda: shared)
    monkeypatch.setattr(
        importlib.import_module("panther.core.experiment_manager"),
        "ExperimentManager",
        lambda **_kwargs: manager,
    )
    if importlib.util.find_spec("nicegui") is not None:
        monkeypatch.setattr("nicegui.app.timer", MagicMock())
    made = ExperimentService()
    # The saved observer state would land in the working folder's .nicegui
    monkeypatch.setattr(made, "_save_observer_state", lambda: None)
    return made


@contextlib.contextmanager
def _no_interrupt():
    """Fail the one test when an interrupt gets out, which would end pytest."""
    try:
        yield
    except KeyboardInterrupt:
        pytest.fail("a KeyboardInterrupt left the run")


@pytest.fixture
def unguarded_web_run(service, tmp_path):
    """Return a function that runs tests as the page's Run does, to the end."""

    def run(*tests):
        file = tmp_path / "experiment.yaml"
        file.write_text(yaml.safe_dump({"tests": list(tests)}), encoding="utf-8")
        asyncio.run(service.run_experiment(str(file)))

    return run


@pytest.fixture
def web_run(unguarded_web_run):
    """Return the same function, for a run that no interrupt may leave."""

    def run(*tests):
        with _no_interrupt():
            unguarded_web_run(*tests)

    return run


@pytest.fixture
def open_page(service, monkeypatch):
    """Return a function that opens the Experiments page in one more tab.

    It renders the page over the service and returns what a user of that tab
    sees; the toasts are those of all tabs.
    """
    pytest.importorskip("nicegui")
    experiments = importlib.import_module("panther.webapp.pages.experiments")
    toasts = []
    config_service = MagicMock()
    config_service.return_value.list_configs_recursive.return_value = []
    monkeypatch.setattr(experiments, "app", MagicMock())
    monkeypatch.setattr(experiments, "get_experiment_service", lambda: service)
    monkeypatch.setattr(experiments, "ConfigService", config_service)
    for part in ("live_status", "LogViewer", "ExperimentProgress", "event_viewer"):
        monkeypatch.setattr(experiments, part, MagicMock())
    monkeypatch.setattr(experiments, "notify_info", toasts.append)
    register = service.register_callbacks

    def open_tab():
        labels, buttons, listeners = [], {}, []

        def make_label(text=""):
            label = MagicMock(text=text)
            label.classes.return_value = label
            labels.append(label)
            return label

        def make_button(name, **_kwargs):
            button = MagicMock()
            button.tooltip.return_value = button
            buttons[name] = button
            return button

        def register_callbacks(on_log, on_status):
            listeners.append(on_status)
            register(on_log, on_status)

        ui = MagicMock()
        ui.label.side_effect = make_label
        ui.button.side_effect = make_button
        with monkeypatch.context() as during:
            during.setattr(service, "register_callbacks", register_callbacks)
            monkeypatch.setattr(experiments, "ui", ui)
            experiments.content()
        [status] = [label for label in labels if label.text.startswith("Status: ")]
        [poll] = [c.args[1] for c in ui.timer.call_args_list if c.args[0] == 2.0]
        [stop] = [c.args[0] for c in buttons["Stop"].on_click.call_args_list]
        [on_status] = listeners
        return SimpleNamespace(
            status=status, poll=poll, stop=stop, on_status=on_status, toasts=toasts
        )

    return open_tab


@pytest.fixture
def page(open_page):
    """Open the Experiments page in a tab; return what its user sees."""
    return open_page()


def _reports(manager):
    """Return the log, the summary and the report of a run that was cleaned up."""
    folder = manager.experiment_dir
    return (
        (folder / "experiment.log").read_text(encoding="utf-8"),
        json.loads((folder / "experiment_summary.json").read_text(encoding="utf-8")),
        (folder / "EXPERIMENT_REPORT.md").read_text(encoding="utf-8"),
    )


def _at_the_reports(manager, act):
    """Call ``act`` when the manager begins its clean-up, which writes reports."""
    plain = manager.cleanup

    def cleanup():
        manager.cleanup = plain
        act()
        return plain()

    manager.cleanup = cleanup


def _statuses(summary):
    """Return each test's folder and status, as the summary has them."""
    return {test["name"]: test["status"] for test in summary["tests"]["results"]}


# -- A run started from the page -------------------------------------------------


@pytest.mark.parametrize(
    "moment", ["prepare_services", "execute_steps", "teardown_environment", "over"]
)
def test_a_stop_in_the_first_test_ends_the_run_after_it(
    manager, moments, service, web_run, moment
):
    """While its images are built, while it runs, or before the next one starts."""
    moments.at(moment, "0_first", service.stop)

    web_run(*THREE)

    assert moments.folders("setup_services") == ["0_first"]
    # The test at work ends as it would have
    assert moments.folders("collect_outputs") == ["0_first"]
    assert moments.folders("teardown_environment") == ["0_first"]
    assert service.status == "Stopped"
    assert service.is_running is False
    assert "Experiment stopped by user" in service.log_lines
    _, summary, report = _reports(manager)
    assert _statuses(summary) == {
        "0_first": "passed",
        "1_second": "unknown",
        "2_third": "unknown",
    }
    _, problems = report.split("### ❌ Failed/Problem Tests (2)")
    assert "1_second" in problems
    assert "2_third" in problems


def _interrupt():
    raise KeyboardInterrupt


def test_the_tests_that_did_not_run_are_reported_as_after_a_ctrl_c(
    manager, moments, service, web_run
):
    """The same event ends the run, and the same line stands in its log."""
    moments.at("execute_steps", "0_first", service.stop)

    web_run(*THREE)

    assert manager.seen.ends() == [
        ("experiment.failed", "Experiment execution interrupted")
    ]
    log, _, _ = _reports(manager)
    assert "Experiment execution interrupted by user" in log
    assert "All experiment tests completed" not in log
    # Nor is a test announced that does not run
    for line in ("Starting: ", "Running test case: "):
        assert f"{line}first" in log
        assert f"{line}second" not in log


def test_a_ctrl_c_reports_the_tests_that_did_not_run_in_these_words(manager, moments):
    """What the test above and the first one compare a stop with."""
    manager.initialize_experiments(ExperimentConfig(tests=list(THREE)))
    moments.at("over", "0_first", _interrupt)

    with pytest.raises(KeyboardInterrupt):
        manager.run_tests()

    assert manager.seen.ends() == [
        ("experiment.failed", "Experiment execution interrupted")
    ]
    manager.cleanup()
    log, summary, report = _reports(manager)
    assert "Experiment execution interrupted by user" in log
    assert _statuses(summary) == {
        "0_first": "passed",
        "1_second": "unknown",
        "2_third": "unknown",
    }
    assert "### ❌ Failed/Problem Tests (2)" in report


@pytest.mark.parametrize("moment", ["execute_steps", "over"])
def test_a_stop_in_a_replay_starts_no_further_replay(
    manager, moments, service, web_run, moment
):
    moments.at(moment, "0_often_replay_2_of_4", service.stop)

    web_run(_test("often", 4), _test("later"))

    ran = ["0_often_replay_1_of_4", "0_often_replay_2_of_4"]
    assert moments.folders("setup_services") == ran
    assert moments.folders("collect_outputs") == ran
    assert service.status == "Stopped"
    log, summary, report = _reports(manager)
    line = "2 of 4 replays passed, 2 not run"
    assert f"Test 'often': {line}" in log
    assert f"- **often**: {line}\n" in report
    assert summary["replays"][0]["not_run"] == 2


def test_without_a_stop_every_test_runs(manager, moments, service, web_run):
    web_run(*THREE)

    assert moments.folders("setup_services") == ["0_first", "1_second", "2_third"]
    assert service.status == "Completed"
    assert manager.seen.ends() == [("experiment.completed", None)]
    log, summary, _ = _reports(manager)
    assert "interrupted" not in log
    assert set(_statuses(summary).values()) == {"passed"}


def test_a_stop_before_the_first_test_starts_none(manager, moments, service, web_run):
    """Here while the experiment is set up; the service sees it itself."""

    def on_status(status):
        if status == "Initializing...":
            service.stop()

    service.register_callbacks(on_log=lambda line: None, on_status=on_status)

    web_run(*THREE)

    assert moments.reached == []
    assert service.status == "Stopped"
    _, summary, _ = _reports(manager)
    assert set(_statuses(summary).values()) == {"unknown"}


@pytest.mark.parametrize("moment", ["execute_steps", "over"])
def test_a_stop_in_the_last_test_leaves_the_runs_record_whole(
    manager, moments, service, web_run, moment
):
    """Nothing is left to stop: the page says "Stopped", the reports all of it."""
    moments.at(moment, "2_third", service.stop)

    web_run(*THREE)

    assert len(moments.folders("collect_outputs")) == 3
    assert service.status == "Stopped"
    assert manager.seen.ends() == [("experiment.completed", None)]
    _, summary, _ = _reports(manager)
    assert summary["status"] == "completed"


def test_a_stop_after_a_run_does_not_stop_the_next_one(service, moments, web_run):
    service.stop()
    # No run is active that could stop
    assert service.stop_requested is False

    web_run(*THREE)

    assert len(moments.folders("setup_services")) == 3
    assert service.status == "Completed"


def test_a_cancelled_run_ends_after_the_test_at_work_too(moments, service, tmp_path):
    """A cancel, as at the web server's end, asks for a stop as the button does."""
    file = tmp_path / "experiment.yaml"
    file.write_text(yaml.safe_dump({"tests": list(THREE)}), encoding="utf-8")
    working, end = threading.Event(), threading.Event()

    def wait():
        working.set()
        end.wait(WAIT_S)

    moments.at("execute_steps", "0_first", wait)

    async def main():
        run = asyncio.ensure_future(service.run_experiment(str(file)))
        assert await asyncio.to_thread(working.wait, WAIT_S)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        end.set()
        for _ in range(int(WAIT_S * 100)):
            if not service.is_running:
                return
            await asyncio.sleep(0.01)

    with _no_interrupt():
        asyncio.run(main())

    assert service.is_running is False
    assert moments.folders("collect_outputs") == ["0_first"]
    assert service.status == "Stopped"


def test_a_closed_run_ends_after_the_test_at_work_too(moments, service, tmp_path):
    """Until that test has ended, the run is at its tests and no other starts."""
    file = tmp_path / "experiment.yaml"
    file.write_text(yaml.safe_dump({"tests": list(THREE)}), encoding="utf-8")
    working, end = threading.Event(), threading.Event()
    seen = {}

    def wait():
        working.set()
        end.wait(WAIT_S)

    moments.at("execute_steps", "0_first", wait)

    async def main():
        run = service.run_experiment(str(file))
        run.send(None)
        assert await asyncio.to_thread(working.wait, WAIT_S)
        run.close()
        try:
            seen["at its tests"] = service.tests_running
            seen["stop"] = service.stop_requested
            with pytest.raises(RuntimeError, match="already running"):
                await service.run_experiment(str(file))
        finally:
            end.set()
        for _ in range(int(WAIT_S * 100)):
            if not service.is_running:
                return
            await asyncio.sleep(0.01)

    with _no_interrupt():
        asyncio.run(main())

    assert seen == {"at its tests": True, "stop": True}
    assert service.is_running is False
    assert service.tests_running is False
    assert moments.folders("collect_outputs") == ["0_first"]
    assert service.status == "Stopped"


def test_a_ctrl_c_that_nobody_asked_for_is_not_taken_for_a_stop(
    moments, service, unguarded_web_run
):
    moments.at("execute_steps", "0_first", _interrupt)

    with pytest.raises(KeyboardInterrupt):
        unguarded_web_run(*THREE)

    assert service.status == "Running tests..."
    assert service.tests_running is False


def test_a_low_disk_ends_a_stopped_run_as_it_did(
    manager, moments, service, web_run, monkeypatch
):
    """The run was to end there with an error anyway, which the stop hides not."""
    low = ResourceExhaustionException("disk is low", "disk", "1 GB", "5 GB")
    monkeypatch.setattr(manager, "_take_low_disk", lambda case: low)
    moments.at("execute_steps", "0_first", service.stop)

    web_run(*THREE)

    assert moments.folders("setup_services") == ["0_first"]
    assert "disk is low" in service.status
    assert service.status.startswith("Error: ")


def test_a_critical_failure_ends_a_stopped_run_as_it_did(moments, service, web_run):
    """The test at work fails so that the run ends there with its error."""

    def fail():
        service.stop()
        raise ResourceExhaustionException("no ports", "ports", "0", "2")

    moments.at("execute_steps", "0_first", fail)

    web_run(*THREE)

    assert moments.folders("setup_services") == ["0_first"]
    assert "no ports" in service.status
    assert service.status.startswith("Error: ")


def test_the_service_says_whether_its_tests_run(manager, moments, service, web_run):
    """Not while the run is set up, nor while its reports are written."""
    seen = {}

    def look(moment):
        seen[moment] = service.tests_running

    service.register_callbacks(on_log=lambda line: None, on_status=look)
    moments.at("setup_services", "0_first", lambda: look("first test"))
    moments.at("over", "2_third", lambda: look("last test over"))
    _at_the_reports(manager, lambda: look("reports"))

    web_run(*THREE)

    assert seen == {
        "Loading config...": False,
        "Initializing...": False,
        "Running tests...": False,
        "first test": True,
        "last test over": True,
        "reports": False,
        "Completed": False,
    }


# -- What the page says while it waits --------------------------------------------


def test_the_page_says_while_it_waits_that_the_run_stops_after_this_test(
    page, moments, web_run
):
    """At once on the tab that asked, and at the next poll on every tab."""
    seen = {}

    def stop():
        page.poll()
        seen["before"] = page.status.text
        page.stop()
        seen["at once"] = page.status.text
        page.status.text = "Status: another tab's"
        page.poll()
        seen["polled"] = page.status.text

    moments.at("execute_steps", "0_first", stop)

    web_run(*THREE)

    assert seen == {"before": RUNNING, "at once": WAITING, "polled": WAITING}
    assert page.toasts == ["Stop requested: the run stops after this test"]
    assert page.status.text == "Status: Stopped"
    page.poll()
    assert page.status.text == "Status: Stopped"


def test_a_tab_opened_while_the_page_waits_says_so_at_once(
    page, open_page, moments, web_run
):
    """Its first text is the one that the other tabs show, before any poll."""
    seen = []

    def stop():
        seen.append(open_page().status.text)
        page.stop()
        seen.append(open_page().status.text)

    moments.at("execute_steps", "0_first", stop)

    web_run(*THREE)

    assert seen == [RUNNING, WAITING]


def test_a_status_that_comes_again_keeps_what_the_page_says(page, moments, web_run):
    """The label's text is made in one way, whoever brings the status."""
    seen = []

    def stop():
        page.stop()
        for status in ("Running tests...", "Stopped"):
            page.on_status(status)
            seen.append(page.status.text)

    moments.at("execute_steps", "0_first", stop)

    web_run(*THREE)

    assert seen == [WAITING, "Status: Stopped"]


def test_a_stop_while_the_reports_are_written_names_no_test(
    manager, page, moments, web_run
):
    """No test is at work any more, and the run ends as its tests decided."""
    seen = []

    def stop():
        page.stop()
        seen.append(page.status.text)
        page.poll()
        seen.append(page.status.text)

    _at_the_reports(manager, stop)

    web_run(*THREE)

    assert seen == [RUNNING, RUNNING]
    assert page.toasts == ["Stop requested: the run stops at its next checkpoint"]
    assert len(moments.folders("collect_outputs")) == 3
    assert page.status.text == "Status: Completed"


def test_the_page_names_no_test_once_the_test_at_work_has_ended(
    manager, page, moments, web_run
):
    """The reports of the stopped run are written then."""
    seen = []

    def look():
        page.poll()
        seen.append(page.status.text)

    moments.at("execute_steps", "0_first", page.stop)
    moments.at("over", "0_first", look)
    _at_the_reports(manager, look)

    web_run(*THREE)

    assert seen == [WAITING, RUNNING]
    assert page.status.text == "Status: Stopped"


def test_a_stop_just_before_the_tests_names_no_test(page, service, moments, web_run):
    """The set-up has ended; the first question the manager asks ends the run."""
    seen = []

    def on_status(status):
        if status == "Running tests...":
            page.stop()
            seen.append(page.status.text)

    service.register_callbacks(on_log=lambda line: None, on_status=on_status)

    web_run(*THREE)

    assert seen == [RUNNING]
    assert page.toasts == ["Stop requested: the run stops at its next checkpoint"]
    assert moments.reached == []
    assert page.status.text == "Status: Stopped"


def test_a_second_stop_changes_nothing(page, moments, web_run):
    seen = []

    def stop():
        page.stop()
        page.stop()
        seen.append(page.status.text)

    moments.at("execute_steps", "0_first", stop)

    web_run(*THREE)

    assert seen == [WAITING]
    assert page.toasts == ["Stop requested: the run stops after this test"] * 2
    assert moments.folders("setup_services") == ["0_first"]
    assert page.status.text == "Status: Stopped"


def test_a_stop_while_the_run_is_set_up_does_not_name_a_test(page, service, web_run):
    """No test is at work yet, and none will start."""
    seen = []

    def on_status(status):
        if status == "Initializing...":
            page.stop()
            page.poll()
            seen.append(page.status.text)

    service.register_callbacks(on_log=lambda line: None, on_status=on_status)

    web_run(*THREE)

    assert seen == ["Status: Initializing..."]
    assert page.toasts == ["Stop requested: the run stops at its next checkpoint"]


def test_a_test_that_does_not_end_keeps_the_run_and_what_the_page_says(
    page, moments, service, web_run
):
    """A stop interrupts no test; the run ends once the test does."""
    working, end = threading.Event(), threading.Event()

    def hang():
        working.set()
        assert end.wait(WAIT_S)

    moments.at("execute_steps", "0_first", hang)
    run = threading.Thread(target=web_run, args=THREE)
    run.start()
    try:
        assert working.wait(WAIT_S)
        page.stop()
        for _ in range(3):
            page.poll()
            assert page.status.text == WAITING
            assert service.is_running is True
        run.join(timeout=0.3)
        assert run.is_alive()
    finally:
        end.set()
        run.join(timeout=WAIT_S)

    assert not run.is_alive()
    assert moments.folders("setup_services") == ["0_first"]
    assert page.status.text == "Status: Stopped"


def test_the_next_runs_page_does_not_say_that_it_stops(page, moments, web_run):
    moments.at("execute_steps", "0_first", page.stop)
    web_run(*THREE)
    seen = set()

    def look():
        page.poll()
        seen.add(page.status.text)

    moments.at("execute_steps", "0_first", look)
    web_run(*THREE)

    assert seen == {RUNNING}


# -- The function a caller hands to the manager -----------------------------------


def _load(manager, *tests):
    """Give the manager its tests."""
    manager.initialize_experiments(ExperimentConfig(tests=list(tests)))


def test_the_function_is_asked_once_before_each_test_and_replay(manager, moments):
    _load(manager, _test("once"), _test("often", 2))

    with _no_interrupt():
        assert manager.run_tests(lambda: moments.reach("asked", "")) is True

    order = [
        moment for moment, _ in moments.reached if moment in ("asked", "setup_services")
    ]
    assert order == ["asked", "setup_services"] * 3


def test_a_stop_that_is_there_before_the_first_test_starts_none(manager, moments):
    _load(manager, *THREE)

    with pytest.raises(KeyboardInterrupt):
        manager.run_tests(lambda: True)

    assert moments.reached == []
    assert (manager.passed_test_count, manager.failed_test_count) == (0, 0)


def test_a_function_that_raises_ends_no_run(manager, moments):
    """The run goes on as if it had not been asked to stop, with one line each."""
    _load(manager, *THREE)

    def broken():
        raise LookupError("no answer")

    with _no_interrupt():
        assert manager.run_tests(broken) is True

    assert len(moments.folders("setup_services")) == 3
    manager.cleanup()
    log, _, _ = _reports(manager)
    lines = [line for line in log.splitlines() if "no answer" in line]
    assert len(lines) == 3
    assert ["WARNING" in line for line in lines] == [True] * 3
    assert "first" in lines[0]


def test_a_dry_run_asks_no_function(manager, moments):
    manager.dry_run = True
    _load(manager, *THREE)

    with _no_interrupt():
        assert manager.run_tests(lambda: moments.reach("asked", "")) is True

    assert moments.reached == []


def test_a_low_disk_is_told_before_a_stop(manager, moments, monkeypatch):
    low = ResourceExhaustionException("disk is low", "disk", "1 GB", "5 GB")
    monkeypatch.setattr(manager, "_take_low_disk", lambda case: low)
    _load(manager, *THREE)

    with _no_interrupt(), pytest.raises(TestExecutionError, match="disk is low"):
        manager.run_tests(lambda: moments.folders("setup_services") != [])

    assert moments.folders("setup_services") == ["0_first"]


def test_a_run_without_a_function_logs_no_word_of_a_stop(manager, moments):
    _load(manager, *THREE)
    lines = []

    class Lines(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    handler = Lines(logging.DEBUG)
    manager.logger.addHandler(handler)
    try:
        with _no_interrupt():
            assert manager.run_tests() is True
    finally:
        manager.logger.removeHandler(handler)

    assert len(moments.folders("setup_services")) == 3
    assert lines
    assert not [line for line in lines if "stop" in line.lower()]
