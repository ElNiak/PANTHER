"""A Docker Compose tester whose timeout the wait does not exceed is warned about.

Under Docker Compose a test's wait step ends when the tester container exits,
or at steps.wait. When steps.wait is at or below a tester's timeout, the test
can be graded before that tester finishes, so the experiment builder names each
such tester once per build, on the panther.config logger and in its build
context.
"""

import logging

import pytest

from panther.config import ConfigurationManager
from panther.config.core.components.builders import ExperimentBuilder

IMPLEMENTATION = "short_wait_probe_tester"
TEST_NAME = "short wait check"


class _RecordList(logging.Handler):
    """Keep every record it is handed."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def wait_warnings():
    """Collect the panther.config WARNING lines that name a steps.wait.

    PANTHER's logger factory can turn the logger's propagation off, so the lines
    are read from a handler of its own; the logger's level and disabled flag
    are restored afterwards.
    """
    logger = logging.getLogger("panther.config")
    handler = _RecordList()
    saved_level, saved_disabled = logger.level, logger.disabled
    logger.setLevel(logging.DEBUG)
    logger.disabled = False
    logger.addHandler(handler)
    try:
        yield lambda: [
            r.getMessage()
            for r in handler.records
            if r.levelno == logging.WARNING and "steps.wait" in r.getMessage()
        ]
    finally:
        logger.removeHandler(handler)
        logger.setLevel(saved_level)
        logger.disabled = saved_disabled


def service_entry(implementation_type, **fields):
    """A raw service entry, as a test's YAML services block holds it.

    Its implementation name resolves to no plugin's config class, so the
    builder builds a plain ServiceConfig whether or not plugins are installed.
    """
    return {
        "implementation": {"name": IMPLEMENTATION, "type": implementation_type},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
        **fields,
    }


def build_one_test(services, steps=None, network_environment="docker_compose"):
    """Build an experiment of one test named TEST_NAME; return the builder."""
    test = {
        "name": TEST_NAME,
        "network_environment": {"type": network_environment},
        "services": services,
    }
    if steps is not None:
        test["steps"] = steps
    builder = ExperimentBuilder()
    builder.build({"tests": [test]})
    return builder


SHORT_WAIT_YAML = """tests:
  - name: "short wait load"
    network_environment:
      type: docker_compose
    services:
      ivy_server:
        implementation:
          name: short_wait_probe_tester
          type: testers
        protocol:
          name: quic
          version: rfc9000
          role: server
        timeout: 100
    steps:
      wait: 60
"""


class TestShortWaitWarning:
    """Each Docker Compose tester the wait does not outlast is named once."""

    @pytest.mark.parametrize("wait", [60, 100])
    def test_a_wait_at_or_below_the_testers_timeout_is_warned_about(
        self, wait_warnings, wait
    ):
        builder = build_one_test(
            {"ivy_server": service_entry("testers", timeout=100)},
            steps={"wait": wait},
        )

        lines = wait_warnings()
        assert len(lines) == 1
        line = lines[0]
        assert repr(TEST_NAME) in line
        assert "'ivy_server'" in line
        assert IMPLEMENTATION in line
        assert "timeout of 100 s" in line
        assert f"steps.wait of {wait} s" in line
        assert "restart_policy" not in line
        assert [w for w in builder.context.warnings if "steps.wait" in w] == lines

    def test_each_short_tester_is_named(self, wait_warnings):
        build_one_test(
            {
                "ivy_client_a": service_entry("testers", timeout=100),
                "ivy_client_b": service_entry("testers", timeout=100),
            },
            steps={"wait": 60},
        )

        lines = wait_warnings()
        assert len(lines) == 2
        for service_name, line in zip(["ivy_client_a", "ivy_client_b"], lines):
            assert repr(service_name) in line

    def test_a_tester_that_sets_neither_value_is_warned_about(self, wait_warnings):
        build_one_test({"ivy_server": service_entry("testers")})

        lines = wait_warnings()
        assert len(lines) == 1
        assert "timeout of 60 s" in lines[0]
        assert "steps.wait of 60 s" in lines[0]

    def test_no_warning_when_the_wait_outlasts_the_timeout(self, wait_warnings):
        build_one_test(
            {"ivy_server": service_entry("testers", timeout=100)},
            steps={"wait": 101},
        )

        assert wait_warnings() == []

    @pytest.mark.parametrize(
        "network_environment", ["shadow_ns", "localhost_single_container"]
    )
    def test_no_warning_outside_docker_compose(
        self, wait_warnings, network_environment
    ):
        build_one_test(
            {"ivy_server": service_entry("testers", timeout=100)},
            steps={"wait": 60},
            network_environment=network_environment,
        )

        assert wait_warnings() == []

    def test_no_warning_without_a_tester(self, wait_warnings):
        build_one_test(
            {"server": service_entry("iut", timeout=100)}, steps={"wait": 60}
        )

        assert wait_warnings() == []

    def test_a_short_wait_is_warned_about_at_load(
        self, wait_warnings, tmp_path, monkeypatch
    ):
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
        config_file = tmp_path / "config.yaml"
        config_file.write_text(SHORT_WAIT_YAML)

        ConfigurationManager().load_full_config(str(config_file))

        lines = wait_warnings()
        assert len(lines) == 1
        assert "'short wait load'" in lines[0]
        assert "'ivy_server'" in lines[0]
