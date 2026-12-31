"""A Shadow test ends when its simulation does, and is graded on what it printed.

Each test goes the way of a real run: the environment is started with run(), the
executor's own wait step runs, the outputs are collected and graded, and the
environment is torn down. Docker is stood in, and the wait's seconds are counted
rather than slept.
"""

import logging
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.core.exceptions.fast_fail import DockerComposeException
from panther.core.test_cases.analysis.output_analyzer import OutputAnalyzer
from panther.core.test_cases.execution import test_executor
from panther.plugins.environments.network_environment.shadow_ns import (
    shadow_simulation_monitor,
)

WAIT = 300
NOT_ENDED = (
    "The test's wait is over and the Shadow simulation has not ended: its container is"
)


def daemon_for(stand_in, shadow, **state):
    """Return a daemon that has every image the test's launch may start from."""
    # The name the container's image had before a test built its own
    daemon = stand_in.Docker(shadow.env.docker_name, *stand_in.service_images(shadow))
    for name, value in state.items():
        setattr(daemon, name, value)
    return daemon


def run_test(
    stand_in,
    shadow,
    daemon,
    *,
    monitoring=True,
    interval=0.005,
    threshold=1,
    after_wait=None,
    before_teardown=None,
):
    """Run a test from its launch to its teardown.

    Args:
        stand_in: The fixture.
        shadow: What set_up_shadow returned.
        daemon: The stand-in the test's docker commands reach.
        monitoring: Whether the background monitor is on.
        interval: The seconds between two checks of the monitor.
        threshold: The failures that end the test early.
        after_wait: Called when the wait is over, before the collection.
        before_teardown: Called when the test is graded, before the teardown.

    Returns:
        A namespace of the wait's counted seconds, the early terminations sent,
        the warnings and errors logged, the grading and the docker commands
        that followed the container's removal.
    """
    env = shadow.env
    env.env_config_to_test.enable_background_monitoring = monitoring
    env.env_config_to_test.failure_threshold_count = threshold
    # A configuration takes whole seconds only, which would slow each test down
    env.env_config_to_test.__dict__["monitoring_interval_seconds"] = interval
    case = SimpleNamespace(
        logger=logging.getLogger("shadow-end-test"),
        emitter_registry=MagicMock(),
        test_name="shadow",
        test_experiment_dir=shadow.out,
        environment_plugin_manager=[env],
        service_managers=list(shadow.managers.values()),
    )
    slept, sent, warnings, errors = [], [], [], []

    def sleep(seconds):
        slept.append(seconds)
        time.sleep(0.01)

    with (
        stand_in.standing_in(daemon),
        patch.object(
            test_executor, "time", SimpleNamespace(sleep=sleep, time=time.time)
        ),
        patch.object(
            env,
            "notify_experiment_early_finish",
            lambda reason, details=None: sent.append(reason),
        ),
        patch.object(env.logger, "warning", lambda text, *_a: warnings.append(text)),
        patch.object(env.logger, "error", lambda text, *_a: errors.append(text)),
    ):
        env.run()
        test_executor.TestExecutor(case)._check_early_exit(
            {"type": "wait", "duration": WAIT}, None
        )
        if after_wait is not None:
            after_wait()
        analyzer = OutputAnalyzer(case)
        collected = analyzer.collect_outputs()
        monitor = getattr(env, "background_monitor", None)
        assert not getattr(monitor, "monitoring_active", False), "it watches on"
        graded = analyzer.run_tester_analysis(collected)
        if before_teardown is not None:
            before_teardown()
        env.teardown_environment()
    if not shadow.managers:
        # Every teardown says so of a test that has no service to collect from
        warnings.remove("No outputs collected despite registration attempts")
    verbs = daemon.verbs()
    assert daemon.container is None, "the container is removed"
    assert "wait" not in verbs, "nothing waits for the simulation in the teardown"
    return SimpleNamespace(
        waited=sum(slept),
        sent=sent,
        warnings=warnings,
        errors=errors,
        graded=graded,
        after_removal=verbs[verbs.index("rm") + 1 :],
    )


