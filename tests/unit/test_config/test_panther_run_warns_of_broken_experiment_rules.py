"""``panther run``'s loader warns about each business rule the experiment breaks.

``load_full_config``, which ``panther run`` calls, logs one WARNING for each error
the experiment's business rules give, as ``<field>: <message>``, and returns the
configuration all the same. ``load_experiment_config``, which ``panther config
validate`` calls, refuses the same file with the same messages. The rules' own
warnings, such as a test with no tester, are not logged by ``load_full_config``.
"""

import logging

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.config.core.components.validators import ValidationResult
from panther.core.exceptions.experiment_exceptions import ConfigurationError

ONE_SERVICE = (
    "services: At least 2 services must be defined (found 1). A test typically "
    "requires an IUT and a tester/counterpart service."
)
LONG_WAIT = "steps.wait: Wait time (90s) exceeds test timeout (60s)"
SHARED_PORT = (
    "tests.first.services.client.ports: Port 4443/tcp already used by service "
    "server in the same test. Suggested alternative: 4444"
)


class RecordList(logging.Handler):
    """Keep every record a logger passes."""

    def __init__(self):
        super().__init__(logging.NOTSET)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def picoquic(role, **settings):
    """Return a picoquic service; a client targets ``server``."""
    protocol = {"name": "quic", "version": "rfc9000", "role": role}
    if role == "client":
        protocol["target"] = "server"
    return {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": protocol,
        **settings,
    }


def pair():
    """Return a server and a client, which keep every rule."""
    return {"server": picoquic("server"), "client": picoquic("client")}


def one_test(name="first", services=None, **settings):
    """Return a test of these services, a picoquic pair unless they are given."""
    return {
        "name": name,
        "network_environment": {"type": "docker_compose"},
        "services": services or pair(),
        **settings,
    }


@pytest.fixture
def load(tmp_path, monkeypatch):
    """Load tests as ``panther run`` does; return the experiment and the warnings.

    The warnings are the manager's own, of WARNING level and above. Validators
    given are asked before the manager's. Its logger's level and disabled flag are
    put back afterwards.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PANTHER_PLUGIN_DIR", raising=False)
    manager = ConfigurationManager()
    logger = manager.logger
    records = RecordList()
    saved_level, saved_disabled = logger.level, logger.disabled
    logger.setLevel(logging.WARNING)
    logger.disabled = False
    logger.addHandler(records)

    def load_tests(*tests, validators=()):
        manager.validators[:0] = validators
        path = tmp_path / "experiment.yaml"
        # Unsorted: a doubled port is reported on the later of the two services
        text = yaml.safe_dump({"tests": list(tests)}, sort_keys=False)
        path.write_text(text, encoding="utf-8")
        _, experiment = manager.load_full_config(str(path))
        return experiment, [
            (record.levelname, record.getMessage()) for record in records.records
        ]

    try:
        yield load_tests
    finally:
        logger.removeHandler(records)
        logger.setLevel(saved_level)
        logger.disabled = saved_disabled


@pytest.mark.parametrize(
    "test,message",
    [
        (one_test(services={"server": picoquic("server")}), ONE_SERVICE),
        (one_test(timeout=60, steps={"wait": 90}), LONG_WAIT),
        (
            one_test(
                services={
                    "server": picoquic("server", ports=["4443:4443"]),
                    "client": picoquic("client", ports=["4443:4433"]),
                }
            ),
            SHARED_PORT,
        ),
    ],
    ids=["one service", "wait above timeout", "port used twice"],
)
def test_a_broken_rule_is_warned_about_and_the_load_goes_on(load, test, message):
    """One line names the field and the rule, and the test is loaded."""
    experiment, warnings = load(test)

    assert warnings == [("WARNING", message)]
    assert [loaded.name for loaded in experiment.tests] == ["first"]


def test_each_broken_rule_gets_its_own_line(load):
    """Two tests that break one rule give its line twice, equal as they are."""
    server = {"server": picoquic("server")}

    experiment, warnings = load(
        one_test(services=server, timeout=60, steps={"wait": 90}),
        one_test("second", services=server),
    )

    assert warnings == [
        ("WARNING", LONG_WAIT),
        ("WARNING", ONE_SERVICE),
        ("WARNING", ONE_SERVICE),
    ]
    assert len(experiment.tests) == 2


def test_an_experiment_that_breaks_no_rule_gives_no_line(load):
    """Control: two IUTs and no tester, which the rules only warn about."""
    _, warnings = load(one_test())

    assert warnings == []


def test_a_validator_of_the_global_settings_alone_is_passed_over(load):
    """The rules after it are still checked, as the validating loader does."""

    class GlobalRules:
        def validate_global(self, config, base_dir=None):
            return ValidationResult()

    test = one_test(services={"server": picoquic("server")})

    _, warnings = load(test, validators=[GlobalRules()])

    assert warnings == [("WARNING", ONE_SERVICE)]


def test_the_validating_loader_refuses_what_a_run_warns_about():
    """Control: ``panther config validate``'s loader refuses it in those words."""
    config = {"tests": [one_test(services={"server": picoquic("server")})]}

    with pytest.raises(ConfigurationError) as refused:
        ConfigurationManager().load_experiment_config(config)

    assert ONE_SERVICE.partition(": ")[2] in str(refused.value)