@pytest.mark.parametrize("force", [False, True], ids=["reuse", "force"])
@pytest.mark.parametrize("reads", [0, 5], ids=["ended-at-once", "ran-first"])
def test_a_simulation_that_exits_0_ends_the_wait_and_sends_no_error(
    stand_in, tmp_path, force, reads
):
    """The simulation's end completes the test, as a tester's does elsewhere."""
    shadow = stand_in.set_up_shadow(tmp_path, force=force)

    ended = run_test(stand_in, shadow, daemon_for(stand_in, shadow, ends=(0, reads)))

    assert ended.waited < WAIT
    assert (ended.sent, ended.warnings, ended.errors) == ([], [], [])


def test_a_simulation_that_ended_before_the_first_look_did_start(stand_in, tmp_path):
    """A short one can be over before the launch looks for its container."""
    shadow = stand_in.set_up_shadow(tmp_path)
    daemon = daemon_for(stand_in, shadow)
    daemon._simulate = lambda _command: daemon.container.update(code=0)

    ended = run_test(stand_in, shadow, daemon)

    assert ended.waited < WAIT
    assert (ended.sent, ended.warnings, ended.errors) == ([], [], [])


@pytest.mark.parametrize("reads", [0, 5], ids=["ended-at-once", "ran-first"])
def test_a_simulation_that_exits_with_another_code_ends_the_test_early(
    stand_in, tmp_path, reads
):
    """One early termination is sent, and it names the code."""
    shadow = stand_in.set_up_shadow(tmp_path)

    ended = run_test(stand_in, shadow, daemon_for(stand_in, shadow, ends=(101, reads)))

    assert ended.waited < WAIT
    (reason,) = ended.sent
    assert "exited with code 101" in reason
    assert ended.errors.count("Shadow simulation failed with exit code: 101") == 1


def test_a_failed_exit_counts_once_a_check_toward_the_threshold(stand_in, tmp_path):
    """A threshold of three takes three checks, and nothing else is counted."""
    shadow = stand_in.set_up_shadow(tmp_path)

    ended = run_test(
        stand_in, shadow, daemon_for(stand_in, shadow, ends=(1, 0)), threshold=3
    )

    (reason,) = ended.sent
    assert "failed 3 times (threshold: 3)" in reason
    assert ended.errors.count("Shadow simulation failed with exit code: 1") == 3


@pytest.mark.parametrize("monitoring", [True, False], ids=["monitor", "no-monitor"])
def test_a_simulation_still_running_is_collected_with_one_warning(
    stand_in, tmp_path, monitoring
):
    """The wait runs out, and the container goes with its simulation."""
    shadow = stand_in.set_up_shadow(tmp_path)

    ended = run_test(
        stand_in, shadow, daemon_for(stand_in, shadow), monitoring=monitoring
    )

    assert ended.waited == pytest.approx(WAIT)
    (warning,) = ended.warnings
    assert warning.startswith(f"{NOT_ENDED} running")
    assert (ended.sent, ended.errors) == ([], [])


@pytest.mark.parametrize("monitoring", [True, False], ids=["monitor", "no-monitor"])
@pytest.mark.parametrize("status", ["paused", "created"])
def test_a_container_in_another_state_is_no_end_and_its_state_is_named(
    stand_in, tmp_path, status, monitoring
):
    """Docker gives the exit code 0 of a container that has not exited too."""
    shadow = stand_in.set_up_shadow(tmp_path)
    daemon = daemon_for(stand_in, shadow)
    daemon._docker_inspect = lambda _words: (0, f"{status} 0\n")

    ended = run_test(stand_in, shadow, daemon, monitoring=monitoring)

    assert ended.waited == pytest.approx(WAIT)
    (warning,) = ended.warnings
    assert warning.startswith(f"{NOT_ENDED} {status}")
    assert (ended.sent, ended.errors) == ([], [])


@pytest.mark.parametrize("code", [0, 7])
def test_an_end_after_the_monitors_last_check_is_read_at_the_collection(
    stand_in, tmp_path, code
):
    """The failure is sent then; a good end needs nothing said."""
    shadow = stand_in.set_up_shadow(tmp_path)
    daemon = daemon_for(stand_in, shadow)

    def end():
        daemon.container["code"] = code

    ended = run_test(stand_in, shadow, daemon, interval=60, after_wait=end)

    assert ended.waited == pytest.approx(WAIT)
    assert ended.warnings == []
    assert len(ended.sent) == len(set(ended.sent)) == (1 if code else 0)
    assert all(f"exited with code {code}" in reason for reason in ended.sent)


@pytest.mark.parametrize("code", [0, 7])
def test_without_a_monitor_a_failed_simulation_is_named_once(stand_in, tmp_path, code):
    """The wait runs out, and one ERROR gives the code of a failed one."""
    shadow = stand_in.set_up_shadow(tmp_path)

    ended = run_test(
        stand_in, shadow, daemon_for(stand_in, shadow, ends=(code, 0)), monitoring=False
    )

    assert ended.waited == pytest.approx(WAIT)
    named = [f"Shadow simulation failed with exit code: {code}"] if code else []
    assert ended.errors == named
    assert (ended.sent, ended.warnings) == ([], [])


@pytest.mark.parametrize("ends", [None, (1, 5)], ids=["runs-on", "then-fails"])
def test_the_simulators_error_lines_count_once_and_end_nothing_alone(
    stand_in, tmp_path, ends
):
    """Two lines are two failures however often the log is read."""
    shadow = stand_in.set_up_shadow(tmp_path)
    log = "starting simulation\nERROR one\nERROR two\n"

    ended = run_test(
        stand_in, shadow, daemon_for(stand_in, shadow, log=log, ends=ends), threshold=3
    )

    lines = [text for text in ended.errors if text.startswith("Shadow error detected")]
    assert lines == [f"Shadow error detected: ERROR {n}" for n in ("one", "two")]
    if ends is None:
        assert ended.waited == pytest.approx(WAIT)
        assert ended.sent == []
    else:
        assert ended.waited < WAIT
        (reason,) = ended.sent
        assert "failed 3 times" in reason


def monitor_of(log, state):
    """Return a monitor of a log and of a container in the given state."""
    env = MagicMock(simulation_duration="60s")
    env.container_state.return_value = state
    monitor = shadow_simulation_monitor.ShadowSimulationMonitor(
        env, SimpleNamespace(monitoring_interval_seconds=1, failure_threshold_count=9)
    )
    monitor.shadow_output_file = str(log)
    return monitor


def test_a_line_still_being_written_waits_for_the_next_check(tmp_path):
    """A line is read once it is whole, so one cut in two is not missed."""
    log = tmp_path / "shadow.log"
    monitor = monitor_of(log, ("running", 0))

    counts = []
    for written in (b"ERR", b"OR \xff late\nERROR", b" two\n", b""):
        with log.open("ab") as file:
            file.write(written)
        monitor._check_health()
        counts.append(monitor.failure_count)

    assert counts == [0, 1, 2, 2]


def test_the_last_line_of_an_ended_simulation_needs_no_line_break(tmp_path):
    """Nothing more is written to it, so it is whole as it is."""
    log = tmp_path / "shadow.log"
    log.write_text("ERROR the reason")
    monitor = monitor_of(log, ("running", 0))
    monitor._check_health()
    assert monitor.failure_count == 0

    monitor.shadow_env.container_state.return_value = ("exited", 1)
    monitor._check_health()

    assert monitor.failure_count == 2, "the line and the exit"
    said = [call.args[0] for call in monitor.logger.error.call_args_list]
    assert said[0] == "Shadow error detected: ERROR the reason"


def test_a_line_written_while_the_state_is_asked_is_read_in_that_check(tmp_path):
    """The log of a simulation that ended is read after its end."""
    log = tmp_path / "shadow.log"
    log.touch()
    monitor = monitor_of(log, None)

    def end():
        log.write_text("ERROR the reason\n")
        return "exited", 1

    monitor.shadow_env.container_state.side_effect = end
    monitor._check_health()

    assert monitor.failure_count == 2, "the line and the exit"


@pytest.mark.parametrize("interval", [60, 0.005], ids=["unseen", "seen"])
def test_what_the_log_gains_after_the_last_check_is_read_at_the_collection(
    stand_in, tmp_path, interval
):
    """The reason is logged, whether or not the monitor saw the end."""
    shadow = stand_in.set_up_shadow(tmp_path)
    daemon = daemon_for(stand_in, shadow)
    if interval != 60:
        daemon.ends = (1, 0)

    def end():
        with (shadow.out / "shadow-results/shadow.log").open("a") as log:
            log.write("ERROR the reason\nERROR cut sho")
        daemon.container["code"] = 1

    ended = run_test(stand_in, shadow, daemon, interval=interval, after_wait=end)

    lines = [text for text in ended.errors if text.startswith("Shadow error detected")]
    assert lines == [
        f"Shadow error detected: ERROR {text}" for text in ("the reason", "cut sho")
    ]
    assert ended.errors.count("Shadow simulation failed with exit code: 1") == 1
    assert len(ended.sent) == 1


GONE = "The Shadow container is gone"


@pytest.mark.parametrize("threshold", [1, 3])
def test_a_container_that_disappears_ends_the_wait(stand_in, tmp_path, threshold):
    """Its image, of the same name, is still there and is not taken for it."""
    shadow = stand_in.set_up_shadow(tmp_path)
    daemon = daemon_for(stand_in, shadow)
    inspect, asked = daemon._docker_inspect, []

    def disappear(words):
        asked.append(words)
        if len(asked) == 3:
            daemon.container = None
        return inspect(words)

    daemon._docker_inspect = disappear

    ended = run_test(stand_in, shadow, daemon, threshold=threshold)

    assert ended.waited < WAIT
    (reason,) = ended.sent
    assert reason.endswith(
        f"failed {threshold} times (threshold: {threshold}) - {GONE}"
    )
    assert all(GONE in text for text in ended.warnings), "nothing is said of a copy"
    assert len(ended.warnings) == threshold - 1


@pytest.mark.parametrize("monitoring", [True, False], ids=["monitor", "no-monitor"])
@pytest.mark.parametrize("completed", [True, False], ids=["completed", "running"])
def test_a_container_gone_before_the_collection_is_said_once(
    stand_in, tmp_path, monitoring, completed
):
    """Its outputs went with it, even those of a simulation that completed."""
    shadow = stand_in.set_up_shadow(tmp_path)
    daemon = daemon_for(stand_in, shadow, ends=(0, 0) if completed else None)

    ended = run_test(
        stand_in,
        shadow,
        daemon,
        monitoring=monitoring,
        interval=0.005 if completed else 60,
        after_wait=lambda: setattr(daemon, "container", None),
    )

    assert len([text for text in ended.errors if text.endswith(GONE)]) == 1 + (
        monitoring  # the monitor says it again as the early termination it asks for
    )
    assert len(ended.sent) == monitoring
    assert ended.warnings == []


def test_a_state_docker_does_not_give_ends_nothing_and_is_said_once(stand_in, tmp_path):
    """A daemon that is slow for a while is no failure of the simulation."""
    shadow = stand_in.set_up_shadow(tmp_path)
    daemon = daemon_for(stand_in, shadow)
    daemon._docker_inspect = MagicMock(
        side_effect=subprocess.TimeoutExpired("docker inspect", 10)
    )

    ended = run_test(stand_in, shadow, daemon, interval=1)

    assert ended.waited == pytest.approx(WAIT)
    assert ended.sent == []
    (warning,) = ended.warnings
    assert "state could not be read" in warning


def test_a_container_that_is_not_there_once_started_stops_the_launch(
    stand_in, tmp_path
):
    """Without its container a test has nothing to monitor, so it does not go on."""
    shadow = stand_in.set_up_shadow(tmp_path)
    daemon = daemon_for(stand_in, shadow)
    daemon._docker_ps = lambda _words: (0, "")

    with (
        stand_in.standing_in(daemon),
        pytest.raises(RuntimeError, match="failed to start"),
    ):
        shadow.env.run()


@pytest.mark.parametrize("code", [0, 7])
def test_a_second_launch_starts_with_nothing_ended_or_collected(
    stand_in, tmp_path, code
):
    """The first simulation's end does not end the second one's wait."""
    shadow = stand_in.set_up_shadow(tmp_path)
    env = shadow.env
    env.env_config_to_test.failure_threshold_count = 1
    first = daemon_for(stand_in, shadow, ends=(code, 0))
    second = daemon_for(stand_in, shadow)
    with stand_in.standing_in(first):
        env.launch_environment_services()
        deadline = time.time() + 5
        while not env.should_terminate_early() and time.time() < deadline:
            time.sleep(0.01)
        assert env.should_terminate_early()
        env.collect_outputs()
    with stand_in.standing_in(second):
        env.launch_environment_services()
        assert not env.should_terminate_early()
        env.collect_outputs()

    assert "cp" in second.verbs()


def logs_of(shadow, name):
    """Return a service's log files by their path in its folder."""
    folder = shadow.out / "logs" / name
    return {
        str(path.relative_to(folder)): path.read_text()
        for path in folder.rglob("*")
        if path.is_file()
    }


def test_each_service_is_given_what_its_own_program_printed(stand_in, tmp_path):
    """Its files, and its output on both streams, are in its own folder."""
    shadow = stand_in.set_up_shadow(tmp_path, "picoquic-pair")
    daemon = daemon_for(
        stand_in,
        shadow,
        ends=(0, 0),
        files={"pico_server/a.qlog": "server's", "pico-client/b.qlog": "client's"},
        programs={"pico.client": {"stderr": "said twice\n"}},
    )

    ended = run_test(stand_in, shadow, daemon)

    start = "=== Starting RUNTIME phase ===\n"
    assert logs_of(shadow, "pico_server") == {
        "a.qlog": "server's",
        "runtime/stdout.log": f"{start}pico.server stdout\n",
        "runtime/stderr.log": f"{start}pico.server stderr\n",
    }
    assert logs_of(shadow, "pico-client") == {
        "b.qlog": "client's",
        "runtime/stdout.log": f"{start}pico.client stdout\n",
        "runtime/stderr.log": f"{start}said twice\n",
    }
    assert ended.warnings == []


HOST = "shadow-results/shadow.data/hosts/pico.server"


@pytest.mark.parametrize("folder", [False, True], ids=["no-folder", "empty-folder"])
def test_a_program_that_never_ran_is_named_and_given_no_output(
    stand_in, tmp_path, folder
):
    """A log that opens with the phase's line says that the program started."""
    shadow = stand_in.set_up_shadow(tmp_path, "server")
    daemon = daemon_for(stand_in, shadow, ends=(1, 0))
    daemon._simulate = lambda _command: (
        folder and (shadow.out / HOST).mkdir(parents=True)
    )

    ended = run_test(stand_in, shadow, daemon)

    assert logs_of(shadow, "pico_server") == {}
    said = "The program of service pico_server left no output"
    assert ended.warnings.count(said) == 1


def test_a_program_with_one_stream_is_given_both_logs(stand_in, tmp_path):
    """It ran, and the log of the stream it left out opens as the other does."""
    shadow = stand_in.set_up_shadow(tmp_path, "server")

    run_test(
        stand_in,
        shadow,
        daemon_for(stand_in, shadow, ends=(0, 0)),
        after_wait=(shadow.out / HOST / "program.1000.stdout").unlink,
    )

    start = "=== Starting RUNTIME phase ===\n"
    assert logs_of(shadow, "pico_server") == {
        "runtime/stdout.log": start,
        "runtime/stderr.log": f"{start}pico.server stderr\n",
    }


def test_a_log_joins_the_programs_files_in_the_order_of_their_names(stand_in, tmp_path):
    """No file of a host that has two for a stream is left out."""
    shadow = stand_in.set_up_shadow(tmp_path, "server")

    def write_second_files():
        for stream in ("stdout", "stderr"):
            (shadow.out / HOST / f"program.1001.{stream}").write_text(f"2nd {stream}\n")

    run_test(
        stand_in,
        shadow,
        daemon_for(stand_in, shadow, ends=(0, 0)),
        after_wait=write_second_files,
    )

    start = "=== Starting RUNTIME phase ===\n"
    assert logs_of(shadow, "pico_server") == {
        f"runtime/{stream}.log": f"{start}pico.server {stream}\n2nd {stream}\n"
        for stream in ("stdout", "stderr")
    }


def test_a_log_holds_the_bytes_that_the_program_printed(stand_in, tmp_path):
    """Neither the host's encoding nor its line breaks change them."""
    shadow = stand_in.set_up_shadow(tmp_path, "server")
    printed = b"\xff no UTF-8, caf\xc3\xa9\r\n50%\r100%\n"
    kept = shadow.out / HOST / "program.1000.stdout"

    run_test(
        stand_in,
        shadow,
        daemon_for(stand_in, shadow, ends=(0, 0)),
        after_wait=lambda: kept.write_bytes(printed),
    )

    log = shadow.out / "logs/pico_server/runtime/stdout.log"
    assert log.read_bytes() == b"=== Starting RUNTIME phase ===\n" + printed


def test_a_launch_that_fails_is_not_said_again_by_its_teardown(stand_in, tmp_path):
    """No container was started, so no output and no program are missed."""
    shadow = stand_in.set_up_shadow(tmp_path, "server")
    daemon = stand_in.Docker()

    with (
        stand_in.standing_in(daemon),
        patch.object(shadow.env.logger, "warning") as warning,
    ):
        with pytest.raises(DockerComposeException):
            shadow.env.run()
        shadow.env.teardown_environment()

    assert daemon.container is None
    said = [str(call.args[0]) for call in warning.call_args_list]
    assert not [text for text in said if "copied" in text or "program" in text]


@pytest.mark.parametrize(
    "failure",
    ["no space left on device", subprocess.TimeoutExpired("docker cp", 30)],
    ids=["refused", "timed-out"],
)
def test_a_copy_that_fails_is_said_before_the_grading(stand_in, tmp_path, failure):
    """The verdict rests on the files, so the reason they lack is a WARNING."""
    shadow = stand_in.set_up_shadow(tmp_path)
    daemon = daemon_for(stand_in, shadow, ends=(0, 0))
    copy = daemon._docker_cp

    def refuse(words):
        if not words[0].endswith(":/app/logs/."):
            return copy(words)
        if isinstance(failure, Exception):
            raise failure
        return 1, "", f"{failure}\n"

    daemon._docker_cp = refuse

    ended = run_test(stand_in, shadow, daemon)

    (warning,) = ended.warnings
    assert warning.endswith(f"out of the Shadow container: {failure}")


def test_a_service_whose_logs_cannot_be_written_stops_nothing(stand_in, tmp_path):
    """The warning names it, the others are written and the container goes."""
    shadow = stand_in.set_up_shadow(tmp_path, "picoquic-pair")
    server = shadow.managers["pico_server"]
    server.get_standard_redirections = MagicMock(side_effect=RuntimeError("ERROR"))

    ended = run_test(stand_in, shadow, daemon_for(stand_in, shadow, ends=(0, 0)))

    assert set(ended.warnings) == {
        "The output of service pico_server is not in its logs: it stays under "
        "shadow-results/shadow.data/hosts"
    }
    assert "runtime/stdout.log" in logs_of(shadow, "pico-client")


@pytest.mark.parametrize(
    ("printed", "passed"),
    [
        ("< quic.packet\ntest_completed\n", True),
        ("< quic.packet\nassumption_failed(quic.ivy: line 3)\ntest_completed\n", False),
        ("< quic.packet\n", False),
    ],
    ids=["completed", "violation", "cut-off"],
)
def test_an_ivy_pair_is_graded_on_what_the_tester_printed(
    stand_in, tmp_path, printed, passed
):
    """The verdict is there before the container, and its files, are gone."""
    shadow = stand_in.set_up_shadow(tmp_path, "ivy-pair")
    daemon = daemon_for(
        stand_in,
        shadow,
        ends=(0, 3),
        programs={"ivy.client": {"stdout": printed, "stderr": ""}},
    )

    ended = run_test(stand_in, shadow, daemon)

    assert ended.graded["ivy_client"]["results"]["passed"] is passed
    assert not {"cp", "inspect"} & set(ended.after_removal)


def test_the_files_kept_are_the_ones_that_were_graded(stand_in, tmp_path):
    """What a simulation cut off writes later does not contradict the verdict."""
    shadow = stand_in.set_up_shadow(tmp_path, "ivy-pair")
    daemon = daemon_for(
        stand_in,
        shadow,
        files={"ivy_client/a.qlog": "graded"},
        programs={"ivy.client": {"stdout": "< quic.packet\n", "stderr": ""}},
    )
    kept = {}

    def go_on():
        kept.update(logs_of(shadow, "ivy_client"))
        daemon.files["ivy_client/a.qlog"] = "later"
        host = shadow.out / "shadow-results/shadow.data/hosts/ivy.client"
        (host / "program.1000.stdout").write_text("< quic.packet\ntest_completed\n")

    ended = run_test(stand_in, shadow, daemon, before_teardown=go_on)

    assert ended.graded["ivy_client"]["results"]["passed"] is False
    assert kept["a.qlog"] == "graded"
    assert logs_of(shadow, "ivy_client") == kept
    copies = [words[2] for words in daemon.commands if words[1] == "cp"]
    assert copies == ["shadow_ns:/app/logs/.", "shadow_ns:/results/."]
